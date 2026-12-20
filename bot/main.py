"""Worker entrypoint: Telegram long polling, TTL cache, rate limiter, scanner, error logs, scheduler (§9, §10)."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import signal
import time
from datetime import datetime, timedelta, timezone
from html import escape as _html_escape
from typing import Any, Callable, Iterable

import httpx
from apscheduler.events import EVENT_JOB_MAX_INSTANCES, EVENT_JOB_MISSED
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram import Update
from telegram.constants import ParseMode
from telegram.error import Conflict, InvalidToken, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import Application, ApplicationBuilder
from telegram.request import HTTPXRequest

from bot.cache import BotCache
from bot.checkers.announcements import AnnouncementChecker
from bot.checkers.booster import BoosterChecker, DEFAULT_BOOSTER_POLL_SECONDS
from bot.checkers.http_client import OfficialBinanceClient
from bot.checkers.leaderboard import LeaderboardChecker
from bot.checkers.onchain import OnChainChecker, RpcPool
from bot.config import (
    BOT_VERSION,
    CONCURRENT_UPDATES_WORKER_LIMIT,
    Settings,
    TELEGRAM_BOOTSTRAP_BACKOFF_CAP_SECONDS,
    TELEGRAM_BOOTSTRAP_BACKOFF_JITTER_RATIO,
    TELEGRAM_BOOTSTRAP_BACKOFF_STEPS,
    TELEGRAM_BOOTSTRAP_PROLONGED_FAILURE_SECONDS,
    TELEGRAM_CONNECTION_POOL_SIZE,
    TELEGRAM_CONNECT_TIMEOUT,
    TELEGRAM_GET_UPDATES_POOL_SIZE,
    TELEGRAM_GET_UPDATES_READ_TIMEOUT,
    TELEGRAM_POOL_TIMEOUT,
    TELEGRAM_READ_TIMEOUT,
    TELEGRAM_WRITE_TIMEOUT,
    configure_logging,
    load_settings,
)
from bot.db import Database
from bot.formatting import format_utc_dhaka
from bot.handlers.admin import register_admin_handlers
from bot.handlers.advisor import register_advisor_handlers
from bot.handlers.browse import register_browse_handlers
from bot.handlers.settings import register_settings_handlers
from bot.handlers.start import register_fallback_handler, register_start_handlers
from bot.health import HealthServer, HealthState, get_health_port
from bot.i18n import normalize_lang, t
from bot.perf import (
    GLOBAL_BG_GATE,
    GLOBAL_LAG_WATCHDOG,
    GLOBAL_PERF,
    PRIORITY_P2,
    PRIORITY_P3,
    PRIORITY_P4,
    bind_job_counters,
    reset_job_counters,
)
from bot.security import RateLimiter
from bot.services.advisor_engine import AdvisorEngine
from bot.services.error_log import ErrorLogService
from bot.services.events import EventService
from bot.services.explanation import EventExplanationService
from bot.services.gemini import GeminiAdvisor
from bot.services.notify import NotificationService
from bot.services.prices import TokenPriceService
from bot.services.scanner import FullScanService
from bot.services.subscription import PaymentVerifyService, SubscriptionService
from bot.services.translation import EventTranslationService
from bot.webapp import WebAppRouter

logger = logging.getLogger(__name__)

_BOT_TOKEN_IN_TEXT_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b")
_TRANSIENT_TELEGRAM_ERRORS: tuple[type[BaseException], ...] = (
    Conflict,
    TimedOut,
    NetworkError,
    RetryAfter,
    httpx.TimeoutException,
    httpx.NetworkError,
    OSError,
)


_HTTP_STATUS_CODE_RE = re.compile(r"\b([45]\d{2})\b")
_HTTP_REASON_TO_STATUS: tuple[tuple[str, int], ...] = (
    ("bad gateway", 502),
    ("service unavailable", 503),
    ("gateway timeout", 504),
    ("internal server error", 500),
    ("too many requests", 429),
    ("bad request", 400),
    ("unauthorized", 401),
    ("forbidden", 403),
    ("not found", 404),
)


def _extract_http_status(exc: BaseException) -> int | None:
    """Best-effort extraction of HTTP status code from httpx/Telegram exceptions (no secrets)."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, httpx.HTTPStatusError) and cur.response is not None:
            return int(cur.response.status_code)
        sc = getattr(cur, "status_code", None)
        if isinstance(sc, int) and 100 <= sc <= 599:
            return sc
        msg = str(cur) or ""
        m = _HTTP_STATUS_CODE_RE.search(msg)
        if m:
            return int(m.group(1))
        low = msg.lower()
        for phrase, code in _HTTP_REASON_TO_STATUS:
            if phrase in low:
                return code
        cur = cur.__cause__ or cur.__context__
    return None


def compute_bootstrap_backoff(
    attempt: int,
    *,
    rng: Callable[[float, float], float] | None = None,
) -> float:
    """Compute exponential backoff + jitter (5s, 15s, 30s, 60s, cap 120s) for Telegram bootstrap retries."""
    idx = min(max(0, int(attempt) - 1), len(TELEGRAM_BOOTSTRAP_BACKOFF_STEPS) - 1)
    base = TELEGRAM_BOOTSTRAP_BACKOFF_STEPS[idx]
    uniform_fn = rng or random.uniform
    jitter_factor = float(
        uniform_fn(
            1.0 - TELEGRAM_BOOTSTRAP_BACKOFF_JITTER_RATIO,
            1.0 + TELEGRAM_BOOTSTRAP_BACKOFF_JITTER_RATIO,
        )
    )
    delay = base * jitter_factor
    return max(1.0, min(TELEGRAM_BOOTSTRAP_BACKOFF_CAP_SECONDS, delay))


def _safe_bootstrap_error_summary(
    exc: BaseException,
    *,
    secrets: Iterable[str] = (),
) -> str:
    """Format a secret-free summary of a Telegram bootstrap error (never leaks bot token or secrets)."""
    err_type = type(exc).__name__
    msg = str(exc) or ""
    msg = _BOT_TOKEN_IN_TEXT_RE.sub("[REDACTED_TOKEN]", msg)
    for sec in secrets:
        if sec and len(sec) >= 4:
            msg = msg.replace(sec, "[REDACTED]")
    msg = re.sub(r"https?://[^\s'\"]+", "[REDACTED_URL]", msg)
    msg = msg.strip()
    if len(msg) > 180:
        msg = msg[:177] + "..."
    return f"{err_type}: {msg}" if msg else err_type


