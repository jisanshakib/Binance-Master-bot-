"""Automatic background Bengali translation pipeline for ALL event detail fields.

Features:
- Auto-queues whenever an event is created or its EN fields change (zero admin tap needed).
- Translates all user-facing fields across all 5 event types (Spot, Alpha Trading, Alpha Points,
  DeFi, Booster) while preserving numbers, dates, pairs, token symbols, URLs, and structure.
- Strict source-hash caching (per-event in DB extra_json + bounded per-field in-memory cache).
- NEVER overwrites admin-locked BN fields (locked_fields respected field-by-field).
- NEVER sends a second user notification when translation completes.
- Backfills existing active events missing/stale BN politely with backoff & rate limits.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from bot.services.events import get_shared_event_detail_lock
from bot.services.gemini import (
    GeminiAdvisor,
    compute_bn_translation_source_hash,
    extract_translatable_en_fields,
)

logger = logging.getLogger(__name__)

RETRY_BACKOFF_SECONDS = (300, 900, 2700, 7200)  # 5m, 15m, 45m, 2h
MAX_FIELD_CACHE_ENTRIES = 1024


def _parse_dt(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _is_bn_field_locked(locked_fields: list[str], field_key: str) -> bool:
    """Return True if an admin has locked this Bengali field."""
    locked = set(locked_fields or [])
    if field_key in ("title", "short_title", "how_to_join", "reward_text"):
        return field_key in locked or f"bn.{field_key}" in locked
    if field_key.startswith("extra.quest."):
        return (
            "quests" in locked
            or "bn.quests" in locked
            or "bn.extra.quests" in locked
        )
    if field_key.startswith("extra.round_sched."):
        return (
            "rounds_schedule" in locked
            or "bn.rounds_schedule" in locked
            or "bn.extra.rounds_schedule" in locked
        )
    if field_key.startswith("extra."):
        sub = field_key[len("extra."):]
        return sub in locked or f"bn.{sub}" in locked or f"bn.extra.{sub}" in locked
    return field_key in locked or f"bn.{field_key}" in locked


def _field_cache_key(field_key: str, en_text: str) -> str:
    raw = f"{field_key}\x00{en_text.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _apply_translated_fields_to_bn_detail(
    det_en: dict[str, Any],
    det_bn: dict[str, Any],
    translated_fields: dict[str, str],
    locked_fields: list[str],
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Merge validated BN translations into det_bn without ever touching admin-locked fields."""
    upd_bn = dict(det_bn)
    ex_en = dict(det_en.get("extra_json") or {})
    ex_bn = dict(det_bn.get("extra_json") or {})
    updated_keys: list[str] = []
    skipped_locked: list[str] = []

    for top_key in ("title", "short_title", "how_to_join", "reward_text"):
        if top_key not in translated_fields:
            continue
        if _is_bn_field_locked(locked_fields, top_key):
            skipped_locked.append(top_key)
            continue
        upd_bn[top_key] = translated_fields[top_key]
        updated_keys.append(top_key)

    # Extra scalar text fields
    for fkey, bn_val in translated_fields.items():
        if not fkey.startswith("extra."):
            continue
        if fkey.startswith("extra.quest.") or fkey.startswith("extra.round_sched."):
            continue
        sub = fkey[len("extra."):]
        if _is_bn_field_locked(locked_fields, fkey):
            skipped_locked.append(fkey)
            continue
        ex_bn[sub] = bn_val
        updated_keys.append(fkey)

    # Structured quests list (Booster)
    en_quests = ex_en.get("quests")
    if isinstance(en_quests, list) and en_quests:
        if _is_bn_field_locked(locked_fields, "extra.quest.0"):
            skipped_locked.append("extra.quests")
        else:
            new_quests: list[Any] = []
            changed_any = False
            for idx, q in enumerate(en_quests):
                if isinstance(q, dict):
                    q_copy = dict(q)
                    a_key = f"extra.quest.{idx}.action"
                    v_key = f"extra.quest.{idx}.verification"
                    if a_key in translated_fields:
                        q_copy["action"] = translated_fields[a_key]
                        changed_any = True
                    if v_key in translated_fields:
                        q_copy["verification"] = translated_fields[v_key]
                        changed_any = True
                    new_quests.append(q_copy)
                elif isinstance(q, str):
                    s_key = f"extra.quest.{idx}"
                    if s_key in translated_fields:
                        new_quests.append(translated_fields[s_key])
                        changed_any = True
                    else:
                        new_quests.append(q)
                else:
                    new_quests.append(q)
            if changed_any:
                ex_bn["quests"] = new_quests
                updated_keys.append("extra.quests")

    # Structured rounds_schedule (Alpha Trading)
    en_rounds = ex_en.get("rounds_schedule")
    if isinstance(en_rounds, list) and en_rounds:
        if _is_bn_field_locked(locked_fields, "extra.round_sched.0.name"):
            skipped_locked.append("extra.rounds_schedule")
        else:
            new_rounds: list[Any] = []
            changed_r = False
            for idx, r in enumerate(en_rounds):
                if isinstance(r, dict):
                    r_copy = dict(r)
                    n_key = f"extra.round_sched.{idx}.name"
                    if n_key in translated_fields:
                        r_copy["name"] = translated_fields[n_key]
                        changed_r = True
                    new_rounds.append(r_copy)
                else:
                    new_rounds.append(r)
            if changed_r:
                ex_bn["rounds_schedule"] = new_rounds
                updated_keys.append("extra.rounds_schedule")

    upd_bn["extra_json"] = ex_bn
    return upd_bn, updated_keys, skipped_locked


