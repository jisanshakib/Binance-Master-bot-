"""Owner-only full scan engine: 'Check All Events & Add' (§4, v1.23.1 hardened)."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

import httpx

from bot.checkers.alpha import (
    ALPHA_SOURCE_RETIRED_REASON,
    RetiredEndpointError,
)
from bot.checkers.http_client import FetchError
from bot.checkers.web3 import WEB3_DEFI_RETIRED_REASON
from bot.formatting import escape
from bot.i18n import normalize_lang, t
from bot.services.events import (
    EVENT_TYPE_TO_SUBCATEGORY_KEY,
    EventCandidate,
    is_event_already_ended,
    is_past_retention_window,
)

logger = logging.getLogger(__name__)

# Bounded, non-hanging manual scan defaults (independent per source; never touches automatic checkers)
DEFAULT_SCAN_COOLDOWN_SECONDS = 30.0
DEFAULT_SOURCE_TIMEOUT_SECONDS = 60.0
DEFAULT_TOTAL_SCAN_TIMEOUT_SECONDS = 240.0  # <= 5 minutes hard end-to-end cap
DEFAULT_MAX_SOURCE_RETRIES = 2  # at most 2 retries (max 3 attempts total)
DEFAULT_RETRY_BASE_DELAY = 1.0
DEFAULT_RETRY_MAX_DELAY = 15.0
DEFAULT_MAX_RETRY_AFTER_SECONDS = 30.0
DEFAULT_CIRCUIT_BREAKER_FAILURES = 3
DEFAULT_CMS_MAX_PAGES_PER_CATALOG = 5
DEFAULT_CMS_PAGE_SIZE = 20
DEFAULT_CMS_MAX_DETAIL_FETCHES = 60
DEFAULT_DETAIL_CONCURRENCY = 4
DEFAULT_DETAIL_TIMEOUT_SECONDS = 15.0
MAX_CONCURRENT_SOURCES = 3

# HTTP statuses that are permanent / non-retryable (WAF 202, dead endpoint 404, auth 401/403, client 400)
_NON_RETRYABLE_HTTP_STATUSES = frozenset({202, 400, 401, 403, 404, 410, 451})

EVENT_TYPE_CATEGORY_LABEL = {
    "spot_tournament": ("Binance Internal / Spot Trading Tournament", "বাইন্যান্স ইন্টারনাল / স্পট ট্রেডিং টুর্নামেন্ট"),
    "defi": ("Binance Web3 / DeFi Event", "বাইন্যান্স ওয়েব৩ / DeFi ইভেন্ট"),
    "booster": ("Binance Web3 / Booster Campaign", "বাইন্যান্স ওয়েব৩ / বুস্টার ক্যাম্পেইন"),
    "pre_tge": ("Binance Web3 / Pre-TGE", "বাইন্যান্স ওয়েব৩ / Pre-TGE"),
    "alpha_points": ("Binance Alpha / Alpha Points Events", "বাইন্যান্স আলফা / আলফা পয়েন্টস ইভেন্ট"),
    "alpha_trading": ("Binance Alpha / Alpha Trading Competition", "বাইন্যান্স আলফা / আলফা ট্রেডিং কম্পিটিশন"),
}


@dataclass
class SourceScanResult:
    """Honest per-source outcome recorded during a manual owner full scan."""

    source: str
    status: str  # "ok" | "partial" | "failed" | "skipped_budget"
    found: int = 0
    added: int = 0
    skipped: int = 0
    needs_review: int = 0
    failed_count: int = 0
    error: str | None = None
    attempts: int = 1
    duration_seconds: float = 0.0
    is_aux: bool = False


@dataclass
class ScanReport:
    status: str  # "completed" | "already_running" | "cooldown" | "cancelled"
    outcome: str = "success"  # "success" | "partial" | "all_failed" | "cancelled"
    cooldown_remaining: int = 0
    found: int = 0
    skipped: int = 0
    skipped_hidden_or_deleted: int = 0
    known_count: int = 0
    skipped_other_count: int = 0
    pending_review_count: int = 0
    failed_candidates_count: int = 0
    cancelled: bool = False
    gate_wait_ms: float = 0.0
    newly_added: list[dict[str, str]] = field(default_factory=list)
    failed_invalid: list[dict[str, str]] = field(default_factory=list)
    failed_sources: list[dict[str, str]] = field(default_factory=list)
    source_results: list[SourceScanResult] = field(default_factory=list)
    total_sources_checked: int = 0
    total_sources_failed: int = 0
    timed_out_total_cap: bool = False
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
            "outcome": self.outcome,
            "found": self.found,
            "skipped": self.skipped,
            "skipped_hidden_or_deleted": self.skipped_hidden_or_deleted,
            "known_count": self.known_count,
            "skipped_other_count": self.skipped_other_count,
            "pending_review_count": self.pending_review_count,
            "failed_candidates_count": self.failed_candidates_count,
            "cancelled": self.cancelled,
            "gate_wait_ms": round(self.gate_wait_ms, 1),
            "newly_added_count": len(self.newly_added),
            "newly_added_titles": [x["title"] for x in self.newly_added[:20]],
            "failed_invalid_count": len(self.failed_invalid),
            "failed_sources": [x["source"] for x in self.failed_sources],
            "total_sources_checked": self.total_sources_checked,
            "total_sources_failed": self.total_sources_failed,
            "timed_out_total_cap": self.timed_out_total_cap,
            "source_results": [
                {
                    "source": sr.source,
                    "status": sr.status,
                    "found": sr.found,
                    "added": sr.added,
                    "skipped": sr.skipped,
                    "needs_review": sr.needs_review,
                    "error": sr.error,
                    "attempts": sr.attempts,
                    "duration_seconds": round(sr.duration_seconds, 2),
                }
                for sr in self.source_results
            ],
            "defi_found": self.defi_found,
            "defi_added": self.defi_added,
            "defi_skipped": self.defi_skipped,
            "defi_needs_review": self.defi_needs_review,
            "per_type": self.per_type,
            "duration_seconds": round(self.duration_seconds, 2),
        }


def _is_retryable_scan_error(exc: BaseException) -> bool:
    """Return True if an exception is transient and eligible for bounded retry."""
    if isinstance(exc, RetiredEndpointError):
        return False
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException, httpx.TransportError, OSError)):
        return True
    if isinstance(exc, FetchError):
        sc = getattr(exc, "status_code", None)
        if sc in _NON_RETRYABLE_HTTP_STATUSES:
            return False
        if sc in (408, 429, 500, 502, 503, 504):
            return True
        low = str(exc).lower()
        if any(k in low for k in ("waf", "challenge", "404", "403", "401", "202")):
            return False
        return any(k in low for k in ("429", "timeout", "timed out", "502", "503", "504", "500", "reset", "connection"))
    return False


def _extract_retry_after_seconds(exc: BaseException) -> float | None:
    if isinstance(exc, FetchError):
        ra = getattr(exc, "retry_after", None)
        if ra is not None:
            try:
                val = float(ra)
                if val >= 0:
                    return val
            except (TypeError, ValueError):
                return None
    return None


def _short_error_reason(exc: BaseException, timeout_s: float, attempts: int) -> str:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        if attempts > 1:
            return f"timeout after {attempts} attempts ({timeout_s:.0f}s each)"
        return f"timed out after {timeout_s:.0f}s"
    txt = str(exc).strip() or type(exc).__name__
    if attempts > 1 and "attempt" not in txt.lower() and "retr" not in txt.lower():
        txt = f"{txt} (after {attempts} attempts)"
    return txt[:180]


def format_scan_progress(progress: dict[str, Any], lang: str) -> str:
    """Render live per-source progress update while a manual owner full scan is running (BN + EN)."""
    norm = normalize_lang(lang)
    stage = str(progress.get("stage") or "sweeping")
    completed: list[dict[str, Any]] = list(progress.get("completed_sources") or [])
    total_sources = int(progress.get("total_sources") or 0)
    found_so_far = int(progress.get("found_so_far") or 0)

    if stage == "validating":
        stage_line = t(norm, "scan_progress_validating")
    elif stage == "live_data":
        stage_line = t(norm, "scan_progress_live")
    else:
        stage_line = t(norm, "scan_progress_start")

    if not completed:
        return stage_line

    lines: list[str] = [
        t(norm, "scan_progress_sources_header"),
        t(norm, "scan_progress_found_so_far", found=found_so_far)
        + (f" ({len(completed)}/{total_sources})" if total_sources > 0 else ""),
    ]
    for item in completed[-10:]:
        src = escape(str(item.get("source") or ""))
        st = str(item.get("status") or "ok")
        cnt = int(item.get("found") or 0)
        if st == "failed":
            err = escape(str(item.get("error") or "failed")[:80])
            lbl = "ব্যর্থ" if norm == "bn" else "failed"
            lines.append(f"  ❌ <b>{src}</b>: {lbl} ({err})")
        elif st == "partial":
            lbl = f"{cnt} পাওয়া (আংশিক)" if norm == "bn" else f"{cnt} found (partial)"
            lines.append(f"  ⚠️ <b>{src}</b>: {lbl}")
        else:
            lbl = f"{cnt} পাওয়া গেছে" if norm == "bn" else f"{cnt} found"
            lines.append(f"  ✅ <b>{src}</b>: {lbl}")

    if stage == "validating":
        lines.append(
            "\n<i>ইভেন্টগুলো যাচাই ও যোগ করা হচ্ছে…</i>"
            if norm == "bn"
            else "\n<i>Validating discovered events &amp; adding missing ones…</i>"
        )
    elif stage == "live_data":
        lines.append(
            "\n<i>স্পট লিডারবোর্ড ও অন-চেইন DeFi ডেটা আপডেট হচ্ছে…</i>"
            if norm == "bn"
            else "\n<i>Updating Spot leaderboards &amp; on-chain DeFi counts…</i>"
        )
    return "\n".join(lines)


def format_scan_summary(report: ScanReport, lang: str) -> str:
    """Format owner-only localized summary report (never hides source errors as 'no events')."""
    norm = normalize_lang(lang)
    if report.status == "already_running":
        return t(norm, "scan_already_running")
    if report.status == "cooldown":
        return t(norm, "scan_cooldown", seconds=report.cooldown_remaining)

    dur_str = f"{report.duration_seconds:.1f}s"

    # Never report an all-failed or cancelled scan as "Found: 0" success!
    if report.status == "cancelled" or report.outcome == "cancelled":
        lines = [
            t(
                norm,
                "scan_summary_cancelled_header",
                found=report.found,
                skipped=report.skipped,
                added=len(report.newly_added),
                invalid=len(report.failed_invalid),
                duration=dur_str,
            )
        ]
    elif report.outcome == "all_failed":
        lines = [
            t(norm, "scan_summary_all_failed_header", duration=dur_str)
        ]
    elif report.outcome == "partial":
        lines = [
            t(
                norm,
                "scan_summary_partial_header",
                found=report.found,
                skipped=report.skipped,
                added=len(report.newly_added),
                invalid=len(report.failed_invalid),
                duration=dur_str,
            )
        ]
    else:
        lines = [
            t(
                norm,
                "scan_summary_header",
                found=report.found,
                skipped=report.skipped,
                added=len(report.newly_added),
                invalid=len(report.failed_invalid),
                duration=dur_str,
            )
        ]

    # Explicit reconciled accounting formula
    added_n = len(report.newly_added)
    pending_n = report.pending_review_count or len(report.failed_invalid)
    known_n = report.known_count
    skipped_other_n = report.skipped_other_count
    if known_n == 0 and skipped_other_n == 0 and report.skipped > 0:
        skipped_other_n = report.skipped
    failed_cand_n = report.failed_candidates_count
    failed_feeds_n = len(report.failed_sources)
    if norm == "bn":
        lines.append(
            f"<i>হিসাব: নতুন {added_n} + বিদ্যমান {known_n} + পেন্ডিং {pending_n} + স্কিপড {skipped_other_n} + ব্যর্থ {failed_cand_n} = {report.found} | ব্যর্থ ফিড: {failed_feeds_n}</i>"
        )
    else:
        lines.append(
            f"<i>Reconciled: {added_n} new + {known_n} known + {pending_n} pending + {skipped_other_n} skipped + {failed_cand_n} failed = {report.found} | failed feeds: {failed_feeds_n}</i>"
        )

    if report.timed_out_total_cap:
        lines.append(f"\n{t(norm, 'scan_total_cap_note')}")

    # Honest per-source breakdown (found / added / skipped / needs_review / failed + reason)
    if report.source_results:
        lines.append(f"\n<b>{t(norm, 'scan_section_per_source')}:</b>")
        for sr in report.source_results:
            src_esc = escape(sr.source)
            if sr.status == "unavailable":
                err_esc = escape(sr.error or "unavailable")
                if norm == "bn":
                    lines.append(
                        f"  ℹ️ <b>{src_esc}</b>: অনুপলব্ধ ({err_esc})"
                    )
                else:
                    lines.append(
                        f"  ℹ️ <b>{src_esc}</b>: unavailable ({err_esc})"
                    )
                continue
            if sr.status == "failed" or sr.status == "skipped_budget":
                err_esc = escape(sr.error or "failed")
                if norm == "bn":
                    lines.append(
                        f"  ❌ <b>{src_esc}</b>: ব্যর্থ ({err_esc}) — আগের ইভেন্ট অপরিবর্তিত, পরে আবার চেষ্টা করুন"
                    )
                else:
                    lines.append(
                        f"  ❌ <b>{src_esc}</b>: failed ({err_esc}) — existing events untouched, try again later"
                    )
            elif sr.is_aux:
                if norm == "bn":
                    lines.append(f"  ✅ <b>{src_esc}</b>: আপডেট হয়েছে ({sr.duration_seconds:.1f}s)")
                else:
                    lines.append(f"  ✅ <b>{src_esc}</b>: updated ({sr.duration_seconds:.1f}s)")
            elif sr.status == "partial":
                err_esc = escape(sr.error or "partial")
                if norm == "bn":
                    lines.append(
                        f"  ⚠️ <b>{src_esc}</b>: পাওয়া={sr.found}, যোগ={sr.added}, স্কিপ={sr.skipped}, "
                        f"রিভিউ={sr.needs_review} (আংশিক: {err_esc})"
                    )
                else:
                    lines.append(
                        f"  ⚠️ <b>{src_esc}</b>: found={sr.found}, added={sr.added}, skipped={sr.skipped}, "
                        f"review={sr.needs_review} (partial: {err_esc})"
                    )
            else:
                if norm == "bn":
                    lines.append(
                        f"  ✅ <b>{src_esc}</b>: পাওয়া={sr.found}, যোগ={sr.added}, স্কিপ={sr.skipped}, রিভিউ={sr.needs_review}"
                    )
                else:
                    lines.append(
                        f"  ✅ <b>{src_esc}</b>: found={sr.found}, added={sr.added}, skipped={sr.skipped}, review={sr.needs_review}"
                    )

    if report.newly_added:
        lines.append(f"\n<b>{t(norm, 'scan_section_added')}:</b>")
        for item in report.newly_added[:15]:
            cat = item["category_bn"] if norm == "bn" else item["category_en"]
            lines.append(f"  ✅ <b>{escape(item['title'])}</b> — <i>{escape(cat)}</i>")
        if len(report.newly_added) > 15:
            extra_n = len(report.newly_added) - 15
            lines.append(
                f"  <i>...আরও {extra_n}টি</i>" if norm == "bn" else f"  <i>...and {extra_n} more</i>"
            )

    if report.outcome != "all_failed":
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
            lines.append(f"\n<b>{t(norm, 'scan_section_per_type')}:</b>\n" + "\n".join(type_lines))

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
    """Runs an on-demand independent per-source full scan across all 3 categories / 6 event types.

    READ-ONLY through existing checker clients/locks: never reschedules, pauses, resets,
    or modifies the automatic background checking system.
    """

    def __init__(
        self,
        db: Any,
        event_service: Any,
        checkers: dict[str, Any],
        *,
        cooldown_seconds: float = DEFAULT_SCAN_COOLDOWN_SECONDS,
        source_timeout: float = DEFAULT_SOURCE_TIMEOUT_SECONDS,
        total_timeout: float = DEFAULT_TOTAL_SCAN_TIMEOUT_SECONDS,
        max_source_retries: int = DEFAULT_MAX_SOURCE_RETRIES,
        retry_base_delay: float = DEFAULT_RETRY_BASE_DELAY,
        retry_max_delay: float = DEFAULT_RETRY_MAX_DELAY,
        max_retry_after_seconds: float = DEFAULT_MAX_RETRY_AFTER_SECONDS,
        circuit_breaker_threshold: int = DEFAULT_CIRCUIT_BREAKER_FAILURES,
        cms_max_pages_per_catalog: int = DEFAULT_CMS_MAX_PAGES_PER_CATALOG,
        cms_page_size: int = DEFAULT_CMS_PAGE_SIZE,
        cms_max_detail_fetches: int = DEFAULT_CMS_MAX_DETAIL_FETCHES,
        detail_concurrency: int = DEFAULT_DETAIL_CONCURRENCY,
        detail_timeout: float = DEFAULT_DETAIL_TIMEOUT_SECONDS,
        max_concurrency: int = MAX_CONCURRENT_SOURCES,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
        error_log: Any | None = None,
        translation_service: Any | None = None,
    ) -> None:
        self.db = db
        self.event_service = event_service
        self.checkers = checkers
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.source_timeout = max(0.05, float(source_timeout))
        self.total_timeout = max(self.source_timeout, float(total_timeout))
        self.max_source_retries = max(0, min(int(max_source_retries), 2))
        self.retry_base_delay = max(0.0, float(retry_base_delay))
        self.retry_max_delay = max(0.0, float(retry_max_delay))
        self.max_retry_after_seconds = max(0.0, float(max_retry_after_seconds))
        self.circuit_breaker_threshold = max(1, int(circuit_breaker_threshold))
        self.cms_max_pages_per_catalog = max(1, int(cms_max_pages_per_catalog))
        self.cms_page_size = max(1, int(cms_page_size))
        self.cms_max_detail_fetches = max(1, int(cms_max_detail_fetches))
        self.detail_concurrency = max(1, int(detail_concurrency))
        self.detail_timeout = max(0.05, float(detail_timeout))
        self.max_concurrency = max(1, int(max_concurrency))
        self._sleep = sleep_fn
        self._jitter = jitter_fn
        self.error_log = error_log
        self.translation_service = translation_service
        self._scan_lock = asyncio.Lock()
        self._last_finished_monotonic: float = 0.0
        self._cancel_event: asyncio.Event | None = None
        self._active_task: asyncio.Task[ScanReport] | None = None

    def _is_cancelled(self) -> bool:
        return bool(self._cancel_event is not None and self._cancel_event.is_set())

    def request_cancel(self) -> bool:
        """Signal any active owner full scan to stop cleanly at the next safe checkpoint."""
        if not self.is_running or self._cancel_event is None:
            return False
        self._cancel_event.set()
        return True

    async def wait_for_active_scan(self, timeout: float | None = None) -> ScanReport | None:
        task = self._active_task
        if task is None:
            return None
        if timeout is not None:
            return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        return await task

    def start_background_scan(
        self,
        owner_id: int,
        progress_cb: Callable[[str], Awaitable[None]] | None = None,
        now_utc: datetime | None = None,
        *,
        on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_complete: Callable[[ScanReport | None, BaseException | None], Awaitable[None]] | None = None,
    ) -> tuple[bool, ScanReport | None, asyncio.Task[ScanReport] | None]:
        """Launch run_full_scan in a background asyncio.Task without blocking the caller."""
        if self._scan_lock.locked() or (self._active_task is not None and not self._active_task.done()):
            return False, ScanReport(status="already_running"), None
        rem_cd = self.cooldown_remaining_seconds()
        if rem_cd > 0:
            return False, ScanReport(status="cooldown", cooldown_remaining=rem_cd), None

        async def _runner() -> ScanReport:
            try:
                rep = await self.run_full_scan(
                    owner_id=owner_id,
                    progress_cb=progress_cb,
                    now_utc=now_utc,
                    on_progress=on_progress,
                )
            except Exception as exc:  # noqa: BLE001
                if on_complete is not None:
                    try:
                        await on_complete(None, exc)
                    except Exception:  # noqa: BLE001
                        pass
                raise
            if on_complete is not None:
                try:
                    await on_complete(rep, None)
                except Exception:  # noqa: BLE001
                    pass
            return rep

        task = asyncio.create_task(_runner(), name=f"bme-owner-scan-{owner_id}")
        self._active_task = task

        def _cleanup_task(t: asyncio.Task[ScanReport]) -> None:
            if self._active_task is t:
                self._active_task = None

        task.add_done_callback(_cleanup_task)
        return True, None, task

    @property
    def is_running(self) -> bool:
        return self._scan_lock.locked()

    def cooldown_remaining_seconds(self) -> int:
        if self._last_finished_monotonic <= 0 or self.cooldown_seconds <= 0:
            return 0
        elapsed = time.monotonic() - self._last_finished_monotonic
        if elapsed < self.cooldown_seconds:
            return max(1, int(self.cooldown_seconds - elapsed + 0.999))
        return 0

    def _compute_backoff(self, attempt: int, exc: BaseException) -> float:
        ra = _extract_retry_after_seconds(exc)
        if ra is not None:
            return min(ra, self.max_retry_after_seconds)
        base = min(self.retry_base_delay * (2**attempt), self.retry_max_delay)
        jitter = max(0.0, float(self._jitter(0.0, max(0.0, base * 0.25)))) if base > 0 else 0.0
        return min(base + jitter, self.retry_max_delay)

    async def _call_with_retry(
        self,
        op_factory: Callable[[], Awaitable[Any]],
        *,
        attempt_timeout: float,
        scan_deadline: float,
        max_retries: int | None = None,
    ) -> tuple[Any, int]:
        """Run an async read operation with bounded timeout, retries, backoff+jitter, Retry-After & circuit breaker."""
        retries = self.max_source_retries if max_retries is None else max(0, min(max_retries, 2))
        consecutive_failures = 0
        last_exc: BaseException | None = None

        for attempt in range(retries + 1):
            remaining_total = scan_deadline - time.monotonic()
            if remaining_total <= 0.02:
                raise asyncio.TimeoutError("total scan time cap reached")
            eff_timeout = min(attempt_timeout, remaining_total)
            try:
                res = await asyncio.wait_for(op_factory(), timeout=eff_timeout)
                return res, attempt + 1
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                consecutive_failures += 1
                if (
                    not _is_retryable_scan_error(exc)
                    or attempt >= retries
                    or consecutive_failures >= self.circuit_breaker_threshold
                ):
                    break
                delay = self._compute_backoff(attempt, exc)
                remaining_after = scan_deadline - time.monotonic()
                if remaining_after <= delay + 0.05:
                    break
                if delay > 0:
                    await self._sleep(delay)

        assert last_exc is not None
        setattr(last_exc, "_scan_attempts", consecutive_failures)
        raise last_exc

    async def _scan_cms_announcements(
        self,
        ann: Any,
        *,
        scan_deadline: float,
        now_utc: datetime | None,
    ) -> tuple[list[EventCandidate], list[dict[str, str]], bool]:
        """Chunked, early-stopping, partial-success manual CMS sweep using ann.http read-only.

        Does NOT modify AnnouncementChecker's automatic polling path, schedule, or intervals.
        Returns (candidates, partial_errors, any_catalog_succeeded).
        """
        from bot.checkers.announcements import (
            CATALOG_PAGES,
            CMS_LIST_URL,
            _extract_body_text,
            _extract_landing_url,
            apply_verified_defi_fallback,
            classify_announcement,
            parse_announcement_to_candidates,
        )

        source_deadline = min(scan_deadline, time.monotonic() + self.source_timeout)
        articles: list[dict[str, Any]] = []
        seen_codes: set[str] = set()
        partial_errors: list[dict[str, str]] = []
        succeeded_catalogs = 0
        cms_consecutive_failures = 0

        batch_tomb_codes: set[str] | None = None
        if self.db is not None and hasattr(self.db, "list_known_tombstone_and_ended_codes"):
            try:
                batch_tomb_codes, _ = await self.db.list_known_tombstone_and_ended_codes()
            except Exception:  # noqa: BLE001
                batch_tomb_codes = None

        # 1. Sweep CMS catalogs independently in bounded pages with early-stop & loop guards
        for catalog_id, default_pages in CATALOG_PAGES:
            if self._is_cancelled():
                break
            if cms_consecutive_failures >= self.circuit_breaker_threshold:
                partial_errors.append(
                    {
                        "source": f"Binance CMS catalog {catalog_id}",
                        "error": "circuit breaker tripped after repeated CMS failures",
                    }
                )
                break
            cap = min(default_pages, self.cms_max_pages_per_catalog)
            catalog_ok = False
            catalog_failures = 0

            for page_no in range(1, cap + 1):
                if self._is_cancelled():
                    break
                rem = min(source_deadline, scan_deadline) - time.monotonic()
                if rem <= 0.05:
                    partial_errors.append(
                        {
                            "source": f"Binance CMS catalog {catalog_id}",
                            "error": f"stopped at page {page_no}/{cap} (time budget reached)",
                        }
                    )
                    break

                try:
                    payload, _ = await self._call_with_retry(
                        lambda cid=catalog_id, pno=page_no: ann.http.get_json(
                            CMS_LIST_URL,
                            params={
                                "type": 1,
                                "catalogId": cid,
                                "pageNo": pno,
                                "pageSize": self.cms_page_size,
                            },
                            bypass_cache=True,
                            raise_on_error=True,
                        ),
                        attempt_timeout=min(self.detail_timeout, rem),
                        scan_deadline=min(source_deadline, scan_deadline),
                    )
                except Exception as exc:  # noqa: BLE001
                    catalog_failures += 1
                    cms_consecutive_failures += 1
                    attempts = int(getattr(exc, "_scan_attempts", 1))
                    err_msg = _short_error_reason(exc, min(self.detail_timeout, self.source_timeout), attempts)
                    logger.warning(
                        "Owner scan CMS catalog=%s page=%s failed: %s", catalog_id, page_no, err_msg
                    )
                    partial_errors.append(
                        {"source": f"Binance CMS catalog {catalog_id}", "error": err_msg}
                    )
                    break

                if not payload or not isinstance(payload.get("data"), dict):
                    break

                catalog_ok = True
                cms_consecutive_failures = 0
                raw_in_page = 0
                new_in_page = 0
                unhandled_in_page = 0

                for cat in payload["data"].get("catalogs") or []:
                    for art in cat.get("articles") or []:
                        raw_in_page += 1
                        code = str(art.get("code") or art.get("id") or "").strip()
                        if not code or code in seen_codes:
                            continue
                        seen_codes.add(code)
                        new_in_page += 1
                        if batch_tomb_codes is not None:
                            is_tomb = code in batch_tomb_codes
                        else:
                            is_tomb = await ann._is_tombstoned(code) if hasattr(ann, "_is_tombstoned") else False
                        if not is_tomb:
                            unhandled_in_page += 1
                            articles.append(art)

                # Early-stop guards: short page, duplicate/endless page, or all tombstoned
                if raw_in_page < self.cms_page_size or new_in_page == 0 or unhandled_in_page == 0:
                    break

            if catalog_ok:
                succeeded_catalogs += 1

        if succeeded_catalogs == 0:
            if self._is_cancelled():
                return [], partial_errors, False
            err_summary = (
                partial_errors[0]["error"]
                if partial_errors
                else f"timed out after {self.source_timeout:.0f}s"
            )
            raise FetchError(err_summary)

        # 2. Pre-filter articles and fetch details with bounded concurrency & hard fetch cap
        to_inspect: list[tuple[str, str, str | None]] = []
        for art in articles:
            code = str(art.get("code") or art.get("id") or "").strip()
            title = str(art.get("title") or "").strip()
            if not code or not title:
                continue
            pre_cls = classify_announcement(title, "")
            needs_body = pre_cls is None and hasattr(ann, "_title_needs_body_inspection") and ann._title_needs_body_inspection(title)
            if pre_cls is None and not needs_body:
                continue
            to_inspect.append((code, title, pre_cls))
            if len(to_inspect) >= self.cms_max_detail_fetches:
                break

        detail_sem = asyncio.Semaphore(self.detail_concurrency)
        detail_failures = 0
        detail_breaker_tripped = False

        async def _inspect_article(code: str, title: str, pre_cls: str | None) -> list[EventCandidate]:
            nonlocal detail_failures, detail_breaker_tripped
            if detail_breaker_tripped or self._is_cancelled():
                return []
            rem = min(source_deadline, scan_deadline) - time.monotonic()
            if rem <= 0.05:
                return []
            try:
                from bot.perf import GLOBAL_BG_GATE, PRIORITY_P1

                await GLOBAL_BG_GATE.yield_unit_if_pressure(
                    "owner_full_scan", priority=PRIORITY_P1, max_deferral_seconds=10.0
                )
            except Exception:  # noqa: BLE001
                pass
            if self._is_cancelled():
                return []
            async with detail_sem:
                if detail_breaker_tripped:
                    return []
                rem = min(source_deadline, scan_deadline) - time.monotonic()
                if rem <= 0.05:
                    return []
                try:
                    detail, _ = await self._call_with_retry(
                        lambda c=code: ann.fetch_article_detail(
                            c, bypass_cache=True, raise_on_error=True
                        ),
                        attempt_timeout=min(self.detail_timeout, rem),
                        scan_deadline=min(source_deadline, scan_deadline),
                        max_retries=1,
                    )
                    detail_failures = 0
                except Exception as exc:  # noqa: BLE001
                    detail_failures += 1
                    if detail_failures >= self.circuit_breaker_threshold:
                        detail_breaker_tripped = True
                    logger.warning("Owner scan article detail failed (code=%s): %s", code, exc)
                    return []

                if not detail:
                    return []
                body = _extract_body_text(detail)
                if pre_cls is None and classify_announcement(title, body) is None:
                    return []
                landing_url = _extract_landing_url(detail, body)
                parsed_cands = parse_announcement_to_candidates(
                    code, title, body, landing_url=landing_url
                )
                out: list[EventCandidate] = []
                for cand in parsed_cands:
                    rem_e = min(source_deadline, scan_deadline) - time.monotonic()
                    if (
                        cand.event_type == "defi"
                        and landing_url
                        and hasattr(ann, "_enrich_defi_candidate_from_landing")
                        and rem_e > 0.1
                    ):
                        try:
                            enriched = await asyncio.wait_for(
                                ann._enrich_defi_candidate_from_landing(
                                    code, title, body, landing_url, cand, bypass_cache=True
                                ),
                                timeout=min(self.detail_timeout, rem_e),
                            )
                            cand = enriched
                        except asyncio.TimeoutError:
                            cand = apply_verified_defi_fallback(code, landing_url, cand)
                            partial_errors.append(
                                {
                                    "source": f"official_campaign_page:{landing_url}",
                                    "error": f"timed out after {min(self.detail_timeout, rem_e):.0f}s",
                                }
                            )
                        except Exception:  # noqa: BLE001
                            cand = apply_verified_defi_fallback(code, landing_url, cand)
                    if cand is None:
                        continue
                    cand_src_id = cand.source_event_id
                    if cand_src_id != code and hasattr(ann, "_is_tombstoned") and await ann._is_tombstoned(cand_src_id):
                        continue
                    if is_past_retention_window(cand.end_at, now_utc=now_utc):
                        continue
                    if is_event_already_ended(cand.end_at, now_utc=now_utc):
                        existing_ev = None
                        if self.db is not None and hasattr(self.db, "get_event_by_source"):
                            existing_ev = await self.db.get_event_by_source("binance_announcement", cand_src_id)
                        if existing_ev is None and self.db is not None and hasattr(self.db, "get_event_by_official_url"):
                            url_match = await self.db.get_event_by_official_url(cand.official_url)
                            if url_match is not None and url_match.get("event_type") == cand.event_type:
                                existing_ev = url_match
                        if existing_ev is None:
                            if cand.end_at is not None and hasattr(ann, "_record_ended_seen_marker"):
                                await ann._record_ended_seen_marker(
                                    cand_src_id, cand.end_at, official_url=cand.official_url, now_utc=now_utc
                                )
                            continue
                    out.append(cand)
                return out

        inspected_batches = (
            await asyncio.gather(*[_inspect_article(c, ti, pc) for c, ti, pc in to_inspect])
            if to_inspect
            else []
        )
        candidates: list[EventCandidate] = []
        for b in inspected_batches:
            candidates.extend(b)

        return candidates, partial_errors, True

    async def run_full_scan(
        self,
        owner_id: int,
        progress_cb: Callable[[str], Awaitable[None]] | None = None,
        now_utc: datetime | None = None,
        *,
        on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> ScanReport:
        """Execute one global full scan. Refuses concurrent runs, enforces cooldown and hard caps."""
        if self._scan_lock.locked():
            return ScanReport(status="already_running")

        rem_cd = self.cooldown_remaining_seconds()
        if rem_cd > 0:
            return ScanReport(status="cooldown", cooldown_remaining=rem_cd)

        async with self._scan_lock:
            from bot.perf import GLOBAL_BG_GATE, GLOBAL_PERF, PRIORITY_P1

            self._cancel_event = asyncio.Event()
            perf_started = GLOBAL_PERF.start_job("owner_full_scan", "owner_full_scan", stage="gate_wait")
            gate_wait_ms = 0.0
            try:
                async with GLOBAL_BG_GATE.acquire("owner_full_scan", priority=PRIORITY_P1) as gw_ms:
                    gate_wait_ms = float(gw_ms or 0.0)
                    report = await self._run_full_scan_locked(
                        owner_id=owner_id,
                        progress_cb=progress_cb,
                        now_utc=now_utc,
                        on_progress=on_progress,
                        gate_wait_ms=gate_wait_ms,
                    )
                    perf_outcome = "cancelled" if report.cancelled else ("ok" if report.outcome == "success" else report.outcome)
                    GLOBAL_PERF.finish_job(
                        "owner_full_scan",
                        "owner_full_scan",
                        perf_started,
                        items=report.found,
                        deliveries=len(report.newly_added),
                        outcome=perf_outcome,
                        gate_wait_ms=gate_wait_ms,
                        manual=True,
                    )
                    return report
            except BaseException as exc:
                GLOBAL_PERF.finish_job(
                    "owner_full_scan",
                    "owner_full_scan",
                    perf_started,
                    items=0,
                    deliveries=0,
                    outcome=f"err:{type(exc).__name__}",
                    gate_wait_ms=gate_wait_ms,
                    manual=True,
                )
                raise
            finally:
                self._cancel_event = None

    async def _run_full_scan_locked(
        self,
        *,
        owner_id: int,
        progress_cb: Callable[[str], Awaitable[None]] | None,
        now_utc: datetime | None,
        on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None,
        gate_wait_ms: float,
    ) -> ScanReport:
        if True:
            started = time.monotonic()
            scan_deadline = started + self.total_timeout
            report = ScanReport(status="completed", gate_wait_ms=gate_wait_ms)
            sem = asyncio.Semaphore(self.max_concurrency)
            completed_progress: list[dict[str, Any]] = []
            progress_lock = asyncio.Lock()
            running_found_so_far = 0
            total_discovery_sources = 0

            async def _emit_progress(stage: str) -> None:
                if progress_cb is not None:
                    try:
                        await progress_cb(stage)
                    except Exception:  # noqa: BLE001
                        pass
                if on_progress is not None:
                    try:
                        await on_progress(
                            {
                                "stage": stage,
                                "completed_sources": list(completed_progress),
                                "total_sources": total_discovery_sources,
                                "found_so_far": running_found_so_far,
                            }
                        )
                    except Exception:  # noqa: BLE001
                        pass

            def _error_component(source_name: str) -> str:
                low = source_name.lower()
                if "alpha" in low:
                    return "alpha"
                if "web3" in low or "booster" in low or "defi" in low:
                    return "web3"
                if "on-chain" in low:
                    return "onchain"
                if "leaderboard" in low:
                    return "leaderboard"
                return "announcements"

            async def _log_source_error(source_name: str, exc: BaseException, msg: str) -> None:
                if self.error_log is None:
                    return
                is_to = isinstance(exc, (asyncio.TimeoutError, TimeoutError))
                try:
                    await self.error_log.log(
                        severity="WARNING" if is_to else "ERROR",
                        component=_error_component(source_name),
                        error_type="TimeoutError" if is_to else type(exc).__name__,
                        message=f"Owner scan source '{source_name}' failed: {msg}",
                        exc=None if is_to else exc,
                        bot_action="reported in owner scan summary, existing events untouched",
                    )
                except Exception:  # noqa: BLE001
                    pass

            # Build independent discovery source jobs
            from bot.checkers.announcements import AnnouncementChecker

            source_specs: list[tuple[str, Callable[[], Awaitable[tuple[list[EventCandidate], list[dict[str, str]]]]]]] = []

            ann = self.checkers.get("announcements")
            if ann is not None:
                use_chunked_cms = (
                    isinstance(ann, AnnouncementChecker)
                    and type(ann).discover_candidates is AnnouncementChecker.discover_candidates
                    and getattr(ann, "http", None) is not None
                )
                if use_chunked_cms:

                    async def _ann_chunked() -> tuple[list[EventCandidate], list[dict[str, str]]]:
                        cands, p_errs, _ = await self._scan_cms_announcements(
                            ann, scan_deadline=scan_deadline, now_utc=now_utc
                        )
                        return cands, p_errs

                    source_specs.append(("Binance Announcements (Spot / Alpha / Web3)", _ann_chunked))
                else:

                    async def _ann_direct(a: Any = ann) -> tuple[list[EventCandidate], list[dict[str, str]]]:
                        cands = await a.discover_candidates(bypass_cache=True)
                        return list(cands or []), []

                    source_specs.append(("Binance Announcements (Spot / Alpha / Web3)", _ann_direct))

            web3 = self.checkers.get("web3")
            if web3 is not None:

                async def _web3_defi(w: Any = web3) -> tuple[list[EventCandidate], list[dict[str, str]]]:
                    return list(await w.discover_defi_candidates(bypass_cache=True) or []), []

                async def _web3_booster(w: Any = web3) -> tuple[list[EventCandidate], list[dict[str, str]]]:
                    return list(await w.discover_booster_candidates(bypass_cache=True) or []), []

                source_specs.append(("Binance Web3 DeFi", _web3_defi))
                source_specs.append(("Binance Web3 Booster", _web3_booster))

            booster_chk = self.checkers.get("booster")
            if booster_chk is not None:

                async def _booster_api(b: Any = booster_chk) -> tuple[list[EventCandidate], list[dict[str, str]]]:
                    return list(await b.discover_candidates(bypass_cache=True) or []), []

                source_specs.append(("Binance Web3 Booster (Official API)", _booster_api))

            alpha = self.checkers.get("alpha")
            if alpha is not None:

                async def _alpha_api(a: Any = alpha) -> tuple[list[EventCandidate], list[dict[str, str]]]:
                    return list(await a.discover_candidates(bypass_cache=True) or []), []

                source_specs.append(("Binance Alpha Points", _alpha_api))

            total_discovery_sources = len(source_specs)
            report.total_sources_checked = total_discovery_sources
            source_result_map: dict[str, SourceScanResult] = {}

            async def _run_discovery_source(
                source_name: str,
                fn: Callable[[], Awaitable[tuple[list[EventCandidate], list[dict[str, str]]]]],
                *,
                handles_own_retry: bool = False,
            ) -> tuple[str, list[EventCandidate], SourceScanResult, list[dict[str, str]]]:
                nonlocal running_found_so_far
                async with sem:
                    s_start = time.monotonic()
                    rem_total = scan_deadline - s_start
                    if rem_total <= 0.05:
                        report.timed_out_total_cap = True
                        sr = SourceScanResult(
                            source=source_name,
                            status="skipped_budget",
                            failed_count=1,
                            error="total scan time cap reached",
                            attempts=0,
                            duration_seconds=0.0,
                        )
                        async with progress_lock:
                            completed_progress.append(
                                {"source": source_name, "status": "failed", "found": 0, "error": sr.error}
                            )
                        await _emit_progress("spot_alpha_web3")
                        return source_name, [], sr, []

                    try:
                        if handles_own_retry:
                            cands, p_errs = await asyncio.wait_for(
                                fn(), timeout=min(self.source_timeout, rem_total)
                            )
                            attempts = 1
                        else:
                            (cands, p_errs), attempts = await self._call_with_retry(
                                fn,
                                attempt_timeout=self.source_timeout,
                                scan_deadline=scan_deadline,
                            )
                        dur = time.monotonic() - s_start
                        st = "partial" if p_errs else "ok"
                        sr = SourceScanResult(
                            source=source_name,
                            status=st,
                            found=len(cands),
                            error=(p_errs[0]["error"] if p_errs else None),
                            attempts=attempts,
                            duration_seconds=dur,
                        )
                        async with progress_lock:
                            running_found_so_far += len(cands)
                            completed_progress.append(
                                {
                                    "source": source_name,
                                    "status": st,
                                    "found": len(cands),
                                    "error": sr.error,
                                }
                            )
                        await _emit_progress("spot_alpha_web3")
                        return source_name, cands, sr, p_errs
                    except RetiredEndpointError as ret_exc:
                        dur = time.monotonic() - s_start
                        msg = str(ret_exc)[:180]
                        sr = SourceScanResult(
                            source=source_name,
                            status="unavailable",
                            failed_count=0,
                            error=msg,
                            attempts=1,
                            duration_seconds=dur,
                        )
                        async with progress_lock:
                            completed_progress.append(
                                {"source": source_name, "status": "unavailable", "found": 0, "error": msg}
                            )
                        await _emit_progress("spot_alpha_web3")
                        return source_name, [], sr, []
                    except Exception as exc:  # noqa: BLE001
                        dur = time.monotonic() - s_start
                        attempts = int(getattr(exc, "_scan_attempts", 1))
                        if "total scan time cap" in str(exc).lower():
                            report.timed_out_total_cap = True
                        msg = _short_error_reason(exc, self.source_timeout, attempts)
                        logger.warning("Owner scan source %s failed: %s", source_name, msg)
                        await _log_source_error(source_name, exc, msg)
                        sr = SourceScanResult(
                            source=source_name,
                            status="failed",
                            failed_count=1,
                            error=msg,
                            attempts=attempts,
                            duration_seconds=dur,
                        )
                        async with progress_lock:
                            completed_progress.append(
                                {"source": source_name, "status": "failed", "found": 0, "error": msg}
                            )
                        await _emit_progress("spot_alpha_web3")
                        return source_name, [], sr, []

            # Stage 1: Sweep every discovery source independently with bounded concurrency & caps
            if self._is_cancelled():
                report.status = "cancelled"
                report.outcome = "cancelled"
                report.cancelled = True
                report.duration_seconds = time.monotonic() - started
                return report
            await _emit_progress("spot_alpha_web3")
            stage1_tasks = []
            for s_name, s_fn in source_specs:
                own_retry = (
                    s_name == "Binance Announcements (Spot / Alpha / Web3)"
                    and ann is not None
                    and isinstance(ann, AnnouncementChecker)
                    and type(ann).discover_candidates is AnnouncementChecker.discover_candidates
                    and getattr(ann, "http", None) is not None
                )
                stage1_tasks.append(_run_discovery_source(s_name, s_fn, handles_own_retry=own_retry))

            results = await asyncio.gather(*stage1_tasks) if stage1_tasks else []

            all_candidates: list[EventCandidate] = []
            cand_source_map: dict[tuple[str, str], str] = {}
            seen_keys: set[tuple[str, str]] = set()
            seen_urls: set[tuple[str, str]] = set()
            discovery_succeeded_count = 0
            discovery_failed_count = 0

            for s_name, batch, sr, p_errs in results:
                report.source_results.append(sr)
                source_result_map[s_name] = sr
                if sr.status == "unavailable":
                    report.total_sources_checked = max(0, report.total_sources_checked - 1)
                    continue
                if sr.status in ("ok", "partial"):
                    discovery_succeeded_count += 1
                else:
                    discovery_failed_count += 1
                    report.failed_sources.append({"source": s_name, "error": sr.error or "failed"})
                for pe in p_errs:
                    if not any(fs["source"] == pe["source"] for fs in report.failed_sources):
                        report.failed_sources.append(pe)

                kept_for_source = 0
                for cand in batch:
                    skey = (cand.source, cand.source_event_id)
                    ukey = (cand.official_url or "").strip().rstrip("/").lower()
                    url_typed_key = (str(cand.event_type or ""), ukey)
                    if skey in seen_keys or (ukey and url_typed_key in seen_urls):
                        continue
                    seen_keys.add(skey)
                    if ukey:
                        seen_urls.add(url_typed_key)
                    cand_source_map[skey] = s_name
                    all_candidates.append(cand)
                    kept_for_source += 1
                sr.found = kept_for_source

            # Always record retired dead Binance endpoints honestly as unavailable (never "ok", never "Found 0")
            if alpha is None:
                report.source_results.append(
                    SourceScanResult(
                        source="Binance Alpha Points (legacy endpoint)",
                        status="unavailable",
                        error=ALPHA_SOURCE_RETIRED_REASON,
                        attempts=0,
                        duration_seconds=0.0,
                    )
                )
            if web3 is None:
                report.source_results.append(
                    SourceScanResult(
                        source="Binance Web3 DeFi (legacy endpoint)",
                        status="unavailable",
                        error=WEB3_DEFI_RETIRED_REASON,
                        attempts=0,
                        duration_seconds=0.0,
                    )
                )

            report.found = len(all_candidates)

            # Collect honest non-fatal sub-source errors recorded by checkers (e.g. HTTP 202 WAF on linked page)
            already_reported = {fs["source"] for fs in report.failed_sources}
            for _chk_name, _chk in self.checkers.items():
                status_map = getattr(_chk, "last_source_status", None)
                if isinstance(status_map, dict):
                    for src_key, st_info in status_map.items():
                        if (
                            isinstance(st_info, dict)
                            and st_info.get("status") != "unavailable"
                            and (st_info.get("ok") is False or st_info.get("status") == "failed")
                            and src_key not in already_reported
                        ):
                            err_str = str(st_info.get("error") or "source failed")[:180]
                            report.failed_sources.append({"source": src_key, "error": err_str})
                            already_reported.add(src_key)

            # Priority ordering: Equal-share DeFi events (whole or per-session) processed & notified FIRST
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

            # Stage 2: Validate, deduplicate, skip existing/hidden/deleted/ended/tombstoned, add missing
            await _emit_progress("validating")
            inspected_count = 0
            for cand in all_candidates:
                if self._is_cancelled():
                    report.cancelled = True
                    report.status = "cancelled"
                    report.outcome = "cancelled"
                    break
                inspected_count += 1
                if cand.event_type not in EVENT_TYPE_TO_SUBCATEGORY_KEY:
                    report.skipped += 1
                    report.skipped_other_count += 1
                    src_name = cand_source_map.get((cand.source, cand.source_event_id))
                    sr_obj = source_result_map.get(src_name) if src_name else None
                    if sr_obj is not None:
                        sr_obj.skipped += 1
                    continue
                is_defi = cand.event_type == "defi"
                src_name = cand_source_map.get((cand.source, cand.source_event_id))
                sr_obj = source_result_map.get(src_name) if src_name else None
                bucket = report.per_type.setdefault(
                    cand.event_type, {"found": 0, "added": 0, "skipped": 0, "needs_review": 0}
                )
                bucket["found"] += 1
                if is_defi:
                    report.defi_found += 1
                title = (cand.detail_en.get("title") or cand.source_event_id).strip()

                existing = await self.db.get_event_by_source(
                    cand.source, cand.source_event_id
                )
                if existing is None and hasattr(self.db, "get_event_by_official_url"):
                    url_match = await self.db.get_event_by_official_url(cand.official_url)
                    if url_match is not None and not (
                        {str(url_match.get("event_type") or ""), str(cand.event_type or "")}
                        == {"booster", "pre_tge"}
                    ):
                        existing = url_match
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
                    report.skipped_other_count += 1
                    bucket["skipped"] += 1
                    if sr_obj is not None:
                        sr_obj.skipped += 1
                    if is_defi:
                        report.defi_skipped += 1
                    continue

                if existing is not None and not should_try_defi_enrich:
                    report.skipped += 1
                    if existing.get("is_hidden") or existing.get("status") in (
                        "hidden",
                        "deleted",
                    ):
                        report.skipped_hidden_or_deleted += 1
                        report.skipped_other_count += 1
                    else:
                        report.known_count += 1
                    bucket["skipped"] += 1
                    if sr_obj is not None:
                        sr_obj.skipped += 1
                    if is_defi:
                        report.defi_skipped += 1
                    continue

                should_notify = existing is None or was_needs_review
                try:
                    ev_row, action = await self.event_service.ingest_candidate(
                        cand, now_utc=now_utc, allow_ended=False, notify=should_notify
                    )
                except Exception as ing_exc:  # noqa: BLE001
                    logger.warning(
                        "Owner scan candidate ingest failed (src=%s id=%s): %s",
                        cand.source,
                        cand.source_event_id,
                        ing_exc,
                    )
                    report.failed_candidates_count += 1
                    report.failed_invalid.append(
                        {"title": title, "reason": f"Ingest error: {type(ing_exc).__name__}"}
                    )
                    bucket["needs_review"] += 1
                    if sr_obj is not None:
                        sr_obj.needs_review += 1
                    if is_defi:
                        report.defi_needs_review += 1
                    continue
                if (action == "created" or (action == "updated" and was_needs_review)) and ev_row is not None:
                    bucket["added"] += 1
                    if sr_obj is not None:
                        sr_obj.added += 1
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
                    if action in ("unchanged", "updated", "rejected_keep_old"):
                        report.known_count += 1
                    else:
                        report.skipped_other_count += 1
                    bucket["skipped"] += 1
                    if sr_obj is not None:
                        sr_obj.skipped += 1
                    if is_defi:
                        report.defi_skipped += 1
                    if action == "skipped_hidden_or_deleted":
                        report.skipped_hidden_or_deleted += 1
                else:
                    report.pending_review_count += 1
                    bucket["needs_review"] += 1
                    if sr_obj is not None:
                        sr_obj.needs_review += 1
                    if is_defi:
                        report.defi_needs_review += 1
                    reason = (
                        (ev_row or {}).get("review_reason")
                        or "Failed pre-publish accuracy validation"
                    )
                    report.failed_invalid.append({"title": title, "reason": str(reason)})

            # Reconcile found count cleanly (especially if cancelled mid-Stage 2)
            report.pending_review_count = len(report.failed_invalid) - report.failed_candidates_count
            report.found = (
                len(report.newly_added)
                + report.known_count
                + report.pending_review_count
                + report.skipped_other_count
                + report.failed_candidates_count
            )

            # Stage 3: Live on-chain counts + Spot leaderboards (bounded within remaining scan budget)
            if not self._is_cancelled():
                await _emit_progress("live_data")
                extra_tasks: list[Awaitable[Any]] = []
            else:
                extra_tasks = []

            async def _run_aux(name: str, op_factory: Callable[[], Awaitable[Any]]) -> None:
                async with sem:
                    s_start = time.monotonic()
                    rem = scan_deadline - s_start
                    if rem <= 0.1:
                        report.timed_out_total_cap = True
                        err_msg = "total scan time cap reached"
                        report.failed_sources.append({"source": name, "error": err_msg})
                        report.source_results.append(
                            SourceScanResult(
                                source=name,
                                status="skipped_budget",
                                failed_count=1,
                                error=err_msg,
                                attempts=0,
                                is_aux=True,
                            )
                        )
                        return
                    try:
                        _, attempts = await self._call_with_retry(
                            op_factory,
                            attempt_timeout=self.source_timeout,
                            scan_deadline=scan_deadline,
                            max_retries=1,
                        )
                        report.source_results.append(
                            SourceScanResult(
                                source=name,
                                status="ok",
                                attempts=attempts,
                                duration_seconds=time.monotonic() - s_start,
                                is_aux=True,
                            )
                        )
                    except Exception as exc:  # noqa: BLE001
                        attempts = int(getattr(exc, "_scan_attempts", 1))
                        msg = _short_error_reason(exc, self.source_timeout, attempts)
                        logger.warning("Owner scan aux %s failed: %s", name, msg)
                        report.failed_sources.append({"source": name, "error": msg})
                        report.source_results.append(
                            SourceScanResult(
                                source=name,
                                status="failed",
                                failed_count=1,
                                error=msg,
                                attempts=attempts,
                                duration_seconds=time.monotonic() - s_start,
                                is_aux=True,
                            )
                        )
                        await _log_source_error(name, exc, msg)

            lb = self.checkers.get("leaderboard")
            if not self._is_cancelled() and lb is not None:
                extra_tasks.append(_run_aux("Spot Leaderboards", lambda l=lb: l.run_once()))

            onchain = self.checkers.get("onchain")
            if not self._is_cancelled() and onchain is not None:
                extra_tasks.append(_run_aux("On-Chain DeFi Vaults", lambda o=onchain: o.run_once()))

            if extra_tasks:
                await asyncio.gather(*extra_tasks)

            # Backfill missing/stale BN translation (strictly bounded within remaining scan budget)
            rem_tr = scan_deadline - time.monotonic()
            if (
                not self._is_cancelled()
                and rem_tr > 1.0
                and self.translation_service is not None
                and hasattr(self.translation_service, "process_pending_and_backfill")
            ):
                try:
                    await asyncio.wait_for(
                        self.translation_service.process_pending_and_backfill(
                            limit=5, now_utc=now_utc
                        ),
                        timeout=min(self.source_timeout, rem_tr),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Owner scan BN translation backfill skipped: %s", exc)

            # Determine honest overall outcome
            report.total_sources_failed = len(report.failed_sources)
            if self._is_cancelled() or report.cancelled:
                report.cancelled = True
                report.status = "cancelled"
                report.outcome = "cancelled"
            elif total_discovery_sources > 0 and discovery_succeeded_count == 0 and discovery_failed_count > 0:
                report.outcome = "all_failed"
            elif report.failed_sources:
                report.outcome = "partial"
            else:
                report.outcome = "success"

            report.duration_seconds = time.monotonic() - started
            if not report.cancelled:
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