async def handle_global_error(update: object, context: Any) -> None:
    """Global Telegram exception handler: log secret-redacted error and show user a generic message."""
    err = getattr(context, "error", None)
    error_log: ErrorLogService | None = (
        context.bot_data.get("error_log") if hasattr(context, "bot_data") else None
    )

    err_type = type(err).__name__ if err is not None else "UnhandledError"
    err_msg = str(err) if err is not None else "Unknown error"
    comp = "db" if "psycopg" in type(err).__module__.lower() else "telegram"
    sev = "CRITICAL" if comp == "db" else "ERROR"

    log_entry: dict[str, Any] | None = None
    if error_log is not None:
        log_entry = await error_log.log(
            severity=sev,
            component=comp,
            error_type=err_type,
            message=err_msg,
            exc=err if isinstance(err, BaseException) else None,
            bot_action="caught globally, sent generic user message, kept worker running",
        )
    else:
        logger.exception("Unhandled Telegram update error: %s", err)

    log_id = (log_entry or {}).get("log_id") if isinstance(log_entry, dict) else None

    # Show the affected user ONLY a generic friendly message in their language (no stack trace!)
    if (isinstance(update, Update) or (hasattr(update, "effective_user") and hasattr(update, "effective_message"))) and update.effective_user is not None:
        lang = "en"
        try:
            bot_data = context.bot_data if hasattr(context, "bot_data") and isinstance(context.bot_data, dict) else {}
            cache = bot_data.get("cache")
            uid = update.effective_user.id
            user = None
            if cache is not None:
                hit, cached_u = cache.get_user(uid)
                if hit:
                    user = cached_u
            if user is None and comp != "db":
                db = bot_data.get("db")
                if db is not None:
                    user = await db.get_user(uid)
            if user and user.get("language"):
                lang = normalize_lang(user["language"])
        except Exception as lang_exc:  # noqa: BLE001
            logger.debug("Global error handler could not load user language: %s", type(lang_exc).__name__)
        try:
            friendly = t(lang, "generic_user_error")
            if update.effective_message is not None:
                if log_id:
                    safe_lid = _html_escape(str(log_id))
                    lid_line = (
                        f"\n🆔 লগ আইডি: <code>{safe_lid}</code>"
                        if lang == "bn"
                        else f"\n🆔 Log ID: <code>{safe_lid}</code>"
                    )
                    await update.effective_message.reply_text(
                        f"{_html_escape(friendly)}{lid_line}",
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await update.effective_message.reply_text(friendly)
        except Exception as send_exc:  # noqa: BLE001
            logger.debug("Global error handler failed sending friendly reply: %s", type(send_exc).__name__)


def build_application(
    settings: Settings,
    *,
    health_state: HealthState | None = None,
    health_server: HealthServer | None = None,
) -> Application:
    """Wire Telegram Application (pure PTB default HTTPXRequest), DB pool, cache, checkers, scheduler."""
    db = Database(
        database_url=settings.database_url,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        statement_timeout_ms=settings.db_statement_timeout_ms,
    )
    cache = BotCache()
    rate_limiter = RateLimiter(max_actions=20, window_seconds=60.0)
    http_client = OfficialBinanceClient()
    lb_http_client = OfficialBinanceClient()
    price_http_client = OfficialBinanceClient()
    rpc_pool = RpcPool(
        eth_rpc_url=settings.eth_rpc_url,
        bsc_rpc_url=settings.bsc_rpc_url,
    )
    health_state = health_state or HealthState(active_checkers={"announcements", "leaderboard", "onchain"})
    health_server = health_server or HealthServer(health_state, host="0.0.0.0", port=get_health_port())
    scheduler = AsyncIOScheduler(
        timezone=timezone.utc,
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 60},
    )
    # Dedicated, completely isolated scheduler for 5-min leaderboard light probes:
    # never shares checker_sem, executors, or coalesce queues with Gemini/price/announcements/onchain.
    leaderboard_scheduler = AsyncIOScheduler(
        timezone=timezone.utc,
        job_defaults={"coalesce": False, "misfire_grace_time": 30},
    )
    # Bounded semaphore for fast non-leaderboard checkers (announcements/onchain/lifecycle)
    checker_sem = asyncio.Semaphore(3)
    # Separate semaphore for slow Gemini backfill jobs so announcements are never starved
    gemini_sem = asyncio.Semaphore(1)

    def _extract_job_telemetry(res: Any, job_counters: dict[str, Any]) -> tuple[int, int, int, int, str]:
        items = int(job_counters.get("items", 0) or 0)
        db_q = int(job_counters.get("db_queries", 0) or 0)
        up_c = int(job_counters.get("upstream_calls", 0) or 0)
        deliv = int(job_counters.get("deliveries", 0) or 0)
        outcome = "ok"
        if isinstance(res, int):
            items = max(items, res)
        elif isinstance(res, list):
            items = max(items, len(res))
        elif isinstance(res, dict):
            for k in ("items", "probed", "checked", "tokens_polled", "translated", "generated"):
                if isinstance(res.get(k), int):
                    items = max(items, int(res[k]))
            if isinstance(res.get("fired"), int):
                deliv = max(deliv, int(res["fired"]))
            if isinstance(res.get("outcome"), str) and res["outcome"]:
                outcome = str(res["outcome"])
            elif res.get("yielded_budget"):
                outcome = "yielded_budget"
        elif res is not None and hasattr(res, "data") and isinstance(getattr(res, "data"), list):
            items = max(items, len(res.data))
        return items, db_q, up_c, deliv, outcome

    async def _bounded(
        coro_fn: Any,
        *,
        job_id: str = "checker",
        job_name: str = "Background Checker",
        priority: int = PRIORITY_P2,
        lane: str = "checkers",
        budget_seconds: float = 25.0,
    ) -> Any:
        from bot.db import use_db_lane

        GLOBAL_BG_GATE.set_db_pressure_fn(getattr(db, "has_interactive_pressure", None))
        t_sem0 = time.monotonic()
        token_jc, jc = bind_job_counters()
        outcome = "ok"
        gate_wait_ms = 0.0
        res: Any = None
        t0: float | None = None
        wait_reason: str | None = None
        stage_timings: dict[str, float] = {}
        try:
            defer, p_reason = GLOBAL_BG_GATE.should_defer(job_id, priority)
            if defer and priority >= PRIORITY_P3:
                t0 = GLOBAL_PERF.start_job(job_id, job_name, stage="deferred")
                wait_reason = p_reason
                res = {"outcome": "yielded_pressure", "items": 0}
                return res
            async with GLOBAL_BG_GATE.acquire(job_id, priority=priority) as g_wait_ms:
                gate_wait_ms = g_wait_ms
                if gate_wait_ms > 50.0:
                    wait_reason = "bg_gate"
                    stage_timings["gate_wait"] = round(gate_wait_ms, 1)
                t0 = GLOBAL_PERF.start_job(job_id, job_name)
                async with use_db_lane(lane, owner=job_id):
                    if budget_seconds > 0:
                        try:
                            res = await asyncio.wait_for(coro_fn(), timeout=float(budget_seconds))
                        except asyncio.TimeoutError:
                            outcome = "yielded_budget"
                            wait_reason = wait_reason or "wall_budget"
                            logger.warning(
                                "Background job %s stopped cleanly at %.1fs wall budget",
                                job_id,
                                float(budget_seconds),
                            )
                            res = {"outcome": "yielded_budget"}
                    else:
                        res = await coro_fn()
                return res
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            outcome = f"err:{type(exc).__name__}"
            logger.exception("Background job %s failed (%s): %s", job_id, type(exc).__name__, exc)
            raise
        finally:
            if t0 is None:
                t0 = t_sem0
            coro_bound = getattr(coro_fn, "__self__", None)
            summary = getattr(coro_bound, "last_run_summary", None) if coro_bound is not None else None
            items, db_q, up_c, deliv, res_out = _extract_job_telemetry(res, jc)
            if isinstance(summary, dict) and summary.get("scanned") is not None:
                items = max(items, int(summary.get("scanned") or 0))
                if outcome == "ok" and isinstance(summary.get("outcome"), str) and summary["outcome"]:
                    res_out = str(summary["outcome"])
                if isinstance(summary.get("work_ms"), (int, float)):
                    stage_timings["work_ms"] = float(summary["work_ms"])
            if isinstance(res, dict) and isinstance(res.get("stage_timings"), dict):
                stage_timings.update(res["stage_timings"])
            final_outcome = res_out if outcome == "ok" else outcome
            GLOBAL_PERF.finish_job(
                job_id,
                job_name,
                t0,
                outcome=final_outcome,
                items=items,
                db_queries=db_q,
                upstream_calls=up_c,
                deliveries=deliv,
                wait_reason=wait_reason or ("zero_work" if items == 0 and (time.monotonic() - t0) > 2.0 else None),
                gate_wait_ms=gate_wait_ms,
                stage_timings=stage_timings or None,
            )
            reset_job_counters(token_jc)

    async def _bounded_gemini(coro_fn: Any, *, job_id: str = "gemini", job_name: str = "Gemini Backfill") -> Any:
        from bot.db import use_db_lane

        GLOBAL_BG_GATE.set_db_pressure_fn(getattr(db, "has_interactive_pressure", None))
        t_sem0 = time.monotonic()
        token_jc, jc = bind_job_counters()
        outcome = "ok"
        gate_wait_ms = 0.0
        res: Any = None
        t0: float | None = None
        wait_reason: str | None = None
        stage_timings: dict[str, float] = {}
        try:
            defer, p_reason = GLOBAL_BG_GATE.should_defer(job_id, PRIORITY_P4)
            if defer or (hasattr(db, "has_interactive_pressure") and db.has_interactive_pressure()):
                t0 = GLOBAL_PERF.start_job(job_id, job_name, stage="deferred")
                wait_reason = p_reason or "interactive_pressure"
                res = {"outcome": "yielded_pressure", "items": 0}
                return res
            async with GLOBAL_BG_GATE.acquire(job_id, priority=PRIORITY_P4) as g_wait_ms:
                gate_wait_ms = g_wait_ms
                if gate_wait_ms > 50.0:
                    wait_reason = "bg_gate"
                    stage_timings["gate_wait"] = round(gate_wait_ms, 1)
                async with gemini_sem:
                    t0 = GLOBAL_PERF.start_job(job_id, job_name)
                    async with use_db_lane("backfills", owner=job_id):
                        res = await asyncio.wait_for(coro_fn(), timeout=20.0)
                return res
        except asyncio.TimeoutError:
            outcome = "yielded_budget"
            return {"outcome": "yielded_budget"}
        except Exception as exc:
            outcome = f"err:{type(exc).__name__}"
            logger.exception("Gemini job %s failed (%s): %s", job_id, type(exc).__name__, exc)
            raise
        finally:
            if t0 is None:
                t0 = t_sem0
            coro_bound = getattr(coro_fn, "__self__", None)
            summary = getattr(coro_bound, "last_run_summary", None) if coro_bound is not None else None
            items, db_q, up_c, deliv, res_out = _extract_job_telemetry(res, jc)
            if isinstance(summary, dict) and summary.get("scanned") is not None:
                items = max(items, int(summary.get("scanned") or 0))
                if outcome == "ok" and isinstance(summary.get("outcome"), str) and summary["outcome"]:
                    res_out = str(summary["outcome"])
                if isinstance(summary.get("work_ms"), (int, float)):
                    stage_timings["work_ms"] = float(summary["work_ms"])
            final_outcome = res_out if outcome == "ok" else outcome
            GLOBAL_PERF.finish_job(
                job_id,
                job_name,
                t0,
                outcome=final_outcome,
                items=items,
                db_queries=db_q,
                upstream_calls=up_c,
                deliveries=deliv,
                wait_reason=wait_reason,
                gate_wait_ms=gate_wait_ms,
                stage_timings=stage_timings or None,
            )
            reset_job_counters(token_jc)

    def _run_perf_job(
        job_id: str,
        job_name: str,
        coro_fn: Any,
        *,
        priority: int = PRIORITY_P3,
        lane: str = "checkers",
        budget_seconds: float = 20.0,
        gated: bool = True,
    ) -> Any:
        async def _runner() -> Any:
            if gated:
                return await _bounded(
                    coro_fn,
                    job_id=job_id,
                    job_name=job_name,
                    priority=priority,
                    lane=lane,
                    budget_seconds=budget_seconds,
                )
            t0 = GLOBAL_PERF.start_job(job_id, job_name)
            token_jc, jc = bind_job_counters()
            outcome = "ok"
            res: Any = None
            stage_timings: dict[str, float] = {}
            try:
                res = await coro_fn()
                return res
            except Exception as exc:
                outcome = f"err:{type(exc).__name__}"
                logger.exception("Scheduled job %s failed (%s): %s", job_id, type(exc).__name__, exc)
                raise
            finally:
                coro_bound = getattr(coro_fn, "__self__", None)
                summary = getattr(coro_bound, "last_run_summary", None) if coro_bound is not None else None
                items, db_q, up_c, deliv, res_out = _extract_job_telemetry(res, jc)
                if isinstance(summary, dict) and summary.get("scanned") is not None:
                    items = max(items, int(summary.get("scanned") or 0))
                    if outcome == "ok" and isinstance(summary.get("outcome"), str) and summary["outcome"]:
                        res_out = str(summary["outcome"])
                    if isinstance(summary.get("work_ms"), (int, float)):
                        stage_timings["work_ms"] = float(summary["work_ms"])
                final_outcome = res_out if outcome == "ok" else outcome
                GLOBAL_PERF.finish_job(
                    job_id,
                    job_name,
                    t0,
                    outcome=final_outcome,
                    items=items,
                    db_queries=db_q,
                    upstream_calls=up_c,
                    deliveries=deliv,
                    stage_timings=stage_timings or None,
                )
                reset_job_counters(token_jc)

        _runner.__name__ = job_id
        _runner.__qualname__ = f"bme.job.{job_id}"
        return _runner

    def _on_scheduler_overlap(sched_ref: AsyncIOScheduler, event: Any) -> None:
        jid = str(getattr(event, "job_id", None) or "unknown")
        jobj = sched_ref.get_job(jid)
        jname = str(getattr(jobj, "name", None) or jid)
        GLOBAL_PERF.record_job_overlap(jid, jname)

    scheduler.add_listener(
        lambda ev: _on_scheduler_overlap(scheduler, ev),
        EVENT_JOB_MAX_INSTANCES | EVENT_JOB_MISSED,
    )
    leaderboard_scheduler.add_listener(
        lambda ev: _on_scheduler_overlap(leaderboard_scheduler, ev),
        EVENT_JOB_MAX_INSTANCES | EVENT_JOB_MISSED,
    )

    def _attach_task_logger(task: asyncio.Task[Any], label: str) -> asyncio.Task[Any]:
        def _done_cb(done_task: asyncio.Task[Any]) -> None:
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.warning("Startup task %s failed: %s: %s", label, type(exc).__name__, exc)

        task.add_done_callback(_done_cb)
        return task

    async def post_init(app: Application) -> None:
        # 1. Start lightweight HTTP health server if not already started pre-bootstrap
        health_bind_error: Exception | None = app.bot_data.get("health_bind_error")
        if not health_server.is_running and health_bind_error is None:
            try:
                await health_server.start()
            except Exception as exc:  # noqa: BLE001
                health_bind_error = exc
                app.bot_data["health_bind_error"] = exc
                logger.critical(
                    "Health HTTP server failed to bind on 0.0.0.0:%d: %s",
                    health_server.port,
                    exc,
                )

        app.bot_data["health_state"] = health_state
        app.bot_data["health_server"] = health_server

        try:
            logger.info(
                "owner configured: %s",
                "yes" if settings.owner_telegram_id > 0 else "no",
            )
            logger.info(
                "gemini configured: %s | model=%s",
                "yes" if bool(settings.gemini_api_key) else "no",
                settings.gemini_model,
            )
            t_boot0 = time.monotonic()
            logger.info("Connecting to Supabase PostgreSQL via %s", settings.safe_db_target())
            await db.open()
            t_open_ms = (time.monotonic() - t_boot0) * 1000.0
            t_v0 = time.monotonic()
            await db.verify_connection_and_schema()
            await db.ensure_owner(settings.owner_telegram_id)
            t_ver_ms = (time.monotonic() - t_v0) * 1000.0
            logger.info(
                "startup_profile db_open_ms=%.1f db_verify_ms=%.1f",
                t_open_ms,
                t_ver_ms,
            )
            try:
                active_penalties = await db.list_active_rate_penalties()
                if active_penalties:
                    hydrated = rate_limiter.hydrate_penalties(active_penalties)
                    logger.info("Hydrated %d persisted rate-limit penalty state(s) from DB", hydrated)
            except Exception as rl_exc:  # noqa: BLE001
                logger.warning("Rate-limit penalty hydration skipped: %s", type(rl_exc).__name__)
            health_state.set_db(db)
            health_state.set_database_status("ok")
        except Exception as exc:  # noqa: BLE001
            from bot.db import classify_db_error

            health_state.set_database_status(classify_db_error(exc), error_detail=f"{type(exc).__name__}: {str(exc)[:100]}")
            logger.critical(
                "Database startup failed (%s): %s",
                settings.safe_db_target(),
                exc,
            )
            raise

        error_log = ErrorLogService(
            db=db,
            bot=app.bot,
            owner_telegram_id=settings.owner_telegram_id,
            secrets=settings.secrets_for_redaction(),
        )
        if getattr(db, "missing_error_log_components", None):
            error_log.mark_db_unsupported_components(db.missing_error_log_components)
        if health_bind_error is not None:
            await error_log.log(
                severity="CRITICAL",
                component="health",
                error_type=type(health_bind_error).__name__,
                message=f"Failed to bind health HTTP server on 0.0.0.0:{health_server.port}: {health_bind_error}",
                exc=health_bind_error,
                bot_action="logged CRITICAL, continued Telegram polling",
            )
        else:
            await error_log.log(
                severity="INFO",
                component="health",
                error_type="HealthServerStarted",
                message=f"Health HTTP server listening on 0.0.0.0:{health_server.bound_port} (/healthz)",
                bot_action="serving GET/HEAD health checks",
            )
        gemini = GeminiAdvisor(
            api_key=settings.gemini_api_key,
            api_keys=settings.gemini_api_key_slots(),
            model=settings.gemini_model,
            redactor=error_log.redactor,
            db=db,
            error_log=error_log,
        )
        health_state.set_gemini(gemini)
        price_service = TokenPriceService(
            http_client=price_http_client,
            coingecko_api_key=settings.coingecko_api_key,
            error_log=error_log,
            cache=cache,
        )
        subscription_service = SubscriptionService(
            db=db,
            premium_enabled=settings.premium_enabled,
            webapp_url=settings.webapp_url,
            bot=app.bot,
            owner_telegram_id=settings.owner_telegram_id,
            cache=cache,
        )
        payment_verifier = PaymentVerifyService(
            db=db,
            subscription_service=subscription_service,
            bsc_rpc_url=settings.bsc_rpc_url,
        )
        health_server.webapp_router = WebAppRouter(
            db=db,
            bot_token=settings.bot_token,
            owner_telegram_id=settings.owner_telegram_id,
            subscription_service=subscription_service,
            payment_verifier=payment_verifier,
        )
        notifier = NotificationService(
            db=db,
            bot=app.bot,
            cache=cache,
            error_log=error_log,
            owner_telegram_id=settings.owner_telegram_id,
            price_service=price_service,
            subscription_service=subscription_service,
        )
        explanation_service = EventExplanationService(
            db=db, gemini=gemini, cache=cache, error_log=error_log
        )
        translation_service = EventTranslationService(
            db=db, gemini=gemini, cache=cache, error_log=error_log
        )
        event_service = EventService(
            db=db,
            notifier=notifier,
            cache=cache,
            error_log=error_log,
            explanation_service=explanation_service,
            translation_service=translation_service,
        )

        ann_checker = AnnouncementChecker(
            http_client, event_service, db, error_log=error_log, gemini=gemini
        )
        lb_checker = LeaderboardChecker(
            lb_http_client,
            db,
            notifier,
            cache=cache,
            error_log=error_log,
            price_service=price_service,
            probe_interval_seconds=settings.leaderboard_probe_seconds,
            stagger_max_seconds=4,
        )
        onchain_checker = OnChainChecker(
            rpc_pool, db, cache=cache, error_log=error_log, notifier=notifier
        )
        booster_checker = BoosterChecker(
            http_client,
            event_service,
            db,
            notifier=notifier,
            cache=cache,
            error_log=error_log,
            poll_interval_seconds=DEFAULT_BOOSTER_POLL_SECONDS,
        )

        # Live-verified official sources running in production:
        # 1. Binance CMS Announcements API (Spot, Alpha Trading, Alpha Points, DeFi, Booster, Pre-TGE)
        # 2. Binance growth-paas Leaderboard API (Spot After-Top-1,000)
        # 3. Binance Web3 Exclusive Booster / Airdrop Details public JSON APIs (~5 min polite poll)
        # 4. Ethereum/BSC JSON-RPC On-Chain Mint Logs (DeFi vaults)
        checkers = {
            "announcements": ann_checker,
            "booster": booster_checker,
            "leaderboard": lb_checker,
            "onchain": onchain_checker,
        }
        scanner = FullScanService(
            db=db,
            event_service=event_service,
            checkers=checkers,
            error_log=error_log,
            translation_service=translation_service,
        )

        from bot.services.alerts_engine import AlertsEngine
        from bot.services.market_data import MarketDataService

        market_data = MarketDataService(
            db=db,
            http_client=price_http_client,
            coingecko_keys=settings.coingecko_key_slots(),
            price_service=price_service,
            gemini=gemini,
            backers_provider_key=settings.backers_provider_api_key,
            unlocks_provider_key=settings.unlocks_provider_api_key,
            upcoming_provider_key=settings.upcoming_provider_api_key,
        )
        price_service.market_data = market_data
        alerts_engine = AlertsEngine(
            db=db,
            bot=app.bot,
            market_data=market_data,
            subscription_service=subscription_service,
            cache=cache,
        )
        advisor_engine = AdvisorEngine(
            db=db,
            gemini=gemini,
            market_data=market_data,
            price_service=price_service,
            subscription_service=subscription_service,
            event_service=event_service,
            notifier=notifier,
            cache=cache,
            error_log=error_log,
            owner_telegram_id=settings.owner_telegram_id,
        )
        health_state.set_advisor(advisor_engine)
        if health_server.webapp_router is not None:
            health_server.webapp_router.advisor_engine = advisor_engine
            health_server.webapp_router.market_data = market_data
            health_server.webapp_router.gemini = gemini

        app.bot_data["settings"] = settings
        app.bot_data["db"] = db
        app.bot_data["cache"] = cache
        app.bot_data["rate_limiter"] = rate_limiter
        app.bot_data["error_log"] = error_log
        app.bot_data["gemini"] = gemini
        app.bot_data["price_service"] = price_service
        app.bot_data["market_data"] = market_data
        app.bot_data["alerts_engine"] = alerts_engine
        app.bot_data["advisor_engine"] = advisor_engine
        app.bot_data["explanation_service"] = explanation_service
        app.bot_data["translation_service"] = translation_service
        app.bot_data["notifier"] = notifier
        app.bot_data["subscription_service"] = subscription_service
        app.bot_data["payment_verifier"] = payment_verifier
        app.bot_data["event_service"] = event_service
        app.bot_data["checkers"] = checkers
        app.bot_data["scanner"] = scanner
        app.bot_data["scheduler"] = scheduler
        app.bot_data["leaderboard_scheduler"] = leaderboard_scheduler

        async def log_heartbeat() -> None:
            last_check: datetime | None = None
            try:
                last_check = await db.get_last_check_time()
            except Exception:  # noqa: BLE001
                last_check = None
            lag = GLOBAL_LAG_WATCHDOG.stats()
            logger.info(
                "heartbeat ok, last check at %s | loop_lag_p95=%.1fms max=%.1fms stalls=%d | pool=%s | cache=%s",
                format_utc_dhaka(last_check) if last_check else "none yet",
                lag.get("p95_lag_ms", 0.0),
                lag.get("loop_lag_max_ms", 0.0),
                lag.get("stall_count_gt_200ms", 0),
                db.pool_metrics() if hasattr(db, "pool_metrics") else {},
                cache.stats(),
            )

        async def log_self_stats() -> None:
            snap = GLOBAL_PERF.self_stats_snapshot(
                db_pool_metrics=db.pool_metrics() if hasattr(db, "pool_metrics") else None,
                cache_sizes=cache.stats() if hasattr(cache, "stats") else None,
                executor_stats={
                    "reg_workers": getattr(getattr(market_data, "_build_executor", None), "_max_workers", 1),
                    "png_workers": getattr(getattr(market_data, "_png_executor", None), "_max_workers", 2),
                    "bg_gate_active": GLOBAL_BG_GATE.active_job_id or "-",
                    "bg_gate_waiting": GLOBAL_BG_GATE.waiting_count,
                },
            )
            logger.info(
                "self_stats uptime=%ds rss=%.1fMB tasks=%d runnable=%d "
                "loop_lag_p50=%.1fms p95=%.1fms max=%.1fms "
                "bg_running=%s tg_in_use=%s price_races=%d del_backlog=%d del_drop=%d "
                "err_q=%d wb_q=%d pool=%s surface_caches=%s captures=%s",
                snap["uptime_s"],
                snap["rss_mb"],
                snap["tasks"],
                snap["runnable_tasks"],
                snap["loop_lag_p50_ms"],
                snap["loop_lag_p95_ms"],
                snap["loop_lag_max_ms"],
                snap["bg_running_jobs"],
                snap["tg_in_use"],
                snap["price_races_in_flight"],
                snap["delete_backlog"],
                snap["delete_dropped"],
                snap["error_log_queue_depth"],
                snap["write_behind_queue_depth"],
                snap["pool"],
                snap["surface_caches"],
                snap["lag_captures_top"],
            )

        # Tap-first priority schedule + startup grace window (§6.1-6.7, v2.1.7):
        # Minute 1 stays free for owner/public taps; heavy jobs serialize behind GLOBAL_BG_GATE.
        boot_dt = datetime.now(timezone.utc)
        scheduler.add_job(
            _bounded,
            "interval",
            args=[lambda: ann_checker.run_once(soft_budget_seconds=18.0)],
            kwargs={
                "job_id": "announcements",
                "job_name": "Binance Announcements",
                "priority": PRIORITY_P2,
                "lane": "checkers",
                "budget_seconds": 22.0,
            },
            seconds=settings.announcement_poll_seconds,
            next_run_time=boot_dt + timedelta(seconds=12),
            jitter=8,
            id="announcements",
            name="Binance Announcements",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _bounded,
            "interval",
            args=[booster_checker.run_once],
            kwargs={
                "job_id": "booster_live",
                "job_name": "Booster Live Poll",
                "priority": PRIORITY_P2,
                "lane": "checkers",
                "budget_seconds": 20.0,
            },
            seconds=DEFAULT_BOOSTER_POLL_SECONDS,
            next_run_time=boot_dt + timedelta(seconds=125),
            jitter=20,
            id="booster_live",
            name="Booster Live Poll",
            max_instances=1,
            coalesce=True,
        )
        # Independent 5-minute leaderboard light probe (isolated scheduler; never gated by heavy jobs)
        leaderboard_scheduler.add_job(
            _run_perf_job(
                "leaderboard_probe",
                "Leaderboard 5m Probe",
                lb_checker.run_probe_cycle,
                gated=False,
            ),
            "interval",
            seconds=settings.leaderboard_probe_seconds,
            next_run_time=boot_dt + timedelta(seconds=45),
            jitter=8,
            id="leaderboard_probe",
            name="Leaderboard 5m Probe",
            max_instances=1,
            coalesce=False,
            misfire_grace_time=30,
        )
        lb_checker.set_next_cycle_provider(
            lambda: (
                job.next_run_time
                if (job := leaderboard_scheduler.get_job("leaderboard_probe")) is not None
                else None
            )
        )
        scheduler.add_job(
            _run_perf_job(
                "price_refresh",
                "Spot Price Cache Refresh",
                lb_checker.refresh_active_token_prices,
                priority=PRIORITY_P3,
                lane="checkers",
                budget_seconds=12.0,
            ),
            "interval",
            seconds=240,
            next_run_time=boot_dt + timedelta(seconds=110),
            jitter=15,
            id="price_refresh",
            name="Spot Price Cache Refresh",
            max_instances=1,
            coalesce=True,
        )
        # Lightweight Binance Alpha L1 prewarm (75s with jitter avoids 60s LCM lockstep collisions)
        scheduler.add_job(
            _run_perf_job(
                "alpha_market_prewarm",
                "Alpha Market L1 Prewarm",
                lambda: market_data.get_alpha_token_list(force_refresh=True),
                priority=PRIORITY_P3,
                lane="checkers",
                budget_seconds=12.0,
            ),
            "interval",
            seconds=75,
            next_run_time=boot_dt + timedelta(seconds=95),
            jitter=12,
            id="alpha_market_prewarm",
            name="Alpha Market L1 Prewarm",
            max_instances=1,
            coalesce=True,
        )
        # Periodic world catalog refresh (after startup grace; backed-off 418s never spin)
        scheduler.add_job(
            _run_perf_job(
                "world_catalog_refresh",
                "World Token Registry Refresh",
                market_data.refresh_world_catalogs,
                priority=PRIORITY_P3,
                lane="checkers",
                budget_seconds=30.0,
            ),
            "interval",
            minutes=60,
            next_run_time=boot_dt + timedelta(seconds=150),
            jitter=30,
            id="world_catalog_refresh",
            name="World Token Registry Refresh",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _bounded,
            "interval",
            args=[onchain_checker.run_once],
            kwargs={
                "job_id": "onchain",
                "job_name": "DeFi On-Chain Scanner",
                "priority": PRIORITY_P2,
                "lane": "checkers",
                "budget_seconds": 25.0,
            },
            seconds=settings.defi_onchain_poll_seconds,
            next_run_time=boot_dt + timedelta(seconds=180),
            jitter=30,
            id="onchain",
            name="DeFi On-Chain Scanner",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _run_perf_job(
                "notify_resume",
                "Resume Incomplete Notification Claims",
                notifier.resume_incomplete_broadcasts,
                priority=PRIORITY_P2,
                lane="checkers",
                budget_seconds=10.0,
            ),
            "date",
            run_date=boot_dt + timedelta(seconds=6),
            id="notify_resume",
            name="Resume Incomplete Notification Claims",
            max_instances=1,
        )
        scheduler.add_job(
            _run_perf_job(
                "lifecycle",
                "Event Lifecycle Notifications",
                notifier.process_lifecycle_notifications,
                priority=PRIORITY_P3,
                lane="checkers",
                budget_seconds=8.0,
            ),
            "interval",
            seconds=60,
            next_run_time=boot_dt + timedelta(seconds=50),
            jitter=8,
            id="lifecycle",
            name="Event Lifecycle Notifications",
            max_instances=1,
            coalesce=True,
        )
        async def _run_price_spike_unlock_alerts() -> dict[str, Any]:
            outcome = "ok"
            total_items = 0
            total_fired = 0
            stage_timings: dict[str, float] = {}
            try:
                t_p = time.monotonic()
                r1 = await alerts_engine.check_price_alerts()
                stage_timings["price"] = round((time.monotonic() - t_p) * 1000.0, 1)
                t_s = time.monotonic()
                r2 = await alerts_engine.check_spike_alerts()
                stage_timings["spike"] = round((time.monotonic() - t_s) * 1000.0, 1)
                t_u = time.monotonic()
                r3 = await alerts_engine.check_unlock_reminders()
                stage_timings["unlock"] = round((time.monotonic() - t_u) * 1000.0, 1)
                for r in (r1, r2, r3):
                    if isinstance(r, dict):
                        total_items += int(r.get("checked", 0) or 0)
                        total_fired += int(r.get("fired", 0) or 0)
                        if r.get("outcome") in ("yielded_budget", "yielded_pressure") or r.get("yielded_budget"):
                            outcome = str(r.get("outcome") or "yielded_budget")
                return {
                    "checked": total_items,
                    "fired": total_fired,
                    "outcome": outcome,
                    "stage_timings": stage_timings,
                }
            except Exception as exc:  # noqa: BLE001
                logger.exception("Alerts engine 60s cycle failed (%s): %s", type(exc).__name__, exc)
                if error_log is not None:
                    try:
                        await error_log.log(
                            severity="ERROR",
                            component="main",
                            error_type=type(exc).__name__,
                            message=f"Alerts 60s cycle failed: {exc}",
                            exc=exc,
                            bot_action="logged error and continued scheduler",
                        )
                    except Exception:
                        pass
                raise

        async def _run_whale_alerts() -> dict[str, Any]:
            try:
                res_w = await alerts_engine.check_whale_alerts() or {}
                return res_w
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "Whale alerts cycle failed (stage=%s): %s",
                    getattr(alerts_engine, "last_whale_stage", "unknown"),
                    exc,
                )
                if error_log is not None:
                    try:
                        await error_log.log(
                            severity="ERROR",
                            component="main",
                            error_type=type(exc).__name__,
                            message=f"Whale alerts cycle failed (stage={getattr(alerts_engine, 'last_whale_stage', 'unknown')}): {exc}",
                            exc=exc,
                            bot_action="kept worker running, recorded whale failure telemetry",
                        )
                    except Exception:
                        pass
                raise

        scheduler.add_job(
            _run_perf_job(
                "alerts_price_spike_unlock",
                "Alerts Price/Spike/Unlock",
                _run_price_spike_unlock_alerts,
                priority=PRIORITY_P3,
                lane="checkers",
                budget_seconds=15.0,
            ),
            "interval",
            seconds=settings.alerts_poll_seconds,
            next_run_time=boot_dt + timedelta(seconds=80),
            jitter=7,
            id="alerts_price_spike_unlock",
            name="Alerts Price/Spike/Unlock",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _run_perf_job(
                "alerts_whale",
                "Alerts Whale Poll",
                _run_whale_alerts,
                priority=PRIORITY_P2,
                lane="checkers",
                budget_seconds=15.0,
            ),
            "interval",
            seconds=settings.whale_poll_seconds,
            next_run_time=boot_dt + timedelta(seconds=65),
            jitter=5,
            id="alerts_whale",
            name="Alerts Whale Poll",
            max_instances=1,
            coalesce=True,
        )
        async def _run_event_retention() -> None:
            try:
                await event_service.run_retention_cleanup(lb_checker=lb_checker)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Daily event retention cleanup failed: %s", type(exc).__name__)
                if error_log is not None:
                    try:
                        await error_log.log(
                            severity="WARNING",
                            component="db",
                            error_type=type(exc).__name__,
                            message=f"Daily 20-day event retention cleanup failed: {exc}",
                            exc=exc,
                            bot_action="will retry on next daily schedule",
                        )
                    except Exception:  # noqa: BLE001
                        pass

        async def _prune_db_tables() -> None:
            try:
                n_sess = await db.prune_expired_sessions()
                n_rl = await db.prune_old_rate_penalties(keep_days=7)
                n_lb = await db.prune_old_leaderboard_snapshots(keep_per_event=5)
                if n_sess or n_rl or n_lb:
                    logger.info(
                        "DB retention cleanup removed sessions=%d rate_penalties=%d old_lb_snapshots=%d",
                        n_sess,
                        n_rl,
                        n_lb,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("DB retention cleanup failed: %s", type(exc).__name__)

        scheduler.add_job(
            _run_event_retention,
            "interval",
            hours=24,
            jitter=120,
            id="event_retention",
            name="20-Day Event Retention Cleanup",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _run_perf_job("error_log_retention", "Error Log Retention", error_log.prune_old_logs),
            "interval",
            hours=12,
            jitter=60,
            id="error_log_retention",
            name="Error Log Retention",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _prune_db_tables,
            "interval",
            hours=24,
            jitter=120,
            id="db_table_retention",
            name="DB Table Retention Cleanup",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _bounded_gemini,
            "interval",
            args=[explanation_service.process_pending_and_backfill],
            kwargs={"job_id": "join_guide_backfill", "job_name": "Gemini Join Guide Backfill"},
            seconds=300,
            next_run_time=boot_dt + timedelta(seconds=140),
            jitter=20,
            id="join_guide_backfill",
            name="Gemini Join Guide Backfill",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _bounded_gemini,
            "interval",
            args=[translation_service.process_pending_and_backfill],
            kwargs={"job_id": "bn_translation_backfill", "job_name": "Gemini BN Translation Backfill"},
            seconds=300,
            next_run_time=boot_dt + timedelta(seconds=170),
            jitter=25,
            id="bn_translation_backfill",
            name="Gemini BN Translation Backfill",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _run_perf_job(
                "subscription_lifecycle",
                "Subscription Expiry & Reminders",
                subscription_service.process_daily_expiries_and_reminders,
            ),
            "interval",
            hours=1,
            next_run_time=boot_dt + timedelta(seconds=240),
            jitter=60,
            id="subscription_lifecycle",
            name="Subscription Expiry & Reminders",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            log_heartbeat,
            "interval",
            seconds=settings.heartbeat_seconds,
            jitter=10,
            id="heartbeat",
            name="Worker Heartbeat",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            log_self_stats,
            "interval",
            seconds=600,
            next_run_time=boot_dt + timedelta(seconds=600),
            jitter=20,
            id="self_stats_10m",
            name="10-Min Worker Self-Stats",
            max_instances=1,
            coalesce=True,
        )
        # Early 60s and 300s danger-window self_stats snapshots (§4.6)
        for _early_s in (60, 300):
            scheduler.add_job(
                log_self_stats,
                "date",
                run_date=boot_dt + timedelta(seconds=_early_s),
                id=f"self_stats_{_early_s}s",
                name=f"Early Worker Self-Stats ({_early_s}s)",
            )

        async def _flush_write_behind() -> dict[str, Any]:
            n_ls = await db.flush_last_seen_updates() if hasattr(db, "flush_last_seen_updates") else 0
            n_el = await error_log.flush_background_queue() if hasattr(error_log, "flush_background_queue") else 0
            return {"items": int(n_ls) + int(n_el)}

        scheduler.add_job(
            _run_perf_job(
                "write_behind_flush",
                "Write-Behind Queue Flush",
                _flush_write_behind,
                priority=PRIORITY_P4,
                lane="backfills",
                budget_seconds=10.0,
            ),
            "interval",
            seconds=60,
            next_run_time=boot_dt + timedelta(seconds=75),
            jitter=10,
            id="write_behind_flush",
            name="Write-Behind Queue Flush",
            max_instances=1,
            coalesce=True,
        )
        async def _run_advisor_watch_and_claim_cycle(eng: AdvisorEngine) -> dict[str, int]:
            w = await eng.process_watch_triggers()
            c = await eng.process_claim_reminders()
            return {"sent": int(w.get("sent", 0)) + int(c.get("sent", 0))}

        scheduler.add_job(
            _run_perf_job(
                "advisor_watches_and_reminders",
                "Advisor Watch & Claim Reminders",
                lambda: _run_advisor_watch_and_claim_cycle(advisor_engine),
                priority=PRIORITY_P3,
                lane="backfills",
                budget_seconds=25.0,
            ),
            "interval",
            seconds=900,
            next_run_time=boot_dt + timedelta(seconds=180),
            jitter=25,
            id="advisor_watches_and_reminders",
            name="Advisor Watch & Claim Reminders",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _run_perf_job(
                "advisor_daily_briefs",
                "Advisor Daily Briefs",
                advisor_engine.process_daily_briefs,
                priority=PRIORITY_P4,
                lane="backfills",
                budget_seconds=30.0,
            ),
            "interval",
            seconds=900,
            next_run_time=boot_dt + timedelta(seconds=210),
            jitter=25,
            id="advisor_daily_briefs",
            name="Advisor Daily Briefs",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _run_perf_job(
                "advisor_session_prune",
                "Advisor Expired Session Prune",
                lambda: db.prune_expired_advisor_data(),
                priority=PRIORITY_P4,
                lane="backfills",
                budget_seconds=15.0,
            ),
            "interval",
            seconds=1800,
            next_run_time=boot_dt + timedelta(seconds=240),
            jitter=30,
            id="advisor_session_prune",
            name="Advisor Expired Session Prune",
            max_instances=1,
            coalesce=True,
        )
        scheduler.start()
        leaderboard_scheduler.start()
        GLOBAL_LAG_WATCHDOG.start()

        async def _staggered_startup(
            delay_seconds: float,
            fn: Any,
            *,
            gemini_job: bool = False,
            job_id: str = "startup",
            priority: int = PRIORITY_P3,
            budget_seconds: float = 20.0,
        ) -> None:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            if gemini_job:
                await _bounded_gemini(fn, job_id=job_id, job_name=job_id)
            else:
                await _bounded(fn, job_id=job_id, job_name=job_id, priority=priority, budget_seconds=budget_seconds)

        async def _independent_lb_startup(delay_seconds: float) -> None:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            await lb_checker.run_startup_catchup_probe()

        # Startup staged warmup (Item D): warm hot first-tap menu/flags/admins/event lists BEFORE deep market catalogs!
        async def _warmup_and_migrate() -> dict[str, Any]:
            from bot.formatting import render_event_button_label
            from bot.ui import make_unique_button_labels

            stage_timings: dict[str, float] = {}
            stage_counts: dict[str, int] = {"flags": 0, "admins": 0, "categories": 0, "event_lists": 0, "market": 0}
            deferred_jobs: list[str] = ["network_catalog_refresh", "legacy_alert_migration"]

            # Stage 1: Hot interactive first-tap caches (flags, admin snapshot, categories, subcategories, event lists)
            ts1 = time.monotonic()
            try:
                if hasattr(subscription_service, "get_settings"):
                    await subscription_service.get_settings()
                if hasattr(subscription_service, "get_feature_flags"):
                    await subscription_service.get_feature_flags()
                await subscription_service.get_global_flags()
                stage_counts["flags"] = 1
            except Exception as f_exc:  # noqa: BLE001
                logger.debug("Warmup flags skipped: %s", type(f_exc).__name__)

            try:
                if getattr(settings, "owner_telegram_id", None) and hasattr(db, "ensure_owner"):
                    await db.ensure_owner(int(settings.owner_telegram_id))
                    if isinstance(app.bot_data, dict):
                        app.bot_data.setdefault("_owner_db_verified_ids", set()).add((id(db), int(settings.owner_telegram_id)))
                if hasattr(db, "list_admins") and hasattr(cache, "seed_admin_snapshot"):
                    adm_rows = await db.list_admins()
                    epoch = int(getattr(db, "_admin_cache_epoch", 0) or 0)
                    stage_counts["admins"] = cache.seed_admin_snapshot(adm_rows, epoch=epoch)
            except Exception as adm_exc:  # noqa: BLE001
                logger.debug("Warmup admins skipped: %s", type(adm_exc).__name__)

            try:
                if hasattr(db, "list_categories"):
                    cats = await db.list_categories()
                    cache.set_categories(cats)
                    stage_counts["categories"] = len(cats)
                    for cat in cats:
                        cid = int(cat["id"])
                        subs = await db.list_subcategories(cid)
                        cache.set_subcategories(cid, subs)
                        await asyncio.sleep(0)
                        if cat.get("is_visible", True):
                            for sc in subs:
                                scid = int(sc["id"])
                                for lg in ("en", "bn"):
                                    evs = await db.list_visible_events_for_subcategory(scid, lg)
                                    pairs = make_unique_button_labels(
                                        [(render_event_button_label(e, d, lg), str(e["id"])) for e, d in evs]
                                    )
                                    cache.set_event_list(
                                        scid,
                                        lg,
                                        {
                                            "sub_name": sc["name_bn"] if lg == "bn" else sc["name_en"],
                                            "category_id": cid,
                                            "items": [{"id": eid, "label": lbl} for lbl, eid in pairs],
                                        },
                                    )
                                    stage_counts["event_lists"] += 1
                                    await asyncio.sleep(0)
            except Exception as cat_exc:  # noqa: BLE001
                logger.debug("Warmup categories/events note: %s", type(cat_exc).__name__)
            stage_timings["hot_menu_ms"] = round((time.monotonic() - ts1) * 1000.0, 1)

            # Stage 2: Market L2 hydration (bounded to <= 8s so warmup never stalls 20s)
            ts2 = time.monotonic()
            md_res: dict[str, Any] = {}
            outcome_str = "ok"
            try:
                md_res = await asyncio.wait_for(market_data.warmup(defer_network_refresh=True), timeout=8.0)
                stage_counts["market"] = int(md_res.get("registry_count") or md_res.get("count") or 0)
            except asyncio.TimeoutError:
                outcome_str = "yielded_budget"
                deferred_jobs.append("market_l2_remainder")
            except Exception as md_exc:  # noqa: BLE001
                logger.debug("Warmup market L2 note: %s", type(md_exc).__name__)
            stage_timings["market_l2_ms"] = round((time.monotonic() - ts2) * 1000.0, 1)

            total_items = sum(stage_counts.values())
            logger.info(
                "startup_warmup outcome=%s items=%d flags=%d admins=%d categories=%d event_lists=%d market=%d hot_ms=%.1f market_ms=%.1f deferred=%s",
                outcome_str,
                total_items,
                stage_counts["flags"],
                stage_counts["admins"],
                stage_counts["categories"],
                stage_counts["event_lists"],
                stage_counts["market"],
                stage_timings["hot_menu_ms"],
                stage_timings["market_l2_ms"],
                ",".join(deferred_jobs),
            )
            return {
                "items": total_items,
                "stage_timings": stage_timings,
                "stages": stage_counts,
                "deferred_jobs": deferred_jobs,
                "outcome": outcome_str,
            }

        async def _deferred_legacy_migration() -> dict[str, Any]:
            migrated = 0
            if market_data._registry_snapshot is not None and hasattr(db, "migrate_legacy_alert_identities"):
                try:
                    migrated = int(await db.migrate_legacy_alert_identities(market_data._registry_snapshot) or 0)
                except Exception as mig_exc:  # noqa: BLE001
                    logger.debug("Legacy alert identity migration skipped: %s", type(mig_exc).__name__)
            return {"items": migrated, "outcome": "ok"}

        app.bot_data["startup_alpha_warmup_task"] = _attach_task_logger(
            asyncio.create_task(_staggered_startup(1.5, _warmup_and_migrate, job_id="startup_warmup", priority=PRIORITY_P3)),
            "startup_alpha_warmup",
        )
        # Startup catch-up runs independently of heavy gate so changed snapshots notify immediately
        app.bot_data["startup_probe_task"] = _attach_task_logger(
            asyncio.create_task(_independent_lb_startup(3.0)),
            "startup_probe",
        )
        # In-place repair + legacy migration deferred cleanly past minute-0 interactive window
        async def _startup_repairs() -> None:
            await _deferred_legacy_migration()
            await event_service.migrate_booster_and_pre_tge_rows()
            await event_service.cleanup_ended_first_seen_rows()
            await event_service.repair_broken_defi_events(ann_checker=ann_checker)
            await explanation_service.purge_stale_auto_guides()

        app.bot_data["startup_defi_repair_task"] = _attach_task_logger(
            asyncio.create_task(_staggered_startup(35.0, _startup_repairs, job_id="startup_repairs", priority=PRIORITY_P3)),
            "startup_defi_repair",
        )
        if getattr(db, "missing_columns", None):
            await error_log.log(
                severity="WARNING",
                component="db",
                error_type="SchemaColumnsMissing",
                message=(
                    f"Missing DB column(s): {', '.join(db.missing_columns)}. "
                    "Re-run db/schema.sql in Supabase SQL Editor (notifications continue via fallback)."
                ),
                bot_action="using graceful fallback until owner re-runs db/schema.sql",
            )
        if settings.legacy_leaderboard_poll_env_value:
            await error_log.log(
                severity="WARNING",
                component="main",
                error_type="DeprecatedEnvVar",
                message=(
                    f"Legacy LEADERBOARD_POLL_SECONDS={settings.legacy_leaderboard_poll_env_value} is set and ignored; "
                    f"using leaderboard_probe_seconds={settings.leaderboard_probe_seconds}s. Remove the legacy env var."
                ),
                bot_action="ignored legacy LEADERBOARD_POLL_SECONDS",
            )
        if gemini.enabled:
            app.bot_data["startup_bn_translation_backfill_task"] = _attach_task_logger(
                asyncio.create_task(
                    _staggered_startup(210.0, translation_service.process_pending_and_backfill, gemini_job=True, job_id="startup_bn_backfill")
                ),
                "startup_bn_translation_backfill",
            )
            app.bot_data["startup_guide_backfill_task"] = _attach_task_logger(
                asyncio.create_task(
                    _staggered_startup(240.0, explanation_service.process_pending_and_backfill, gemini_job=True, job_id="startup_guide_backfill")
                ),
                "startup_guide_backfill",
            )
        if getattr(app, "updater", None) is not None:
            health_state.set_polling_probe(
                lambda: bool(app.updater.running) if app.updater is not None else health_state.bot_polling
            )
            health_state.set_bot_polling(bool(app.updater.running))
        else:
            health_state.set_bot_polling(True)
        try:
            if hasattr(db, "delete_retired_checker_states"):
                removed_retired = await db.delete_retired_checker_states()
                if removed_retired:
                    logger.info("Purged %d retired checker_state row(s) on startup", removed_retired)
        except Exception as ret_exc:  # noqa: BLE001
            logger.debug("Retired checker_state cleanup skipped: %s", type(ret_exc).__name__)
        await health_state.refresh_if_stale(force=True)
        await error_log.log(
            severity="INFO",
            component="main",
            error_type="WorkerStarted",
            message=f"Worker v{BOT_VERSION} initialized and background scheduler started",
            bot_action="resumed from Supabase without duplicate notifications",
        )
        logger.info(
            "Worker v%s started at %s (no re-notification of old events; resuming from Supabase)",
            BOT_VERSION,
            datetime.now(timezone.utc).isoformat(),
        )

    async def post_shutdown(app: Application) -> None:
        health_state.set_polling_probe(None)
        health_state.set_bot_polling(False)
        pending_tasks: list[asyncio.Task[Any]] = []
        for task_key in (
            "startup_alpha_warmup_task",
            "startup_price_warmup_task",
            "startup_probe_task",
            "startup_defi_repair_task",
            "startup_lifecycle_catchup_task",
            "startup_guide_backfill_task",
            "startup_bn_translation_backfill_task",
        ):
            t_obj = app.bot_data.get(task_key)
            if t_obj is not None and not t_obj.done():
                t_obj.cancel()
                pending_tasks.append(t_obj)
        if pending_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending_tasks, return_exceptions=True),
                    timeout=5.0,
                )
            except asyncio.TimeoutError:
                logger.warning("Timed out waiting for %d cancelled startup task(s)", len(pending_tasks))
        GLOBAL_LAG_WATCHDOG.stop()
        if leaderboard_scheduler.running:
            leaderboard_scheduler.shutdown(wait=False)
        if scheduler.running:
            scheduler.shutdown(wait=False)
        try:
            await health_server.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Error stopping health server: %s", type(exc).__name__)
        try:
            from bot.ui import drain_background_deletes

            await drain_background_deletes(app, timeout_seconds=1.5)
        except Exception:  # noqa: BLE001
            pass
        if hasattr(db, "flush_last_seen_updates"):
            try:
                await db.flush_last_seen_updates()
            except Exception:  # noqa: BLE001
                pass
        error_log = app.bot_data.get("error_log")
        if error_log is not None and hasattr(error_log, "flush_background_queue"):
            try:
                await error_log.flush_background_queue(max_items=64)
            except Exception:  # noqa: BLE001
                pass
        if error_log is not None:
            try:
                await error_log.log(
                    severity="INFO",
                    component="main",
                    error_type="WorkerShutdown",
                    message="Worker shutting down cleanly",
                    bot_action="stopped scheduler and closed pools",
                )
            except Exception:  # noqa: BLE001
                pass
        for res_name, res_obj in (
            ("gemini", app.bot_data.get("gemini")),
            ("market_data", app.bot_data.get("market_data")),
            ("price_service", app.bot_data.get("price_service")),
            ("price_http_client", price_http_client),
            ("lb_http_client", lb_http_client),
            ("http_client", http_client),
            ("rpc_pool", rpc_pool),
            ("db", db),
        ):
            if res_obj is not None:
                try:
                    await res_obj.close()
                except Exception as close_exc:  # noqa: BLE001
                    logger.warning("Failed closing %s during shutdown: %s", res_name, type(close_exc).__name__)
        logger.info("Worker shut down cleanly")

    async def _cleanup_pre_init_resources() -> None:
        """Close local HTTP/RPC client pools if a bootstrap attempt fails before post_init runs."""
        for res_obj in (price_http_client, lb_http_client, http_client, rpc_pool):
            try:
                await res_obj.close()
            except Exception:  # noqa: BLE001
                pass

    # Explicit HTTPXRequest timeouts & pool sizes (v2.1.5): absorb transient API latency without stalling updates
    api_request = HTTPXRequest(
        connection_pool_size=TELEGRAM_CONNECTION_POOL_SIZE,
        connect_timeout=TELEGRAM_CONNECT_TIMEOUT,
        read_timeout=TELEGRAM_READ_TIMEOUT,
        write_timeout=TELEGRAM_WRITE_TIMEOUT,
        pool_timeout=TELEGRAM_POOL_TIMEOUT,
    )
    get_updates_request = HTTPXRequest(
        connection_pool_size=TELEGRAM_GET_UPDATES_POOL_SIZE,
        connect_timeout=TELEGRAM_CONNECT_TIMEOUT,
        read_timeout=TELEGRAM_GET_UPDATES_READ_TIMEOUT,
        write_timeout=TELEGRAM_WRITE_TIMEOUT,
        pool_timeout=TELEGRAM_POOL_TIMEOUT,
    )
    app = (
        ApplicationBuilder()
        .token(settings.bot_token)
        .request(api_request)
        .get_updates_request(get_updates_request)
        .concurrent_updates(CONCURRENT_UPDATES_WORKER_LIMIT)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    # Expose health server/state & settings BEFORE Telegram bootstrap so the health HTTP server
    # starts immediately and reports bot_polling=false while Telegram connects.
    app.bot_data["settings"] = settings
    app.bot_data["health_state"] = health_state
    app.bot_data["health_server"] = health_server
    app.bot_data["_cleanup_pre_init_resources"] = _cleanup_pre_init_resources

    register_start_handlers(app)
    register_browse_handlers(app)
    register_settings_handlers(app)
    register_admin_handlers(app)
    register_advisor_handlers(app)
    register_fallback_handler(app)
    app.add_error_handler(handle_global_error)
    return app


async def _sleep_or_stop(stop_event: asyncio.Event, delay_seconds: float) -> bool:
    """Sleep up to delay_seconds; returns True if stop_event was set (graceful shutdown)."""
    if stop_event.is_set():
        return True
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=max(0.0, float(delay_seconds)))
        return True
    except asyncio.TimeoutError:
        return stop_event.is_set()