class EventTranslationService:
    """Auto-queues, validates, caches, and backfills full Bengali event detail translations."""

    def __init__(
        self,
        db: Any,
        gemini: GeminiAdvisor | None,
        *,
        cache: Any | None = None,
        error_log: Any | None = None,
    ) -> None:
        self.db = db
        self.gemini = gemini
        self.cache = cache
        self.error_log = error_log
        self._event_locks: dict[str, asyncio.Lock] = {}
        self._queued_tasks: dict[str, asyncio.Task[Any]] = {}
        self._needs_rerun: set[str] = set()
        self._field_cache: dict[str, str] = {}

    def _get_lock(self, event_id: str) -> asyncio.Lock:
        lock = self._event_locks.get(event_id)
        if lock is None:
            if len(self._event_locks) >= 512:
                unlocked = [k for k, lk in self._event_locks.items() if not lk.locked()]
                for k in unlocked[: max(1, len(unlocked) // 2)]:
                    self._event_locks.pop(k, None)
            lock = asyncio.Lock()
            self._event_locks[event_id] = lock
        return lock

    async def _load_active_events_with_details(
        self,
    ) -> list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]]:
        if hasattr(self.db, "list_published_non_ended_events_with_both_details"):
            return await self.db.list_published_non_ended_events_with_both_details()
        events = await self.db.list_published_non_ended_events()
        out: list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]] = []
        for ev in events:
            ev_id = str(ev["id"])
            det_en = await self.db.get_event_detail(ev_id, "en")
            det_bn = await self.db.get_event_detail(ev_id, "bn")
            out.append((ev, det_en, det_bn))
        return out

    def _put_field_cache(self, field_key: str, en_text: str, bn_text: str) -> None:
        if len(self._field_cache) >= MAX_FIELD_CACHE_ENTRIES:
            # Drop oldest inserted entry (dict preserves insertion order)
            oldest = next(iter(self._field_cache))
            self._field_cache.pop(oldest, None)
        self._field_cache[_field_cache_key(field_key, en_text)] = bn_text

    def _get_field_cache(self, field_key: str, en_text: str) -> str | None:
        return self._field_cache.get(_field_cache_key(field_key, en_text))

    @staticmethod
    def _unlocked_fields(
        detail_en: dict[str, Any], locked_fields: list[str]
    ) -> dict[str, str]:
        all_fields = extract_translatable_en_fields(detail_en)
        return {
            k: v
            for k, v in all_fields.items()
            if not _is_bn_field_locked(locked_fields, k)
        }

    @staticmethod
    def _is_bn_ready(detail_bn: dict[str, Any] | None, source_hash: str) -> bool:
        if not detail_bn:
            return False
        extra = detail_bn.get("extra_json") or {}
        meta = extra.get("bn_translation_meta") or {}
        return (
            meta.get("status") == "ready"
            and meta.get("source_hash") == source_hash
            and not extra.get("bn_translation_pending")
        )

    def get_event_bn_status(
        self,
        event: dict[str, Any],
        det_en: dict[str, Any] | None,
        det_bn: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Compute clean admin-facing BN translation status for a single event."""
        locked = list(event.get("locked_fields") or [])
        if not det_en:
            return {"status": "pending", "translated_at": None, "model": None, "last_error": None}
        unlocked = self._unlocked_fields(det_en, locked)
        ex_bn = (det_bn.get("extra_json") or {}) if det_bn else {}
        meta = dict(ex_bn.get("bn_translation_meta") or {})
        src_hash = compute_bn_translation_source_hash(event, det_en)

        if not unlocked:
            return {
                "status": "admin_locked",
                "translated_at": meta.get("translated_at"),
                "model": meta.get("model"),
                "last_error": None,
            }
        if self._is_bn_ready(det_bn, src_hash):
            return {
                "status": "ready",
                "translated_at": meta.get("translated_at"),
                "model": meta.get("model"),
                "last_error": None,
            }
        raw_st = str(meta.get("status") or "").strip().lower()
        if raw_st == "failed" and meta.get("source_hash") == src_hash:
            return {
                "status": "failed",
                "translated_at": meta.get("translated_at"),
                "model": meta.get("model"),
                "last_error": meta.get("last_error"),
            }
        return {
            "status": "pending",
            "translated_at": meta.get("translated_at"),
            "model": meta.get("model"),
            "last_error": meta.get("last_error"),
        }

    async def mark_pending(
        self,
        event_id: str,
        *,
        source_hash: str | None = None,
        reason: str = "queued",
        now_utc: datetime | None = None,
    ) -> None:
        """Mark unlocked BN translation metadata as pending without overwriting locked BN text."""
        ev_id = str(event_id)
        async with get_shared_event_detail_lock(ev_id):
            ev = await self.db.get_event(ev_id)
            if not ev:
                return
            det_en = await self.db.get_event_detail(ev_id, "en")
            det_bn = await self.db.get_event_detail(ev_id, "bn")
            if not det_en or not det_bn:
                return
            locked = list(ev.get("locked_fields") or [])
            unlocked = self._unlocked_fields(det_en, locked)
            if not unlocked:
                return

            eff_hash = source_hash or compute_bn_translation_source_hash(ev, det_en)
            if self._is_bn_ready(det_bn, eff_hash):
                return

            now_dt = now_utc or datetime.now(timezone.utc)
            extra = dict(det_bn.get("extra_json") or {})
            prev_meta = dict(extra.get("bn_translation_meta") or {})
            extra["bn_translation_pending"] = True
            extra["bn_translation_meta"] = {
                **prev_meta,
                "status": "pending",
                "source_hash": eff_hash,
                "queued_at": now_dt.astimezone(timezone.utc).isoformat(),
                "reason": reason[:120],
                "next_retry_at": None,
            }
            upd = dict(det_bn)
            upd["extra_json"] = extra
            await self.db.upsert_event_detail(ev_id, "bn", upd)

    def enqueue_event(self, event_id: str) -> bool:
        """Schedule non-blocking background Bengali translation (deduplicated per event_id)."""
        if self.gemini is None or not getattr(self.gemini, "enabled", False):
            return False
        ev_id = str(event_id)
        existing = self._queued_tasks.get(ev_id)
        if existing is not None and not existing.done():
            self._needs_rerun.add(ev_id)
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False

        async def _runner() -> None:
            try:
                for _ in range(2):
                    self._needs_rerun.discard(ev_id)
                    await self.translate_for_event(ev_id)
                    if ev_id not in self._needs_rerun:
                        break
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Background BN translation task failed for event_id=%s: %s",
                    ev_id,
                    exc,
                )
            finally:
                self._needs_rerun.discard(ev_id)
                self._queued_tasks.pop(ev_id, None)

        self._queued_tasks[ev_id] = loop.create_task(_runner())
        return True

    async def flush_queued_tasks(self) -> None:
        """Await any currently queued background translation tasks (shutdown & tests)."""
        tasks = [task for task in list(self._queued_tasks.values()) if not task.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def translate_for_event(
        self,
        event_id: str,
        *,
        force: bool = False,
        admin_id: int = 0,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Translate all unlocked EN fields of one event into BN and persist silently.

        NEVER sends user notifications; NEVER overwrites admin-locked BN fields.
        """
        ev_id = str(event_id)
        async with self._get_lock(ev_id):
            ev = await self.db.get_event(ev_id)
            if not ev:
                return {"status": "not_found"}
            if ev.get("status") in ("deleted", "hidden") or ev.get("is_hidden"):
                return {"status": "skipped_hidden"}

            det_en = await self.db.get_event_detail(ev_id, "en")
            det_bn = await self.db.get_event_detail(ev_id, "bn")
            if not det_en or not det_bn:
                return {"status": "missing_detail"}

            locked = list(ev.get("locked_fields") or [])
            unlocked_fields = self._unlocked_fields(det_en, locked)
            if not unlocked_fields:
                return {"status": "admin_locked"}

            source_hash = compute_bn_translation_source_hash(ev, det_en)
            now_dt = now_utc or datetime.now(timezone.utc)
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=timezone.utc)

            if not force and self._is_bn_ready(det_bn, source_hash):
                return {"status": "cached", "source_hash": source_hash}

            # Check per-field source-hash cache before calling Gemini
            cached_fields: dict[str, str] = {}
            uncached_fields: dict[str, str] = {}
            if not force:
                for k, v in unlocked_fields.items():
                    hit = self._get_field_cache(k, v)
                    if hit is not None:
                        cached_fields[k] = hit
                    else:
                        uncached_fields[k] = v
            else:
                uncached_fields = dict(unlocked_fields)

            model_used = getattr(self.gemini, "model", "cache") if self.gemini else "cache"
            translated_at = now_dt
            all_translated = dict(cached_fields)

            if uncached_fields:
                if self.gemini is None or not getattr(self.gemini, "enabled", False):
                    await self._record_failure_meta(
                        ev_id,
                        det_bn,
                        source_hash=source_hash,
                        status="pending",
                        reason="not_configured: Gemini not configured",
                        now_dt=now_dt,
                    )
                    return {"status": "pending", "reason": "not_configured"}

                result = await self.gemini.translate_event_fields_bn(
                    ev,
                    det_en,
                    uncached_fields,
                    source_hash=source_hash,
                    admin_id=admin_id,
                    event_id=ev_id,
                )
                if result is None:
                    failure = (
                        self.gemini.get_last_failure("bn_translate")
                        if hasattr(self.gemini, "get_last_failure")
                        else None
                    )
                    cat = failure.category if failure else "unknown"
                    reason = (
                        f"{cat}: {failure.google_message or failure.error_type}"
                        if failure
                        else "translation_failed"
                    )
                    # Validation failure after retry -> mark 'failed' for admin review;
                    # transient / quota / network -> 'pending' with retry backoff.
                    is_val_fail = cat in ("numbers_unverified", "schema_validation")
                    meta_status = "failed" if is_val_fail else "pending"
                    extra_delay = 0.0
                    if hasattr(self.gemini, "rate_limit_backoff_remaining"):
                        extra_delay = max(extra_delay, float(self.gemini.rate_limit_backoff_remaining()))
                    if hasattr(self.gemini, "model_unavailable_remaining"):
                        extra_delay = max(extra_delay, float(self.gemini.model_unavailable_remaining()))

                    await self._record_failure_meta(
                        ev_id,
                        det_bn,
                        source_hash=source_hash,
                        status=meta_status,
                        reason=reason,
                        now_dt=now_dt,
                        min_delay_seconds=extra_delay,
                        needs_review_bn=is_val_fail,
                    )
                    return {
                        "status": meta_status,
                        "reason": reason,
                        "category": cat,
                        "failure": failure,
                    }

                model_used = result.model
                translated_at = result.translated_at
                for k, bn_val in result.translated_fields.items():
                    all_translated[k] = bn_val
                    if k in uncached_fields:
                        self._put_field_cache(k, uncached_fields[k], bn_val)

            # Re-read fresh BN row inside shared detail lock so concurrent join-guide writes are NEVER clobbered!
            async with get_shared_event_detail_lock(ev_id):
                fresh_bn = await self.db.get_event_detail(ev_id, "bn") or det_bn
                fresh_ev = await self.db.get_event(ev_id) or ev
                fresh_locked = list(fresh_ev.get("locked_fields") or [])
                upd_bn, updated_keys, skipped_locked = _apply_translated_fields_to_bn_detail(
                    det_en, fresh_bn, all_translated, fresh_locked
                )
                ex_bn = dict(upd_bn.get("extra_json") or {})
                ex_bn["bn_translation_pending"] = False
                ex_bn["bn_translation_meta"] = {
                    "status": "ready",
                    "source_hash": source_hash,
                    "model": model_used,
                    "translated_at": translated_at.astimezone(timezone.utc).isoformat(),
                    "retry_count": 0,
                    "last_error": None,
                    "next_retry_at": None,
                    "needs_review_bn": False,
                    "field_count": len(updated_keys),
                }
                upd_bn["extra_json"] = ex_bn
                await self.db.upsert_event_detail(ev_id, "bn", upd_bn)

            if self.cache is not None:
                self.cache.invalidate_event(ev_id, ev.get("subcategory_id"))

            return {
                "status": "translated",
                "updated_fields": updated_keys,
                "skipped_locked": skipped_locked,
                "model": model_used,
                "source_hash": source_hash,
                "translated_at": translated_at.astimezone(timezone.utc).isoformat(),
            }

    async def _record_failure_meta(
        self,
        event_id: str,
        det_bn: dict[str, Any],
        *,
        source_hash: str,
        status: str,
        reason: str,
        now_dt: datetime,
        min_delay_seconds: float = 0.0,
        needs_review_bn: bool = False,
    ) -> None:
        async with get_shared_event_detail_lock(str(event_id)):
            fresh_bn = await self.db.get_event_detail(str(event_id), "bn") or det_bn
            extra = dict(fresh_bn.get("extra_json") or {})
            prev_meta = dict(extra.get("bn_translation_meta") or {})
            retries = (
                int(prev_meta.get("retry_count") or 0) + 1
                if prev_meta.get("source_hash") == source_hash
                else 1
            )
            base_delay = float(RETRY_BACKOFF_SECONDS[min(retries - 1, len(RETRY_BACKOFF_SECONDS) - 1)])
            delay_s = max(base_delay, float(min_delay_seconds))
            next_retry = (now_dt + timedelta(seconds=delay_s)).astimezone(timezone.utc).isoformat()
            extra["bn_translation_pending"] = True
            extra["bn_translation_meta"] = {
                **prev_meta,
                "status": status,
                "source_hash": source_hash,
                "retry_count": retries,
                "last_error": str(reason)[:240],
                "next_retry_at": next_retry,
                "needs_review_bn": needs_review_bn,
            }
            upd = dict(fresh_bn)
            upd["extra_json"] = extra
            await self.db.upsert_event_detail(event_id, "bn", upd)

    async def process_pending_and_backfill(
        self,
        *,
        limit: int = 5,
        now_utc: datetime | None = None,
        budget_seconds: float = 12.0,
    ) -> dict[str, int]:
        """Backfill existing active published events missing/stale BN (rate-limited, zero notifications)."""
        started_m = time.monotonic()
        stats = {
            "checked": 0,
            "translated": 0,
            "cached": 0,
            "pending": 0,
            "failed": 0,
            "skipped_backoff": 0,
        }
        if self.gemini is None or not getattr(self.gemini, "enabled", False):
            return stats
        if (
            hasattr(self.gemini, "model_unavailable_remaining")
            and self.gemini.model_unavailable_remaining() > 0
        ):
            stats["skipped_backoff"] = 1
            return stats
        if (
            hasattr(self.gemini, "rate_limit_backoff_remaining")
            and self.gemini.rate_limit_backoff_remaining() > 0
        ):
            stats["skipped_backoff"] = 1
            return stats

        now_dt = now_utc or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)

        rows = await self._load_active_events_with_details()
        processed = 0
        for idx, (ev, det_en, det_bn) in enumerate(rows):
            if idx > 0 and idx % 20 == 0:
                await asyncio.sleep(0)
            if processed >= max(1, int(limit)):
                break
            if budget_seconds > 0 and (time.monotonic() - started_m) >= budget_seconds:
                stats["yielded_budget"] = 1
                break
            ev_id = str(ev["id"])
            if not det_en or not det_bn:
                continue
            locked = list(ev.get("locked_fields") or [])
            unlocked = self._unlocked_fields(det_en, locked)
            if not unlocked:
                continue

            src_hash = compute_bn_translation_source_hash(ev, det_en)
            if self._is_bn_ready(det_bn, src_hash):
                stats["cached"] += 1
                continue

            meta_bn = (det_bn.get("extra_json") or {}).get("bn_translation_meta") or {}
            next_retry_dt = _parse_dt(meta_bn.get("next_retry_at"))
            if (
                next_retry_dt is not None
                and now_dt < next_retry_dt
                and meta_bn.get("source_hash") == src_hash
            ):
                stats["skipped_backoff"] += 1
                continue

            stats["checked"] += 1
            processed += 1
            res = await self.translate_for_event(ev_id, now_utc=now_dt)
            st = res.get("status")
            if st == "translated":
                stats["translated"] += 1
            elif st == "cached":
                stats["cached"] += 1
            elif st == "failed":
                stats["failed"] += 1
            else:
                stats["pending"] += 1
                if (
                    (
                        hasattr(self.gemini, "model_unavailable_remaining")
                        and self.gemini.model_unavailable_remaining() > 0
                    )
                    or (
                        hasattr(self.gemini, "rate_limit_backoff_remaining")
                        and self.gemini.rate_limit_backoff_remaining() > 0
                    )
                ):
                    break
        try:
            from bot.perf import record_job_items

            record_job_items(stats["checked"])
        except Exception:
            pass
        return stats

    async def count_missing_bn(
        self,
        *,
        rows: list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]] | None = None,
    ) -> dict[str, int]:
        """Count active published events missing, pending, failed, ready, or admin-locked for BN."""
        eff_rows = rows if rows is not None else await self._load_active_events_with_details()
        counts = {
            "missing_bn": 0,
            "pending_bn": 0,
            "failed_bn": 0,
            "ready_bn": 0,
            "locked_bn": 0,
        }
        for ev, det_en, det_bn in eff_rows:
            info = self.get_event_bn_status(ev, det_en, det_bn)
            st = info["status"]
            if st == "ready":
                counts["ready_bn"] += 1
            elif st == "admin_locked":
                counts["locked_bn"] += 1
            elif st == "failed":
                counts["failed_bn"] += 1
                counts["missing_bn"] += 1
            else:
                counts["pending_bn"] += 1
                counts["missing_bn"] += 1
        return counts
