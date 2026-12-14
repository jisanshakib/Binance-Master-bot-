"""Owner-only full scan engine: 'Check All Events & Add' (§4)."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

from bot.formatting import escape
from bot.i18n import normalize_lang, t
from bot.services.events import (
    EVENT_TYPE_TO_SUBCATEGORY_KEY,
    EventCandidate,
    is_event_already_ended,
)

logger = logging.getLogger(__name__)

DEFAULT_SCAN_COOLDOWN_SECONDS = 30.0
DEFAULT_SOURCE_TIMEOUT_SECONDS = 25.0
MAX_CONCURRENT_SOURCES = 3

EVENT_TYPE_CATEGORY_LABEL = {
    "spot_tournament": ("Binance Internal / Spot Trading Tournament", "বাইন্যান্স ইন্টারনাল / স্পট ট্রেডিং টুর্নামেন্ট"),
    "defi": ("Binance Web3 / DeFi Event", "বাইন্যান্স ওয়েব৩ / DeFi ইভেন্ট"),
    "booster": ("Binance Web3 / Booster Campaign", "বাইন্যান্স ওয়েব৩ / বুস্টার ক্যাম্পেইন"),
    "pre_tge": ("Binance Web3 / Pre-TGE", "বাইন্যান্স ওয়েব৩ / Pre-TGE"),
    "alpha_points": ("Binance Alpha / Alpha Points Events", "বাইন্যান্স আলফা / আলফা পয়েন্টস ইভেন্ট"),
    "alpha_trading": ("Binance Alpha / Alpha Trading Competition", "বাইন্যান্স আলফা / আলফা ট্রেডিং কম্পিটিশন"),
}


@dataclass
class ScanReport:
    status: str  # "completed" | "already_running" | "cooldown"
    cooldown_remaining: int = 0
    found: int = 0
    skipped: int = 0
    skipped_hidden_or_deleted: int = 0
    newly_added: list[dict[str, str]] = field(default_factory=list)
    failed_invalid: list[dict[str, str]] = field(default_factory=list)
    failed_sources: list[dict[str, str]] = field(default_factory=list)
    defi_found: int = 0
    defi_added: int = 0
    defi_skipped: int = 0
    defi_needs_review: int = 0
    per_type: dict[str, dict[str, int]] = field(
        default_factory=lambda: {
            k: {"found": 0, "added": 0, "skipped": 0, "needs_review": 0}
            for k in EVENT_TYPE_CATEGORY_LABEL
        }
    )
    duration_seconds: float = 0.0

    def to_audit_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "found": self.found,
            "skipped": self.skipped,
            "skipped_hidden_or_deleted": self.skipped_hidden_or_deleted,
            "newly_added_count": len(self.newly_added),
            "newly_added_titles": [x["title"] for x in self.newly_added[:20]],
            "failed_invalid_count": len(self.failed_invalid),
            "failed_sources": [x["source"] for x in self.failed_sources],
            "defi_found": self.defi_found,
            "defi_added": self.defi_added,
            "defi_skipped": self.defi_skipped,
            "defi_needs_review": self.defi_needs_review,
            "per_type": self.per_type,
            "duration_seconds": round(self.duration_seconds, 2),
        }


def format_scan_summary(report: ScanReport, lang: str) -> str:
    """Format owner-only localized summary report (never hides source errors as 'no events')."""
    norm = normalize_lang(lang)
    if report.status == "already_running":
        return t(norm, "scan_already_running")
    if report.status == "cooldown":
        return t(norm, "scan_cooldown", seconds=report.cooldown_remaining)

    lines: list[str] = [
        t(
            norm,
            "scan_summary_header",
            found=report.found,
            skipped=report.skipped,
            added=len(report.newly_added),
            invalid=len(report.failed_invalid),
            duration=f"{report.duration_seconds:.1f}s",
        )
    ]

    if report.newly_added:
        lines.append(f"\n<b>{t(norm, 'scan_section_added')}:</b>")
        for item in report.newly_added[:15]:
            cat = item["category_bn"] if norm == "bn" else item["category_en"]
            lines.append(f"  ✅ <b>{escape(item['title'])}</b> — <i>{escape(cat)}</i>")
        if len(report.newly_added) > 15:
            extra_n = len(report.newly_added) - 15
            lines.append(f"  <i>...and {extra_n} more</i>")

    lines.append(
        f"\n<b>{t(norm, 'scan_section_defi')}:</b> "
        f"found=<b>{report.defi_found}</b>, added=<b>{report.defi_added}</b>, "
        f"skipped=<b>{report.defi_skipped}</b>, needs_review=<b>{report.defi_needs_review}</b>"
    )
    type_lines = []
    for etype, counts in report.per_type.items():
        if counts.get("found", 0) > 0:
            lbl = EVENT_TYPE_CATEGORY_LABEL[etype][1 if norm == "bn" else 0]
            type_lines.append(
                f"  • {escape(lbl)}: found={counts['found']}, added={counts['added']}, "
                f"skipped={counts['skipped']}, review={counts['needs_review']}"
            )
    if type_lines:
        lines.append("\n<b>Per-Type Breakdown:</b>\n" + "\n".join(type_lines))

    if report.failed_invalid:
        lines.append(f"\n<b>{t(norm, 'scan_section_invalid')}:</b>")
        for item in report.failed_invalid[:10]:
            lines.append(
                f"  ⚠️ <b>{escape(item['title'])}</b>: {escape(item['reason'])}"
            )

    if report.failed_sources:
        lines.append(f"\n<b>{t(norm, 'scan_section_source_errors')}:</b>")
        for item in report.failed_sources:
            lines.append(
                f"  ❌ <b>{escape(item['source'])}</b>: {escape(item['error'])}"
            )
        lines.append(f"<i>{escape(t(norm, 'scan_source_error_note'))}</i>")

    return "\n".join(lines)


class FullScanService:
    """Runs an on-demand concurrent full scan across all 3 categories / 5 event types."""

    def __init__(
        self,
        db: Any,
        event_service: Any,
        checkers: dict[str, Any],
        *,
        cooldown_seconds: float = DEFAULT_SCAN_COOLDOWN_SECONDS,
        source_timeout: float = DEFAULT_SOURCE_TIMEOUT_SECONDS,
        max_concurrency: int = MAX_CONCURRENT_SOURCES,
        error_log: Any | None = None,
        translation_service: Any | None = None,
    ) -> None:
        self.db = db
        self.event_service = event_service
        self.checkers = checkers
        self.cooldown_seconds = cooldown_seconds
        self.source_timeout = source_timeout
        self.max_concurrency = max(1, max_concurrency)
        self.error_log = error_log
        self.translation_service = translation_service
        self._scan_lock = asyncio.Lock()
        self._last_finished_monotonic: float = 0.0

    @property
    def is_running(self) -> bool:
        return self._scan_lock.locked()

    async def run_full_scan(
        self,
        owner_id: int,
        progress_cb: Callable[[str], Awaitable[None]] | None = None,
        now_utc: datetime | None = None,
    ) -> ScanReport:
        """Execute one global full scan. Refuses concurrent runs and enforces cooldown."""
        if self._scan_lock.locked():
            return ScanReport(status="already_running")

        now_mono = time.monotonic()
        if self._last_finished_monotonic > 0:
            elapsed = now_mono - self._last_finished_monotonic
            if elapsed < self.cooldown_seconds:
                remaining = max(1, int(self.cooldown_seconds - elapsed + 0.999))
                return ScanReport(status="cooldown", cooldown_remaining=remaining)

        async with self._scan_lock:
            started = time.monotonic()
            report = ScanReport(status="completed")
            sem = asyncio.Semaphore(self.max_concurrency)

            async def _notify_progress(stage: str) -> None:
                if progress_cb is not None:
                    try:
                        await progress_cb(stage)
                    except Exception:  # noqa: BLE001
                        pass

            async def _run_source(
                source_name: str, coro: Awaitable[list[EventCandidate]]
            ) -> list[EventCandidate]:
                async with sem:
                    try:
                        return await asyncio.wait_for(coro, timeout=self.source_timeout)
                    except asyncio.TimeoutError:
                        msg = f"timed out after {self.source_timeout:.0f}s"
                        logger.warning("Owner scan source %s %s", source_name, msg)
                        report.failed_sources.append({"source": source_name, "error": msg})
                        if self.error_log is not None:
                            comp = (
                                "alpha"
                                if "alpha" in source_name.lower()
                                else "web3"
                                if "web3" in source_name.lower()
                                else "announcements"
                            )
                            await self.error_log.log(
                                severity="WARNING",
                                component=comp,
                                error_type="TimeoutError",
                                message=f"Owner scan source '{source_name}' {msg}",
                                bot_action="reported timeout in owner scan summary, continued other sources",
                            )
                        return []
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Owner scan source %s failed: %s", source_name, exc)
                        report.failed_sources.append(
                            {"source": source_name, "error": str(exc)[:180]}
                        )
                        if self.error_log is not None:
                            comp = (
                                "alpha"
                                if "alpha" in source_name.lower()
                                else "web3"
                                if "web3" in source_name.lower()
                                else "announcements"
                            )
                            await self.error_log.log(
                                severity="ERROR",
                                component=comp,
                                error_type=type(exc).__name__,
                                message=f"Owner scan source '{source_name}' failed: {exc}",
                                exc=exc,
                                bot_action="reported in owner scan summary, existing events untouched",
                            )
                        return []

            # Stage 1: Fetch all official Binance sources concurrently with bounded semaphore
            await _notify_progress("spot_alpha_web3")
            source_tasks: list[Awaitable[list[EventCandidate]]] = []

            ann = self.checkers.get("announcements")
            if ann is not None:
                source_tasks.append(
                    _run_source(
                        "Binance Announcements (Spot / Alpha / Web3)",
                        ann.discover_candidates(bypass_cache=True),
                    )
                )

            web3 = self.checkers.get("web3")
            if web3 is not None:
                source_tasks.append(
                    _run_source(
                        "Binance Web3 DeFi",
                        web3.discover_defi_candidates(bypass_cache=True),
                    )
                )
                source_tasks.append(
                    _run_source(
                        "Binance Web3 Booster",
                        web3.discover_booster_candidates(bypass_cache=True),
                    )
                )

            booster_chk = self.checkers.get("booster")
            if booster_chk is not None:
                source_tasks.append(
                    _run_source(
                        "Binance Web3 Booster (Official API)",
                        booster_chk.discover_candidates(bypass_cache=True),
                    )
                )

            alpha = self.checkers.get("alpha")
            if alpha is not None:
                source_tasks.append(
                    _run_source(
                        "Binance Alpha Points",
                        alpha.discover_candidates(bypass_cache=True),
                    )
                )

            batches = await asyncio.gather(*source_tasks) if source_tasks else []
            all_candidates: list[EventCandidate] = []
            seen_keys: set[tuple[str, str]] = set()
            seen_urls: set[str] = set()
            for batch in batches:
                for cand in batch:
                    skey = (cand.source, cand.source_event_id)
                    ukey = (cand.official_url or "").strip().rstrip("/").lower()
                    if skey in seen_keys or (ukey and ukey in seen_urls):
                        continue
                    seen_keys.add(skey)
                    if ukey:
                        seen_urls.add(ukey)
                    all_candidates.append(cand)

            report.found = len(all_candidates)

            # Collect honest non-fatal dead-source warnings from checkers (e.g. Web3 Discover API status)
            for _chk_name, _chk in self.checkers.items():
                status_map = getattr(_chk, "last_source_status", None)
                if isinstance(status_map, dict):
                    already_reported = {fs["source"] for fs in report.failed_sources}
                    for src_key, st_info in status_map.items():
                        if (
                            isinstance(st_info, dict)
                            and (st_info.get("ok") is False or st_info.get("status") == "failed")
                            and src_key not in already_reported
                        ):
                            err_str = str(st_info.get("error") or "source failed")[:180]
                            report.failed_sources.append({"source": src_key, "error": err_str})
                            already_reported.add(src_key)

            # Priority ordering: Equal-share DeFi events (whole or per-session) are processed & notified FIRST!
            def _candidate_priority_key(cand: EventCandidate) -> tuple[int, int]:
                ex = cand.detail_en.get("extra_json") or {}
                is_eq_defi = cand.event_type == "defi" and (
                    bool(ex.get("is_equal_share"))
                    or ex.get("equal_share_scope") in ("all", "partial")
                    or any(
                        isinstance(s, dict) and s.get("is_equal_share")
                        for s in (ex.get("sessions") or [])
                    )
                )
                has_sessions = cand.event_type == "defi" and bool(ex.get("sessions"))
                return (0 if is_eq_defi else 1, 0 if has_sessions else 1)

            all_candidates.sort(key=_candidate_priority_key)

            # Stage 2: Validate, deduplicate, skip existing/hidden/deleted, enrich DeFi, add missing
            await _notify_progress("validating")
            for cand in all_candidates:
                if cand.event_type not in EVENT_TYPE_TO_SUBCATEGORY_KEY:
                    continue
                is_defi = cand.event_type == "defi"
                bucket = report.per_type.setdefault(
                    cand.event_type, {"found": 0, "added": 0, "skipped": 0, "needs_review": 0}
                )
                bucket["found"] += 1
                if is_defi:
                    report.defi_found += 1
                title = (cand.detail_en.get("title") or cand.source_event_id).strip()

                # Check if already present in DB by (source, source_event_id), official_url, or cross-source DeFi match
                existing = await self.db.get_event_by_source(
                    cand.source, cand.source_event_id
                )
                if existing is None and hasattr(self.db, "get_event_by_official_url"):
                    existing = await self.db.get_event_by_official_url(cand.official_url)
                if existing is None and is_defi and hasattr(self.event_service, "_find_matching_defi_event"):
                    existing = await self.event_service._find_matching_defi_event(cand)

                was_needs_review = bool(existing.get("needs_review")) if existing is not None else False
                was_broken_ended = bool(
                    existing is not None
                    and is_defi
                    and existing.get("status") == "ended"
                    and cand.end_at is not None
                )
                cand_ex = cand.detail_en.get("extra_json") or {}
                should_try_defi_enrich = bool(
                    existing is not None
                    and is_defi
                    and not existing.get("is_hidden")
                    and existing.get("status") not in ("hidden", "deleted")
                    and (
                        was_needs_review
                        or was_broken_ended
                        or existing.get("source") != cand.source
                        or bool(cand_ex.get("sessions"))
                        or bool(cand_ex.get("is_equal_share"))
                        or cand_ex.get("equal_share_scope") in ("all", "partial")
                        or cand.defi_vault is not None
                    )
                )

                if existing is None and is_event_already_ended(cand.end_at, now_utc=now_utc):
                    report.skipped += 1
                    bucket["skipped"] += 1
                    if is_defi:
                        report.defi_skipped += 1
                    continue

                if existing is not None and not should_try_defi_enrich:
                    report.skipped += 1
                    bucket["skipped"] += 1
                    if is_defi:
                        report.defi_skipped += 1
                    if existing.get("is_hidden") or existing.get("status") in (
                        "hidden",
                        "deleted",
                    ):
                        report.skipped_hidden_or_deleted += 1
                    continue

                # Brand-new running events notify once; existing published rows repair in place with zero backlog spam
                should_notify = existing is None or was_needs_review
                ev_row, action = await self.event_service.ingest_candidate(
                    cand, now_utc=now_utc, allow_ended=False, notify=should_notify
                )
                if (action == "created" or (action == "updated" and was_needs_review)) and ev_row is not None:
                    bucket["added"] += 1
                    if is_defi:
                        report.defi_added += 1
                    cat_en, cat_bn = EVENT_TYPE_CATEGORY_LABEL.get(
                        cand.event_type, (cand.event_type, cand.event_type)
                    )
                    report.newly_added.append(
                        {
                            "event_id": str(ev_row["id"]),
                            "title": title,
                            "category_en": cat_en,
                            "category_bn": cat_bn,
                        }
                    )
                elif action in (
                    "unchanged",
                    "updated",
                    "skipped_hidden_or_deleted",
                    "skipped_ended_new",
                    "skipped_tombstoned",
                    "skipped_expired_retention",
                    "rejected_keep_old",
                ):
                    report.skipped += 1
                    bucket["skipped"] += 1
                    if is_defi:
                        report.defi_skipped += 1
                    if action == "skipped_hidden_or_deleted":
                        report.skipped_hidden_or_deleted += 1
                else:
                    bucket["needs_review"] += 1
                    if is_defi:
                        report.defi_needs_review += 1
                    reason = (
                        (ev_row or {}).get("review_reason")
                        or "Failed pre-publish accuracy validation"
                    )
                    report.failed_invalid.append({"title": title, "reason": str(reason)})

            # Stage 3: Live on-chain counts + Spot leaderboards (concurrent, non-destructive)
            await _notify_progress("live_data")
            extra_tasks: list[Awaitable[Any]] = []

            async def _run_aux(name: str, coro: Awaitable[Any]) -> None:
                async with sem:
                    try:
                        await asyncio.wait_for(coro, timeout=self.source_timeout)
                    except asyncio.TimeoutError:
                        msg = f"timed out after {self.source_timeout:.0f}s"
                        logger.warning("Owner scan aux %s %s", name, msg)
                        report.failed_sources.append({"source": name, "error": msg})
                        if self.error_log is not None:
                            comp = "onchain" if "on-chain" in name.lower() else "leaderboard"
                            await self.error_log.log(
                                severity="WARNING",
                                component=comp,
                                error_type="TimeoutError",
                                message=f"Owner scan aux '{name}' {msg}",
                                bot_action="reported timeout in owner scan summary",
                            )
                    except Exception as exc:  # noqa: BLE001
                        err_txt = str(exc).strip() or type(exc).__name__
                        logger.warning("Owner scan aux %s failed: %s", name, err_txt)
                        report.failed_sources.append(
                            {"source": name, "error": err_txt[:180]}
                        )
                        if self.error_log is not None:
                            comp = "onchain" if "on-chain" in name.lower() else "leaderboard"
                            await self.error_log.log(
                                severity="ERROR",
                                component=comp,
                                error_type=type(exc).__name__,
                                message=f"Owner scan aux '{name}' failed: {err_txt}",
                                exc=exc,
                                bot_action="reported in owner scan summary, existing events untouched",
                            )

            lb = self.checkers.get("leaderboard")
            if lb is not None:
                extra_tasks.append(_run_aux("Spot Leaderboards", lb.run_once()))

            onchain = self.checkers.get("onchain")
            if onchain is not None:
                extra_tasks.append(_run_aux("On-Chain DeFi Vaults", onchain.run_once()))

            if extra_tasks:
                await asyncio.gather(*extra_tasks)

            # Backfill any existing events missing/stale BN translation (rate-limited, zero notifications)
            if self.translation_service is not None and hasattr(
                self.translation_service, "process_pending_and_backfill"
            ):
                try:
                    await asyncio.wait_for(
                        self.translation_service.process_pending_and_backfill(
                            limit=5, now_utc=now_utc
                        ),
                        timeout=self.source_timeout,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Owner scan BN translation backfill skipped: %s", exc)

            report.duration_seconds = time.monotonic() - started
            self._last_finished_monotonic = time.monotonic()

            try:
                await self.db.log_audit(
                    owner_id,
                    "owner_full_scan",
                    None,
                    report.to_audit_dict(),
                )
            except Exception as audit_exc:  # noqa: BLE001
                logger.warning("Owner scan audit log write failed: %s", type(audit_exc).__name__)
            return report