async def _teardown_failed_bootstrap_app(app: Any) -> None:
    """Close all resources on a failed bootstrap Application so retries never reuse poisoned HTTP pools."""
    if app is None:
        return
    updater = getattr(app, "updater", None)
    if updater is not None and getattr(updater, "running", False):
        try:
            await updater.stop()
        except Exception:  # noqa: BLE001
            pass
    if getattr(app, "running", False) and hasattr(app, "stop"):
        try:
            await app.stop()
        except Exception:  # noqa: BLE001
            pass
    if hasattr(app, "shutdown"):
        try:
            await app.shutdown()
        except Exception:  # noqa: BLE001
            pass
    bot_obj = getattr(app, "bot", None)
    if bot_obj is not None and hasattr(bot_obj, "shutdown"):
        try:
            await bot_obj.shutdown()
        except Exception:  # noqa: BLE001
            pass
    bot_data = getattr(app, "bot_data", None)
    if isinstance(bot_data, dict):
        cleanup_fn = bot_data.get("_cleanup_pre_init_resources")
        if callable(cleanup_fn):
            try:
                await cleanup_fn()
            except Exception:  # noqa: BLE001
                pass


async def run_application_resilient(
    app_or_factory: Any,
    *,
    health_state: HealthState | None = None,
    health_server: HealthServer | None = None,
    stop_event: asyncio.Event | None = None,
    install_signal_handlers: bool = True,
    drop_pending_updates: bool = False,
    backoff_fn: Callable[[int], float] | None = None,
    clock: Callable[[], float] = time.monotonic,
    prolonged_threshold_seconds: float = TELEGRAM_BOOTSTRAP_PROLONGED_FAILURE_SECONDS,
) -> dict[str, Any]:
    """Strict startup order: HealthServer -> Telegram initialize/polling (fresh client per retry) -> DB/checkers/schedulers.

    - Nothing DB/session/single-screen runs before Telegram connects.
    - When app_or_factory is a callable factory, each retry builds a brand-new Application/Bot/HTTPXRequest
      and tears down the failed one so no poisoned connection pool or partial-init state is ever reused.
    - Never exits on transient Telegram TimedOut/NetworkError; supports immediate graceful shutdown during
      retry sleep; logs HTTP status + elapsed per attempt (no token/URL); writes error_log + owner alert
      after >5 min prolonged delay.
    """
    stop_ev = stop_event or asyncio.Event()
    calc_backoff = backoff_fn or compute_bootstrap_backoff
    is_factory = callable(app_or_factory)

    active_app: Any | None = None if is_factory else app_or_factory
    if active_app is not None:
        init_bd = getattr(active_app, "bot_data", None)
        if isinstance(init_bd, dict):
            health_state = health_state or init_bd.get("health_state")
            health_server = health_server or init_bd.get("health_server")

    def _get_secrets(app_obj: Any | None) -> list[str]:
        bd = getattr(app_obj, "bot_data", None) if app_obj is not None else None
        st = bd.get("settings") if isinstance(bd, dict) else None
        if st is not None and hasattr(st, "secrets_for_redaction"):
            return list(st.secrets_for_redaction())
        return []

    installed_signals: list[signal.Signals] = []
    if install_signal_handlers:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_ev.set)
                installed_signals.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass

    stats: dict[str, Any] = {
        "bootstrap_attempts": 0,
        "initialize_attempts": 0,
        "polling_attempts": 0,
        "fresh_clients_built": 0,
        "connected": False,
        "prolonged_failure_triggered": False,
        "owner_alert_sent": False,
        "shutdown_during_retry": False,
    }
    post_init_ran = False
    app_started = False
    polling_started = False
    health_bind_error: Exception | None = None

    # 1. Start lightweight HTTP health server FIRST (before ANY Telegram or DB call)
    #    so Render sees the bound port immediately with bot_polling=false until connected.
    if health_state is not None:
        health_state.set_bot_polling(False)
    if health_server is not None and not getattr(health_server, "is_running", False):
        try:
            await health_server.start()
        except Exception as bind_exc:  # noqa: BLE001
            health_bind_error = bind_exc
            logger.critical(
                "Health HTTP server failed to bind on 0.0.0.0:%s: %s",
                getattr(health_server, "port", "?"),
                _safe_bootstrap_error_summary(bind_exc, secrets=_get_secrets(active_app)),
            )

    bootstrap_started_at = float(clock())
    prolonged_failure_elapsed = 0.0
    prolonged_last_error = ""
    total_retry_failures = 0

    last_conflict_log_at = -1000.0

    def _is_getupdates_conflict(exc: BaseException) -> bool:
        return isinstance(exc, Conflict) or "terminated by other getupdates request" in str(exc).lower()

    def _polling_error_callback(exc: TelegramError) -> None:
        nonlocal last_conflict_log_at
        if _is_getupdates_conflict(exc):
            now_m = float(clock())
            if (now_m - last_conflict_log_at) >= 30.0:
                last_conflict_log_at = now_m
                logger.info(
                    "Telegram getUpdates Conflict during deploy overlap (auto-backing off cleanly until old instance exits)"
                )
            return
        status_code = _extract_http_status(exc)
        logger.warning(
            "Telegram updater polling error (auto-recovering; http_status=%s): %s",
            status_code if status_code is not None else "none",
            _safe_bootstrap_error_summary(exc, secrets=_get_secrets(active_app)),
        )

    try:
        # 2. Telegram initialize + start_polling retry loop (fresh client on every retry!)
        attempt = 0
        while not stop_ev.is_set():
            attempt += 1
            stats["bootstrap_attempts"] = attempt
            if is_factory:
                active_app = app_or_factory()
                stats["fresh_clients_built"] += 1
                bd_new = getattr(active_app, "bot_data", None)
                if isinstance(bd_new, dict):
                    if health_state is None:
                        health_state = bd_new.get("health_state")
                    if health_server is None:
                        health_server = bd_new.get("health_server")
                        if health_server is not None and not getattr(health_server, "is_running", False):
                            try:
                                await health_server.start()
                            except Exception as bind_exc:  # noqa: BLE001
                                health_bind_error = bind_exc
                    if health_bind_error is not None:
                        bd_new["health_bind_error"] = health_bind_error
            elif health_bind_error is not None:
                bd_cur = getattr(active_app, "bot_data", None)
                if isinstance(bd_cur, dict):
                    bd_cur["health_bind_error"] = health_bind_error

            secrets = _get_secrets(active_app)
            attempt_started_at = float(clock())
            stage = "initialize"
            try:
                stats["initialize_attempts"] += 1
                await active_app.initialize()

                updater = getattr(active_app, "updater", None)
                if updater is not None:
                    stage = "start_polling"
                    stats["polling_attempts"] += 1
                    await updater.start_polling(
                        drop_pending_updates=drop_pending_updates,
                        bootstrap_retries=0,
                        error_callback=_polling_error_callback,
                    )
                    polling_started = True

                attempt_elapsed_s = max(0.0, float(clock()) - attempt_started_at)
                logger.info(
                    "Telegram bootstrap connected on attempt #%d (attempt_elapsed=%.2fs, total_elapsed=%.2fs)",
                    attempt,
                    attempt_elapsed_s,
                    max(0.0, float(clock()) - bootstrap_started_at),
                )
                break
            except InvalidToken as auth_exc:
                attempt_elapsed_s = max(0.0, float(clock()) - attempt_started_at)
                status_code = _extract_http_status(auth_exc)
                logger.critical(
                    "Telegram bootstrap %s failed with InvalidToken (http_status=%s, attempt_elapsed=%.2fs): %s",
                    stage,
                    status_code if status_code is not None else "401",
                    attempt_elapsed_s,
                    _safe_bootstrap_error_summary(auth_exc, secrets=secrets),
                )
                raise
            except _TRANSIENT_TELEGRAM_ERRORS as exc:
                total_retry_failures += 1
                now_t = float(clock())
                attempt_elapsed_s = max(0.0, now_t - attempt_started_at)
                total_elapsed_s = max(0.0, now_t - bootstrap_started_at)
                status_code = _extract_http_status(exc)
                err_summary = _safe_bootstrap_error_summary(exc, secrets=secrets)
                delay_s = float(calc_backoff(attempt))
                if isinstance(exc, RetryAfter):
                    ra = getattr(exc, "retry_after", 0)
                    ra_s = ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra or 0)
                    delay_s = min(max(delay_s, ra_s), 300.0)

                if _is_getupdates_conflict(exc):
                    if backoff_fn is None:
                        delay_s = min(max(delay_s, 3.0), 15.0)
                    now_m = float(clock())
                    if (now_m - last_conflict_log_at) >= 30.0:
                        last_conflict_log_at = now_m
                        logger.info(
                            "Telegram bootstrap %s waiting cleanly for deploy overlap Conflict to clear (attempt #%d, retry in %.1fs)",
                            stage,
                            attempt,
                            delay_s,
                        )
                else:
                    logger.warning(
                        "Telegram bootstrap %s attempt #%d failed (error=%s, http_status=%s, attempt_elapsed=%.2fs, total_elapsed=%.1fs); %sretrying in %.1fs",
                        stage,
                        attempt,
                        err_summary,
                        status_code if status_code is not None else "none",
                        attempt_elapsed_s,
                        total_elapsed_s,
                        "closing client and " if is_factory else "",
                        delay_s,
                    )

                if total_elapsed_s >= prolonged_threshold_seconds:
                    prolonged_failure_elapsed = total_elapsed_s
                    prolonged_last_error = err_summary
                    if not stats["prolonged_failure_triggered"]:
                        stats["prolonged_failure_triggered"] = True
                        logger.error(
                            "Telegram bootstrap prolonged failure (>%ds): stage=%s attempts=%d http_status=%s total_elapsed=%.1fs last_error=%s",
                            int(prolonged_threshold_seconds),
                            stage,
                            total_retry_failures,
                            status_code if status_code is not None else "none",
                            total_elapsed_s,
                            err_summary,
                        )

                # Always close failed attempt's httpx pools & state before sleeping/rebuilding!
                polling_started = False
                if is_factory:
                    await _teardown_failed_bootstrap_app(active_app)
                    active_app = None
                else:
                    # Single-app mode (unit tests): stop updater if half-started and shut down bot httpx clients
                    upd_cur = getattr(active_app, "updater", None)
                    if upd_cur is not None and getattr(upd_cur, "running", False):
                        try:
                            await upd_cur.stop()
                        except Exception:  # noqa: BLE001
                            pass
                    bot_cur = getattr(active_app, "bot", None)
                    if bot_cur is not None and hasattr(bot_cur, "shutdown"):
                        try:
                            await bot_cur.shutdown()
                        except Exception:  # noqa: BLE001
                            pass

                if await _sleep_or_stop(stop_ev, delay_s):
                    stats["shutdown_during_retry"] = True
                    logger.info(
                        "Graceful shutdown requested during Telegram %s retry sleep (attempt #%d)",
                        stage,
                        attempt,
                    )
                    return stats
        else:
            stats["shutdown_during_retry"] = True
            return stats

        # 3. ONLY AFTER Telegram initialize + polling are connected: run post_init (DB, checkers, schedulers)
        post_init_fn = getattr(active_app, "post_init", None)
        if post_init_fn is not None:
            await post_init_fn(active_app)
            post_init_ran = True

        # 4. Start Application update dispatch loop now that DB & bot_data are fully initialized
        await active_app.start()
        app_started = True

        # 5. Mark healthy & polling=True; emit prolonged-failure error_log + owner alert if applicable
        stats["connected"] = True
        updater = getattr(active_app, "updater", None)
        if health_state is not None:
            if updater is not None:
                health_state.set_polling_probe(lambda: bool(updater.running))
            health_state.set_bot_polling(True)

        bot_data = getattr(active_app, "bot_data", None)
        if not isinstance(bot_data, dict):
            bot_data = {}
        if stats["prolonged_failure_triggered"]:
            total_elapsed = max(prolonged_failure_elapsed, max(0.0, float(clock()) - bootstrap_started_at))
            err_log = bot_data.get("error_log")
            if err_log is not None:
                try:
                    await err_log.log(
                        severity="ERROR",
                        component="telegram",
                        error_type="TelegramBootstrapTimeout",
                        message=(
                            f"Telegram bootstrap delayed for {int(total_elapsed)}s "
                            f"across {total_retry_failures} attempt(s); last error: {prolonged_last_error}"
                        ),
                        retry_count=total_retry_failures,
                        bot_action="recovered after rebuilding fresh Telegram client with backoff (cap 120s)",
                    )
                except Exception as log_exc:  # noqa: BLE001
                    logger.debug("Could not persist TelegramBootstrapTimeout to error_log: %s", type(log_exc).__name__)
            settings_obj = bot_data.get("settings")
            owner_id = (
                getattr(settings_obj, "owner_telegram_id", None)
                if settings_obj is not None
                else bot_data.get("owner_telegram_id")
            )
            bot_obj = getattr(active_app, "bot", None)
            if owner_id and bot_obj is not None and hasattr(bot_obj, "send_message"):
                from html import escape as _html_escape

                safe_last_err = _html_escape(prolonged_last_error or "TimedOut")
                alert_text = (
                    f"⚠️ <b>Telegram Bootstrap Recovered (v{BOT_VERSION})</b>\n"
                    f"Initial connection to Telegram was delayed for <b>{int(total_elapsed)}s</b> "
                    f"({total_retry_failures} retry attempt(s); last error: <code>{safe_last_err}</code>).\n"
                    f"Polling is now live and healthy."
                )
                try:
                    sent_rec = await bot_obj.send_message(
                        chat_id=int(owner_id),
                        text=alert_text,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )
                    from bot.ui import mark_protected_notification_message

                    mark_protected_notification_message(int(owner_id), sent_rec)
                    stats["owner_alert_sent"] = True
                except Exception as alert_exc:  # noqa: BLE001
                    logger.warning(
                        "Failed sending Telegram bootstrap recovery owner alert: %s",
                        type(alert_exc).__name__,
                    )

        # 6. Keep running until SIGINT/SIGTERM or stop_event is set
        await stop_ev.wait()
        return stats
    finally:
        if health_state is not None:
            health_state.set_polling_probe(None)
            health_state.set_bot_polling(False)

        if active_app is not None:
            updater = getattr(active_app, "updater", None)
            if polling_started and updater is not None and getattr(updater, "running", False):
                try:
                    await updater.stop()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Error stopping Telegram updater: %s", type(exc).__name__)

            if app_started and getattr(active_app, "running", False):
                try:
                    await active_app.stop()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Error stopping Telegram application: %s", type(exc).__name__)

            post_shutdown_fn = getattr(active_app, "post_shutdown", None)
            if post_init_ran and post_shutdown_fn is not None:
                try:
                    await post_shutdown_fn(active_app)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Error running post_shutdown: %s", type(exc).__name__)
            elif not post_init_ran:
                bd_fin = getattr(active_app, "bot_data", None)
                if isinstance(bd_fin, dict) and callable(bd_fin.get("_cleanup_pre_init_resources")):
                    try:
                        await bd_fin["_cleanup_pre_init_resources"]()
                    except Exception:  # noqa: BLE001
                        pass

            if hasattr(active_app, "shutdown"):
                try:
                    await active_app.shutdown()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Error shutting down Telegram application: %s", type(exc).__name__)

            bot_obj = getattr(active_app, "bot", None)
            if bot_obj is not None and hasattr(bot_obj, "shutdown"):
                try:
                    await bot_obj.shutdown()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Bot request shutdown note: %s", type(exc).__name__)

        if health_server is not None and getattr(health_server, "is_running", False):
            try:
                await health_server.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Error stopping health server: %s", type(exc).__name__)

        if installed_signals:
            loop = asyncio.get_running_loop()
            for sig in installed_signals:
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass


def main() -> None:
    settings = load_settings()
    configure_logging(
        level=settings.log_level,
        secrets=settings.secrets_for_redaction(),
    )
    shared_health_state = HealthState(active_checkers={"announcements", "booster", "leaderboard", "onchain"})
    shared_health_server = HealthServer(shared_health_state, host="0.0.0.0", port=get_health_port())

    def _app_factory() -> Application:
        return build_application(
            settings,
            health_state=shared_health_state,
            health_server=shared_health_server,
        )

    try:
        asyncio.run(
            run_application_resilient(
                _app_factory,
                health_state=shared_health_state,
                health_server=shared_health_server,
                drop_pending_updates=False,
            )
        )
    except KeyboardInterrupt:
        logger.info("Worker interrupted; exited cleanly")


if __name__ == "__main__":
    main()
