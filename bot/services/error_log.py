"""Admin-only secret-redacted Error Log service, deduping, retention, and Copy-for-Muse formatters."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
import traceback
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any, Iterable

from telegram import Bot
from telegram.constants import ParseMode

from bot.config import BOT_VERSION, SecretRedactingFilter
from bot.formatting import DHAKA_TZ, ensure_utc, escape
from bot.ui import build_reply_keyboard, load_user_session

logger = logging.getLogger(__name__)

ERROR_LOGS_TXT_MAX_ENTRIES = 200
ERROR_LOGS_TXT_MAX_BYTES = 512 * 1024
RETIRED_CHECKER_NAMES = frozenset({"alpha", "web3"})
ACTIVE_CHECKER_NAMES = frozenset({"announcements", "booster", "leaderboard", "onchain"})

VALID_SEVERITIES = ("INFO", "WARNING", "ERROR", "CRITICAL")
VALID_COMPONENTS = (
    "announcements",
    "alpha",
    "web3",
    "booster",
    "leaderboard",
    "onchain",
    "notify",
    "telegram",
    "db",
    "admin",
    "wizard",
    "cache",
    "health",
    "gemini",
    "advisor",
    "main",
)

# Generic secret patterns redacted in addition to exact configured secrets
_EXTRA_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Postgres / URI credentials: postgres://user:pass@host -> postgres://user:[REDACTED]@host
    (
        re.compile(r"(postgres(?:ql)?://[^:\s/@]+:)([^@\s]+)(@)", re.IGNORECASE),
        r"\1[REDACTED]\3",
    ),
    # Alchemy/Infura RPC URL keys: /v2/<key> or /v3/<key>
    (
        re.compile(r"(/(?:v2|v3)/)([A-Za-z0-9_-]{12,})"),
        r"\1[REDACTED_RPC_KEY]",
    ),
    # Google / Gemini API keys (AIza...)
    (
        re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
        "[REDACTED_API_KEY]",
    ),
    # Bearer tokens
    (
        re.compile(r"(Bearer\s+)[A-Za-z0-9._-]{12,}", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
    # Key/value secret assignments including quoted & JSON forms:
    # password=..., password="...", {"api_key": "..."}, token='...'
    (
        re.compile(
            r"""(["']?\b(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|bot[_-]?token|gemini[_-]?api[_-]?key|private[_-]?key|seed[_-]?phrase|token)\b["']?\s*[=:]\s*["']?)([^\s,;\"'&}\]]+)""",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
)


class ErrorSecretRedactor:
    """Reuses SecretRedactingFilter + generic secret/password/RPC/Gemini/owner-ID regex patterns."""

    def __init__(
        self,
        secrets: Iterable[str] = (),
        *,
        owner_telegram_id: int | None = None,
    ) -> None:
        self._filter = SecretRedactingFilter(secrets)
        self._owner_re: re.Pattern[str] | None = None
        if owner_telegram_id is not None and int(owner_telegram_id) > 0:
            self._owner_re = re.compile(rf"\b{re.escape(str(int(owner_telegram_id)))}\b")

    def redact(self, text: str | None) -> str:
        if not text:
            return ""
        out = self._filter._redact(str(text))
        for pat, repl in _EXTRA_SECRET_PATTERNS:
            out = pat.sub(repl, out)
        if self._owner_re is not None:
            out = self._owner_re.sub("[REDACTED_OWNER_ID]", out)
        return out


def format_short_traceback(
    exc: BaseException | None,
    *,
    max_frames: int = 4,
    redactor: ErrorSecretRedactor | None = None,
) -> str:
    """Return last few traceback frames as 'file.py:line in func' (never full raw dump)."""
    if exc is None or exc.__traceback__ is None:
        return "-"
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return "-"
    tail = frames[-max_frames:]
    parts = [f"{os.path.basename(f.filename)}:{f.lineno} in {f.name}" for f in tail]
    joined = " -> ".join(parts)
    return redactor.redact(joined) if redactor else joined


def compute_error_dedupe_hash(
    component: str, error_type: str, redacted_message: str
) -> str:
    """Dedupe key for identical repeating errors: component + error_type + normalized message."""
    norm_msg = re.sub(r"\bduration=\d+ms\b", "duration=<ms>", redacted_message.strip())
    norm_msg = re.sub(r"\bafter \d+ms\b", "after <ms>", norm_msg)
    norm_msg = re.sub(r"\btimed out after \d+(?:\.\d+)?s\b", "timed out after <s>", norm_msg)
    norm_msg = re.sub(r"\battempt[s]?=\d+\b", "attempts=<n>", norm_msg)
    norm_msg = re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?", "<ts>", norm_msg)
    norm_msg = re.sub(r"\s+", " ", norm_msg)[:300]
    raw = f"{component}|{error_type.strip()}|{norm_msg}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def format_copy_for_muse(
    entry: dict[str, Any],
    redactor: ErrorSecretRedactor | None = None,
) -> str:
    """Exact plain-text Copy-for-Muse format (never leaks secrets)."""
    red = redactor or ErrorSecretRedactor()
    ts = entry.get("last_seen_at") or entry.get("first_seen_at") or datetime.now(timezone.utc)
    utc_dt = ensure_utc(ts)
    dhaka_dt = utc_dt.astimezone(DHAKA_TZ)

    log_id = red.redact(str(entry.get("log_id") or "-"))
    severity = str(entry.get("severity") or "ERROR")
    component = str(entry.get("component") or "main")

    ev_name = red.redact(str(entry.get("event_name") or "")).strip()
    ev_id = str(entry.get("event_id") or "").strip()
    if ev_name and ev_id:
        event_line = f"{ev_name} ({ev_id})"
    elif ev_name:
        event_line = ev_name
    elif ev_id:
        event_line = ev_id
    else:
        event_line = "-"

    err_type = red.redact(str(entry.get("error_type") or "Error"))
    err_msg = red.redact(str(entry.get("error_message") or "-"))
    tb = red.redact(str(entry.get("traceback_short") or "-")) or "-"
    action = red.redact(str(entry.get("bot_action") or "-")) or "-"
    occ = int(entry.get("occurrence_count") or 1)
    retries = int(entry.get("retry_count") or 0)
    if retries > 0 and f"retried {retries}" not in action.lower():
        action = f"{action} (retries: {retries})"
    if occ > 1:
        action = f"{action} (seen {occ} times)"

    return (
        "--- BOT ERROR REPORT ---\n"
        f"Log ID: {log_id}\n"
        f"Time (Dhaka): {dhaka_dt.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"Time (UTC): {utc_dt.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"Severity: {severity}\n"
        f"Component: {component}\n"
        f"Event: {event_line}\n"
        f"Error: {err_type}: {err_msg}\n"
        f"Traceback: {tb}\n"
        f"Bot action: {action}\n"
        "--- END ---"
    )


def format_copy_last_10(
    entries: list[dict[str, Any]],
    redactor: ErrorSecretRedactor | None = None,
    max_chunk_len: int = 3900,
) -> list[str]:
    """Pack formatted Copy-for-Muse entries into Telegram-safe messages without splitting an entry."""
    if not entries:
        return []
    blocks = [format_copy_for_muse(e, redactor=redactor) for e in entries[:10]]
    chunks: list[str] = []
    current = ""
    for block in blocks:
        if len(block) > max_chunk_len:
            # Trim only error_message/traceback tail if a single entry somehow exceeds Telegram max
            # while NEVER truncating Log ID / Severity / Component header lines
            lines = block.splitlines()
            trimmed: list[str] = []
            running = 0
            for ln in lines:
                if ln.startswith(("Error:", "Traceback:")) and len(ln) > 1200:
                    ln = ln[:1190] + "..."
                if running + len(ln) + 1 <= max_chunk_len - 20:
                    trimmed.append(ln)
                    running += len(ln) + 1
            if not trimmed or trimmed[-1] != "--- END ---":
                trimmed.append("--- END ---")
            block = "\n".join(trimmed)

        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= max_chunk_len:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = block
    if current:
        chunks.append(current)
    return chunks


def build_error_logs_filename(now_utc: datetime | None = None) -> str:
    """Build Dhaka-stamped filename: binance-bot-error-logs-YYYYMMDD-HHMM-Dhaka.txt."""
    dt_utc = ensure_utc(now_utc or datetime.now(timezone.utc))
    dt_dhaka = dt_utc.astimezone(DHAKA_TZ)
    return f"binance-bot-error-logs-{dt_dhaka.strftime('%Y%m%d-%H%M')}-Dhaka.txt"


def format_error_log_txt_block(
    entry: dict[str, Any],
    redactor: ErrorSecretRedactor | None = None,
) -> str:
    """Single human + Muse friendly error block for downloadable .txt export (redacted)."""
    red = redactor or ErrorSecretRedactor()
    ts = entry.get("last_seen_at") or entry.get("first_seen_at") or datetime.now(timezone.utc)
    utc_dt = ensure_utc(ts)
    dhaka_dt = utc_dt.astimezone(DHAKA_TZ)

    log_id = red.redact(str(entry.get("log_id") or "-"))
    severity = str(entry.get("severity") or "ERROR")
    component = str(entry.get("component") or "main")

    ev_name = red.redact(str(entry.get("event_name") or "")).strip()
    ev_id = str(entry.get("event_id") or "").strip()
    if ev_name and ev_id:
        event_line = f"{ev_name} ({ev_id})"
    elif ev_name:
        event_line = ev_name
    elif ev_id:
        event_line = ev_id
    else:
        event_line = "-"

    err_type = red.redact(str(entry.get("error_type") or "Error"))
    err_msg = red.redact(str(entry.get("error_message") or "-"))
    action = red.redact(str(entry.get("bot_action") or "-")) or "-"
    tb = red.redact(str(entry.get("traceback_short") or "-")) or "-"
    occ = int(entry.get("occurrence_count") or 1)
    retries = int(entry.get("retry_count") or 0)

    return (
        "--- BOT ERROR REPORT ---\n"
        f"Log ID: {log_id}\n"
        f"Time (Dhaka / UTC): {dhaka_dt.strftime('%Y-%m-%d %H:%M:%S')} Dhaka / {utc_dt.strftime('%Y-%m-%d %H:%M:%S')} UTC\n"
        f"Severity: {severity}\n"
        f"Component: {component}\n"
        f"Event: {event_line}\n"
        f"Error type: {err_type}\n"
        f"Message: {err_msg}\n"
        f"Bot action: {action}\n"
        f"Retry/occurrence count: seen {occ} time(s), retries {retries}\n"
        f"Short traceback: {tb}\n"
        "--- END ---"
    )


def format_error_logs_txt_report(
    entries: list[dict[str, Any]],
    *,
    summary: dict[str, Any] | None = None,
    total_in_db: int | None = None,
    max_entries: int = ERROR_LOGS_TXT_MAX_ENTRIES,
    max_bytes: int = ERROR_LOGS_TXT_MAX_BYTES,
    redactor: ErrorSecretRedactor | None = None,
    now_utc: datetime | None = None,
    bot_version: str = BOT_VERSION,
    gemini_status: dict[str, Any] | None = None,
) -> tuple[str, bytes, int, bool]:
    """Generate a secret-redacted downloadable .txt error report sorted newest first.

    Returns (filename, utf8_bytes, included_count, truncated).
    """
    red = redactor or ErrorSecretRedactor()
    ts_utc = ensure_utc(now_utc or datetime.now(timezone.utc))
    ts_dhaka = ts_utc.astimezone(DHAKA_TZ)
    filename = build_error_logs_filename(ts_utc)

    # Sort newest first deterministically
    def _sort_key(e: dict[str, Any]) -> datetime:
        raw_dt = e.get("last_seen_at") or e.get("first_seen_at")
        return ensure_utc(raw_dt) if isinstance(raw_dt, datetime) else datetime.min.replace(tzinfo=timezone.utc)

    ordered = sorted(entries, key=_sort_key, reverse=True)
    effective_cap = max(1, min(int(max_entries), ERROR_LOGS_TXT_MAX_ENTRIES))
    db_total = total_in_db if total_in_db is not None else len(ordered)
    truncated = len(ordered) > effective_cap or db_total > effective_cap
    capped_entries = ordered[:effective_cap]

    # Build checker status summary lines (exclude retired/dead legacy checkers alpha & web3)
    checker_lines: list[str] = []
    for st in (summary or {}).get("checkers") or []:
        cname = str(st.get("checker_name") or "unknown").strip()
        if cname in RETIRED_CHECKER_NAMES:
            continue
        ok_dt = st.get("last_success_at")
        ok_str = (
            f"{ensure_utc(ok_dt).astimezone(DHAKA_TZ).strftime('%Y-%m-%d %H:%M')} Dhaka"
            if isinstance(ok_dt, datetime)
            else "never"
        )
        err_txt = red.redact(str(st.get("last_error") or "")).strip()
        fails = int(st.get("consecutive_failures") or 0)
        status_str = f"FAIL(x{fails}): {err_txt[:120]}" if err_txt else "OK"
        checker_lines.append(f"  - {cname}: {status_str} (last ok: {ok_str})")

    blocks: list[str] = []
    running_bytes = 2048  # Reserve room for header
    for entry in capped_entries:
        block = format_error_log_txt_block(entry, redactor=red)
        block_bytes = len(block.encode("utf-8")) + 2
        if running_bytes + block_bytes > max_bytes:
            truncated = True
            break
        blocks.append(block)
        running_bytes += block_bytes

    header_lines = [
        "====================================================================",
        "BINANCE EVENTS BOT — ERROR LOGS REPORT",
        "====================================================================",
        f"Generated: {ts_dhaka.strftime('%Y-%m-%d %H:%M:%S')} Dhaka / {ts_utc.strftime('%Y-%m-%d %H:%M:%S')} UTC",
        f"Bot version: {bot_version}",
        f"Total errors in file: {len(blocks)} (Total in DB: {db_total})",
        f"Order: Newest first | Max entries cap: {effective_cap}",
    ]
    if truncated:
        header_lines.append(
            f"NOTE: Truncated to the newest {len(blocks)} error(s) (cap: {effective_cap} entries / {max_bytes // 1024} KB)."
        )
    if summary:
        header_lines.append(
            f"Last 24h counts: CRITICAL={summary.get('critical_24h', 0)} | "
            f"ERROR={summary.get('error_24h', 0)} | WARNING={summary.get('warning_24h', 0)} | "
            f"INFO={summary.get('info_24h', 0)}"
        )
    if gemini_status is not None:
        g_cfg = "yes" if gemini_status.get("configured") else "no"
        g_model = str(gemini_status.get("model") or "-")
        g_ok_dt = gemini_status.get("last_success_at")
        g_err_dt = gemini_status.get("last_error_at")
        g_ok = (
            f"{ensure_utc(g_ok_dt).astimezone(DHAKA_TZ).strftime('%Y-%m-%d %H:%M')} Dhaka"
            if isinstance(g_ok_dt, datetime)
            else "-"
        )
        g_err = (
            f"{ensure_utc(g_err_dt).astimezone(DHAKA_TZ).strftime('%Y-%m-%d %H:%M')} Dhaka"
            if isinstance(g_err_dt, datetime)
            else "-"
        )
        g_cat = str(gemini_status.get("last_error_category") or "")
        err_part = f"{g_err} ({g_cat})" if (g_err != "-" and g_cat) else g_err
        header_lines.append(
            f"Gemini: configured={g_cfg} (model={g_model}) | last ok: {g_ok} | last error: {err_part}"
        )
    if checker_lines:
        header_lines.append("Checker status summary:")
        header_lines.extend(checker_lines)
    header_lines.append("====================================================================")

    body = "\n\n".join(blocks) if blocks else "(No error logs recorded.)"
    full_text = "\n".join(header_lines) + "\n\n" + body + "\n"
    # Final whole-document secret redaction pass before encoding bytes
    redacted_text = red.redact(full_text)
    return filename, redacted_text.encode("utf-8"), len(blocks), truncated


class ErrorLogService:
    """Central admin-only error logger: secret redaction, DB dedup, stdout fallback, owner CRITICAL alert."""

    def __init__(
        self,
        db: Any,
        *,
        bot: Bot | None = None,
        owner_telegram_id: int | None = None,
        secrets: Iterable[str] = (),
        info_warn_retention_days: int = 14,
        err_crit_retention_days: int = 60,
        max_rows: int = 10_000,
    ) -> None:
        self.db = db
        self.bot = bot
        self.owner_telegram_id = owner_telegram_id
        self.redactor = ErrorSecretRedactor(secrets, owner_telegram_id=owner_telegram_id)
        self.info_warn_retention_days = info_warn_retention_days
        self.err_crit_retention_days = err_crit_retention_days
        self.max_rows = max_rows
        self._daily_seq: dict[str, int] = {}
        self._db_unsupported_components: set[str] = set()
        self._bg_queue: deque[dict[str, Any]] = deque(maxlen=256)
        self._flush_task: asyncio.Task[None] | None = None

    def enqueue_background(
        self,
        *,
        severity: str = "WARNING",
        component: str = "main",
        error_type: str = "Error",
        message: str = "",
        event_id: str | None = None,
        event_name: str | None = None,
        exc: BaseException | None = None,
        bot_action: str = "logged asynchronously",
        retry_count: int = 0,
    ) -> None:
        """Queue non-CRITICAL error log asynchronously without blocking hot tap/job paths."""
        sev = str(severity or "WARNING").upper()
        if sev not in VALID_SEVERITIES:
            sev = "WARNING"
        self._bg_queue.append(
            {
                "severity": sev,
                "component": component,
                "error_type": error_type,
                "message": message,
                "event_id": event_id,
                "event_name": event_name,
                "exc": exc,
                "bot_action": bot_action,
                "retry_count": retry_count,
                "now_utc": datetime.now(timezone.utc),
            }
        )
        try:
            from bot.perf import GLOBAL_PERF

            GLOBAL_PERF.error_log_queue_depth = len(self._bg_queue)
            loop = asyncio.get_running_loop()
            if self._flush_task is None or self._flush_task.done():
                self._flush_task = loop.create_task(self.flush_background_queue(), name="bme-errlog-flush")
        except RuntimeError:
            pass

    async def flush_background_queue(self, *, max_items: int = 32) -> int:
        """Drain bounded background error-log queue cleanly on P4 backfill lane."""
        from bot.db import use_db_lane
        from bot.perf import GLOBAL_BG_GATE, GLOBAL_PERF

        flushed = 0
        async with use_db_lane("backfills", owner="error_log_flush"):
            while self._bg_queue and flushed < max_items:
                pressed, _ = GLOBAL_BG_GATE.is_under_pressure()
                if pressed and len(self._bg_queue) < 128:
                    break
                item = self._bg_queue.popleft()
                GLOBAL_PERF.error_log_queue_depth = len(self._bg_queue)
                try:
                    await self.log(**item)
                except Exception:  # noqa: BLE001
                    pass
                flushed += 1
        GLOBAL_PERF.error_log_queue_depth = len(self._bg_queue)
        return flushed

    def mark_db_unsupported_components(self, components: Iterable[str]) -> None:
        """Record components rejected by an older DB CHECK constraint so logs map safely to 'main'."""
        for c in components:
            norm = str(c or "").strip().lower()
            if norm and norm != "main":
                self._db_unsupported_components.add(norm)

    @staticmethod
    def _is_component_check_violation(exc: BaseException) -> bool:
        low = str(exc).lower()
        return (
            "error_logs_component_check" in low
            or ("check constraint" in low and "component" in low)
            or ("checkviolation" in type(exc).__name__.lower() and "component" in low)
        )

    @staticmethod
    def _is_log_id_unique_violation(exc: BaseException) -> bool:
        low = str(exc).lower()
        return (
            "error_logs_log_id_key" in low
            or ("duplicate key" in low and "log_id" in low)
            or ("uniqueviolation" in type(exc).__name__.lower() and "log_id" in low)
        )

    def _next_log_id(self, now_utc: datetime, *, suffix_len: int = 4) -> str:
        """Generate collision-free readable log_id (ERR-YYYYMMDD-NNNN-XXXX) safe across restarts."""
        day = now_utc.strftime("%Y%m%d")
        seq = self._daily_seq.get(day, 0) + 1
        self._daily_seq[day] = seq
        # Keep only recent days in memory
        if len(self._daily_seq) > 7:
            oldest = min(self._daily_seq.keys())
            del self._daily_seq[oldest]
        suffix = uuid.uuid4().hex[: max(4, int(suffix_len))].upper()
        return f"ERR-{day}-{seq:04d}-{suffix}"

    async def log(
        self,
        *,
        severity: str,
        component: str,
        error_type: str,
        message: str,
        exc: BaseException | None = None,
        event_id: str | None = None,
        event_name: str | None = None,
        bot_action: str = "logged",
        retry_count: int = 0,
        now_utc: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Persist a redacted, deduplicated error entry and alert owner on CRITICAL."""
        sev = severity.upper().strip()
        if sev not in VALID_SEVERITIES:
            sev = "ERROR"
        orig_comp = (component or "").lower().strip() or "main"
        comp = orig_comp
        mapped_prefix = ""
        if comp not in VALID_COMPONENTS:
            mapped_prefix = f"[component={orig_comp}] "
            comp = "main"
        elif comp in self._db_unsupported_components:
            mapped_prefix = f"[component={orig_comp}] "
            comp = "main"

        ts = now_utc or datetime.now(timezone.utc)
        red_type = self.redactor.redact(error_type)[:120] or "Error"
        raw_red_msg = self.redactor.redact(message) or "-"
        red_msg = (f"{mapped_prefix}{raw_red_msg}")[:1500]
        red_tb = format_short_traceback(exc, redactor=self.redactor)[:1200]
        red_action = self.redactor.redact(bot_action)[:300] or "logged"
        red_event_name = self.redactor.redact(event_name)[:200] if event_name else None

        # Always emit redacted line to stdout for Render/Railway logs
        py_lvl = getattr(logging, sev, logging.ERROR)
        logger.log(
            py_lvl,
            "[%s] %s: %s | event=%s | action=%s | tb=%s",
            orig_comp,
            red_type,
            raw_red_msg[:1500],
            event_id or "-",
            red_action,
            red_tb,
        )

        dedupe_hash = compute_error_dedupe_hash(comp, red_type, red_msg)
        log_id = self._next_log_id(ts)

        # Write to DB with atomic retry on:
        # 1) log_id unique collision (regenerates a fresh UUID-suffixed log_id), and
        # 2) older DB error_logs_component_check rejection (maps to 'main' with [component=<orig>] prefix).
        row: dict[str, Any] | None = None
        is_new = True
        db_write_failed = False
        max_attempts = 4
        for attempt in range(max_attempts):
            try:
                row, is_new = await self.db.upsert_error_log(
                    log_id=log_id,
                    dedupe_hash=dedupe_hash,
                    severity=sev,
                    component=comp,
                    event_id=event_id,
                    event_name=red_event_name,
                    error_type=red_type,
                    error_message=red_msg,
                    traceback_short=red_tb,
                    bot_action=red_action,
                    retry_count=retry_count,
                    now_utc=ts,
                )
                break
            except Exception as db_exc:  # noqa: BLE001
                if self._is_log_id_unique_violation(db_exc) and attempt + 1 < max_attempts:
                    log_id = self._next_log_id(ts, suffix_len=6)
                    continue
                if comp != "main" and self._is_component_check_violation(db_exc) and attempt + 1 < max_attempts:
                    self._db_unsupported_components.add(orig_comp)
                    logger.warning(
                        "DB error_logs_component_check rejected component=%r; mapping to 'main' "
                        "(preserving [component=%s] in message). Re-run db/schema.sql "
                        "in Supabase SQL Editor (safe, no data loss).",
                        orig_comp,
                        orig_comp,
                    )
                    comp = "main"
                    red_msg = f"[component={orig_comp}] {raw_red_msg}"[:1500]
                    dedupe_hash = compute_error_dedupe_hash("main", red_type, red_msg)
                    continue
                db_write_failed = True
                safe_db_err = self.redactor.redact(str(db_exc))
                logger.error(
                    "ErrorLogService DB write failed (falling back to stdout): %s",
                    safe_db_err,
                )
                row = {
                    "log_id": log_id,
                    "severity": sev,
                    "component": comp,
                    "event_id": event_id,
                    "event_name": red_event_name,
                    "error_type": red_type,
                    "error_message": red_msg,
                    "traceback_short": red_tb,
                    "bot_action": red_action,
                    "retry_count": retry_count,
                    "occurrence_count": 1,
                    "first_seen_at": ts,
                    "last_seen_at": ts,
                }
                break

        # CRITICAL errors notify ONLY the owner immediately (bounded in-memory cooldown when DB is down!)
        if sev == "CRITICAL" and is_new and self.bot is not None and self.owner_telegram_id:
            if not hasattr(self, "_critical_alert_cooldown"):
                self._critical_alert_cooldown: dict[str, float] = {}
            now_m = time.monotonic()
            last_sent_m = self._critical_alert_cooldown.get(dedupe_hash, 0.0)
            if not db_write_failed or (now_m - last_sent_m) >= 300.0:
                if len(self._critical_alert_cooldown) >= 128:
                    self._critical_alert_cooldown.clear()
                self._critical_alert_cooldown[dedupe_hash] = now_m
                await self._notify_owner_critical(row, skip_db_session=db_write_failed)

        return row

    async def _notify_owner_critical(
        self, entry: dict[str, Any], *, skip_db_session: bool = False
    ) -> None:
        try:
            msg_lines = (entry.get("error_message") or "-").splitlines()
            one_line = (msg_lines[0] if msg_lines else "-")[:180]
            text = (
                "🚨 <b>CRITICAL BOT ERROR</b>\n\n"
                f"<b>Log ID:</b> <code>{escape(str(entry['log_id']))}</code>\n"
                f"<b>Component:</b> <code>{escape(str(entry['component']))}</code>\n"
                f"<b>Error:</b> {escape(str(entry['error_type']))}: {escape(one_line)}\n\n"
                "Open /admin → 🧾 Error Logs to inspect or copy for Muse."
            )
            # Preserve owner's current reply keyboard if active (ZERO inline buttons!)
            kb = None
            if not skip_db_session:
                try:
                    session = await load_user_session(self.db, int(self.owner_telegram_id))
                    if session and session.get("keyboard_rows"):
                        kb = build_reply_keyboard(session["keyboard_rows"])
                except Exception:  # noqa: BLE001
                    kb = None
            sent_alert = await self.bot.send_message(
                chat_id=self.owner_telegram_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
            from bot.ui import mark_protected_notification_message

            mark_protected_notification_message(self.owner_telegram_id, sent_alert)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Failed sending CRITICAL alert to owner: %s",
                self.redactor.redact(str(exc)),
            )

    async def prune_old_logs(self, now_utc: datetime | None = None) -> int:
        try:
            deleted = await self.db.prune_error_logs(
                now_utc=now_utc,
                info_warn_days=self.info_warn_retention_days,
                err_crit_days=self.err_crit_retention_days,
                max_rows=self.max_rows,
            )
            if deleted:
                logger.info("Pruned %d expired/overflow error_logs rows", deleted)
            return deleted
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Error log retention prune failed: %s",
                self.redactor.redact(str(exc)),
            )
            return 0
