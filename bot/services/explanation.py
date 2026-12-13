"""Async pipeline for Gemini BN + EN user-friendly 'How to Join & Earn' explanations & backfill."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from bot.services.gemini import (
    GeminiAdvisor,
    compute_join_guide_source_hash,
)

logger = logging.getLogger(__name__)

RETRY_BACKOFF_SECONDS = (300, 900, 2700, 7200)  # 5m, 15m, 45m, 2h


def _is_guide_locked(locked_fields: list[str], lang: str) -> bool:
    locked = set(locked_fields or [])
    return (
        "join_guide" in locked
        or f"{lang}.join_guide" in locked
        or f"{lang}.extra.join_guide_text" in locked
        or f"{lang}.extra.join_guide" in locked
    )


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


class EventExplanationService:
    """Auto-queues, caches, backfills, and retries BN + EN join guides without blocking publish."""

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

    async def mark_pending(
        self,
        event_id: str,
        *,
        source_hash: str | None = None,
        reason: str = "queued",
        now_utc: datetime | None = None,
    ) -> None:
        """Mark unlocked BN/EN explanation metadata as pending without clobbering locked text."""
        ev = await self.db.get_event(event_id)
        if not ev:
            return
        det_en = await self.db.get_event_detail(event_id, "en")
        if not det_en:
            return
        eff_hash = source_hash or compute_join_guide_source_hash(ev, det_en)
        locked = list(ev.get("locked_fields") or [])
        now_dt = now_utc or datetime.now(timezone.utc)

        for lang in ("en", "bn"):
            if _is_guide_locked(locked, lang):
                continue
            det = det_en if lang == "en" else await self.db.get_event_detail(event_id, "bn")
            if not det:
                continue
            extra = dict(det.get("extra_json") or {})
            prev_meta = dict(extra.get("join_guide_meta") or {})
            if (
                prev_meta.get("status") == "ready"
                and prev_meta.get("source_hash") == eff_hash
                and (extra.get("join_guide_text") or "").strip()
            ):
                continue
            extra["join_guide_meta"] = {
                **prev_meta,
                "status": "pending",
                "source_hash": eff_hash,
                "queued_at": now_dt.astimezone(timezone.utc).isoformat(),
                "reason": reason[:120],
            }
            upd = dict(det)
            upd["extra_json"] = extra
            await self.db.upsert_event_detail(event_id, lang, upd)

    def enqueue_event(self, event_id: str) -> bool:
        """Schedule non-blocking background explanation generation (deduplicated per event_id)."""
        if self.gemini is None or not getattr(self.gemini, "enabled", False):
            return False
        ev_id = str(event_id)
        existing = self._queued_tasks.get(ev_id)
        if existing is not None and not existing.done():
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False

        async def _runner() -> None:
            try:
                await self.generate_for_event(ev_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Background join-guide task failed for event_id=%s: %s", ev_id, exc)
            finally:
                self._queued_tasks.pop(ev_id, None)

        self._queued_tasks[ev_id] = loop.create_task(_runner())
        return True

    async def flush_queued_tasks(self) -> None:
        """Await any currently queued background tasks (useful for graceful shutdown & tests)."""
        tasks = [t for t in list(self._queued_tasks.values()) if not t.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def generate_for_event(
        self,
        event_id: str,
        *,
        force: bool = False,
        admin_id: int = 0,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Generate & persist BN + EN 'How to Join & Earn' explanations respecting locks & cache.

        NEVER sends user broadcast notifications; NEVER overwrites admin-locked explanations.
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
            if not det_en:
                return {"status": "missing_en"}

            locked = list(ev.get("locked_fields") or [])
            lock_en = _is_guide_locked(locked, "en")
            lock_bn = _is_guide_locked(locked, "bn")
            if lock_en and lock_bn:
                return {"status": "locked", "locked_langs": ["en", "bn"]}

            source_hash = compute_join_guide_source_hash(ev, det_en)
            now_dt = now_utc or datetime.now(timezone.utc)
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=timezone.utc)

            # Check source-hash cache for unlocked languages
            if not force:
                en_ready = lock_en or self._is_lang_ready(det_en, source_hash)
                bn_ready = lock_bn or (det_bn is not None and self._is_lang_ready(det_bn, source_hash))
                if en_ready and bn_ready:
                    return {"status": "cached", "source_hash": source_hash}

            if self.gemini is None or not getattr(self.gemini, "enabled", False):
                await self._record_pending_failure(
                    ev_id,
                    det_en,
                    det_bn,
                    locked,
                    source_hash=source_hash,
                    reason="Gemini not configured",
                    now_dt=now_dt,
                )
                return {"status": "pending", "reason": "not_configured"}

            bundle = await self.gemini.generate_join_guide_bundle(
                ev,
                det_en,
                source_hash=source_hash,
                admin_id=admin_id,
                event_id=ev_id,
            )
            if bundle is None:
                failure = (
                    self.gemini.get_last_failure("join_guide")
                    if hasattr(self.gemini, "get_last_failure")
                    else None
                )
                reason = (
                    f"{failure.category}: {failure.google_message or failure.error_type}"
                    if failure
                    else "generation_failed"
                )
                await self._record_pending_failure(
                    ev_id,
                    det_en,
                    det_bn,
                    locked,
                    source_hash=source_hash,
                    reason=reason,
                    now_dt=now_dt,
                )
                return {"status": "pending", "reason": reason, "failure": failure}

            updated_langs: list[str] = []
            gen_iso = bundle.generated_at.astimezone(timezone.utc).isoformat()
            ready_meta = {
                "status": "ready",
                "source_hash": source_hash,
                "model": bundle.model,
                "generated_at": gen_iso,
                "retry_count": 0,
                "last_error": None,
                "next_retry_at": None,
            }

            if not lock_en:
                upd_en = dict(det_en)
                ex_en = dict(det_en.get("extra_json") or {})
                ex_en["join_guide_text"] = bundle.explanation_en
                ex_en["join_guide_meta"] = dict(ready_meta)
                upd_en["extra_json"] = ex_en
                await self.db.upsert_event_detail(ev_id, "en", upd_en)
                updated_langs.append("en")

            if not lock_bn and det_bn is not None:
                upd_bn = dict(det_bn)
                ex_bn = dict(det_bn.get("extra_json") or {})
                ex_bn["join_guide_text"] = bundle.explanation_bn
                ex_bn["join_guide_meta"] = dict(ready_meta)
                # Also fulfill pending BN title translation in the same batched call (respecting locks!)
                if (
                    ex_bn.get("bn_translation_pending")
                    and bundle.title_bn
                    and "bn.title" not in locked
                    and "title" not in locked
                ):
                    upd_bn["title"] = bundle.title_bn
                    if (
                        bundle.short_title_bn
                        and "bn.short_title" not in locked
                        and "short_title" not in locked
                    ):
                        upd_bn["short_title"] = bundle.short_title_bn
                    # Only mark full BN translation complete if dedicated full-field translation is not tracking it
                    if not ex_bn.get("bn_translation_meta"):
                        ex_bn["bn_translation_pending"] = False
                upd_bn["extra_json"] = ex_bn
                await self.db.upsert_event_detail(ev_id, "bn", upd_bn)
                updated_langs.append("bn")

            if self.cache is not None:
                self.cache.invalidate_event(ev_id, ev.get("subcategory_id"))

            return {
                "status": "generated",
                "updated_langs": updated_langs,
                "locked_langs": [l for l, lk in (("en", lock_en), ("bn", lock_bn)) if lk],
                "model": bundle.model,
                "source_hash": source_hash,
            }

    @staticmethod
    def _is_lang_ready(detail: dict[str, Any], source_hash: str) -> bool:
        extra = detail.get("extra_json") or {}
        meta = extra.get("join_guide_meta") or {}
        return (
            bool((extra.get("join_guide_text") or "").strip())
            and meta.get("status") == "ready"
            and meta.get("source_hash") == source_hash
        )

    async def _record_pending_failure(
        self,
        event_id: str,
        det_en: dict[str, Any],
        det_bn: dict[str, Any] | None,
        locked: list[str],
        *,
        source_hash: str,
        reason: str,
        now_dt: datetime,
    ) -> None:
        for lang, det in (("en", det_en), ("bn", det_bn)):
            if det is None or _is_guide_locked(locked, lang):
                continue
            extra = dict(det.get("extra_json") or {})
            prev_meta = dict(extra.get("join_guide_meta") or {})
            retries = int(prev_meta.get("retry_count") or 0) + 1
            delay_s = RETRY_BACKOFF_SECONDS[min(retries - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
            next_retry = (now_dt + timedelta(seconds=delay_s)).astimezone(timezone.utc).isoformat()
            extra["join_guide_meta"] = {
                **prev_meta,
                "status": "pending",
                "source_hash": source_hash,
                "retry_count": retries,
                "last_error": str(reason)[:240],
                "next_retry_at": next_retry,
            }
            upd = dict(det)
            upd["extra_json"] = extra
            await self.db.upsert_event_detail(event_id, lang, upd)

    async def process_pending_and_backfill(
        self, *, limit: int = 5, now_utc: datetime | None = None
    ) -> dict[str, int]:
        """Backfill existing active published events and retry pending/stale guides politely."""
        stats = {"checked": 0, "generated": 0, "cached": 0, "pending": 0, "skipped_backoff": 0}
        if self.gemini is None or not getattr(self.gemini, "enabled", False):
            return stats
        if (
            hasattr(self.gemini, "model_unavailable_remaining")
            and self.gemini.model_unavailable_remaining() > 0
        ):
            stats["skipped_backoff"] = 1
            return stats
        if hasattr(self.gemini, "rate_limit_backoff_remaining") and self.gemini.rate_limit_backoff_remaining() > 0:
            stats["skipped_backoff"] = 1
            return stats

        now_dt = now_utc or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)

        rows = await self._load_active_events_with_details()
        processed = 0
        for ev, det_en, det_bn in rows:
            if processed >= max(1, int(limit)):
                break
            ev_id = str(ev["id"])
            if not det_en:
                continue
            locked = list(ev.get("locked_fields") or [])
            lock_en = _is_guide_locked(locked, "en")
            lock_bn = _is_guide_locked(locked, "bn")
            if lock_en and lock_bn:
                continue

            source_hash = compute_join_guide_source_hash(ev, det_en)
            en_ready = lock_en or self._is_lang_ready(det_en, source_hash)
            bn_ready = lock_bn or (det_bn is not None and self._is_lang_ready(det_bn, source_hash))
            if en_ready and bn_ready:
                stats["cached"] += 1
                continue

            # Check per-event retry backoff
            meta_en = (det_en.get("extra_json") or {}).get("join_guide_meta") or {}
            next_retry_dt = _parse_dt(meta_en.get("next_retry_at"))
            if next_retry_dt is not None and now_dt < next_retry_dt and meta_en.get("source_hash") == source_hash:
                stats["skipped_backoff"] += 1
                continue

            stats["checked"] += 1
            processed += 1
            res = await self.generate_for_event(ev_id, now_utc=now_dt)
            if res.get("status") == "generated":
                stats["generated"] += 1
            elif res.get("status") == "cached":
                stats["cached"] += 1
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
        return stats

    async def count_pending_explanations(self) -> dict[str, int]:
        """Return counts of active published events missing/pending BN or EN explanations."""
        rows = await self._load_active_events_with_details()
        pending_bn = 0
        pending_en = 0
        pending_events = 0
        for ev, det_en, det_bn in rows:
            if not det_en:
                continue
            locked = list(ev.get("locked_fields") or [])
            src_hash = compute_join_guide_source_hash(ev, det_en)
            en_ok = _is_guide_locked(locked, "en") or self._is_lang_ready(det_en, src_hash)
            bn_ok = _is_guide_locked(locked, "bn") or (
                det_bn is not None and self._is_lang_ready(det_bn, src_hash)
            )
            if not en_ok:
                pending_en += 1
            if not bn_ok:
                pending_bn += 1
            if (not en_ok) or (not bn_ok):
                pending_events += 1
        return {
            "pending_bn": pending_bn,
            "pending_en": pending_en,
            "pending_events": pending_events,
        }
