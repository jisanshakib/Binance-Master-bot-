"""Worker entrypoint: Telegram long polling, TTL cache, rate limiter, scanner, error logs, scheduler (§9, §10)."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram import Update
from telegram.ext import Application, ApplicationBuilder

from bot.cache import BotCache
from bot.checkers.announcements import AnnouncementChecker
from bot.checkers.http_client import OfficialBinanceClient
from bot.checkers.leaderboard import LeaderboardChecker
from bot.checkers.onchain import OnChainChecker, RpcPool
from bot.config import BOT_VERSION, Settings, configure_logging, load_settings
from bot.db import Database
from bot.formatting import format_utc_dhaka
from bot.handlers.admin import register_admin_handlers
from bot.handlers.browse import register_browse_handlers
from bot.handlers.settings import register_settings_handlers
from bot.handlers.start import register_fallback_handler, register_start_handlers
from bot.health import HealthServer, HealthState, get_health_port
from bot.i18n import normalize_lang, t
from bot.security import RateLimiter
from bot.services.error_log import ErrorLogService
from bot.services.events import EventService
from bot.services.explanation import EventExplanationService
from bot.services.gemini import GeminiAdvisor
from bot.services.notify import NotificationService
from bot.services.prices import TokenPriceService
from bot.services.scanner import FullScanService
from bot.services.translation import EventTranslationService

logger = logging.getLogger(__name__)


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

    if error_log is not None:
        await error_log.log(
            severity=sev,
            component=comp,
            error_type=err_type,
            message=err_msg,
            exc=err if isinstance(err, BaseException) else None,
            bot_action="caught globally, sent generic user message, kept worker running",
        )
    else:
        logger.exception("Unhandled Telegram update error: %s", err)

    # Show the affected user ONLY a generic friendly message in their language (no stack trace!)
    if isinstance(update, Update) and update.effective_user is not None:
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
                await update.effective_message.reply_text(friendly)
        except Exception as send_exc:  # noqa: BLE001
            logger.debug("Global error handler failed sending friendly reply: %s", type(send_exc).__name__)


def build_application(settings: Settings) -> Application:
    """Wire Telegram Application, DB pool, TTL cache, rate limiter, error log, checkers, scanner, scheduler."""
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
    health_state = HealthState(active_checkers={"announcements", "leaderboard", "onchain"})
    health_server = HealthServer(health_state, host="0.0.0.0", port=get_health_port())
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

    async def _bounded(coro_fn: Any) -> Any:
        async with checker_sem:
            return await coro_fn()

    async def _bounded_gemini(coro_fn: Any) -> Any:
        async with gemini_sem:
            return await coro_fn()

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
        # 1. Start lightweight HTTP health server FIRST so Render/cron checks work
        # even if DB or Telegram is temporarily degraded (§1, §4)
        health_bind_error: Exception | None = None
        try:
            await health_server.start()
        except Exception as exc:  # noqa: BLE001
            health_bind_error = exc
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
            logger.info("Connecting to Supabase PostgreSQL via %s", settings.safe_db_target())
            await db.open()
            await db.verify_connection_and_schema()
            await db.ensure_owner(settings.owner_telegram_id)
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
            health_state.set_database_status("error")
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
        notifier = NotificationService(
            db=db,
            bot=app.bot,
            cache=cache,
            error_log=error_log,
            owner_telegram_id=settings.owner_telegram_id,
            price_service=price_service,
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
        )
        onchain_checker = OnChainChecker(
            rpc_pool, db, cache=cache, error_log=error_log
        )

        # Only live-verified official sources run by default in production:
        # 1. Binance CMS Announcements API (Spot, Alpha Trading, Alpha Points, DeFi, Booster)
        # 2. Binance growth-paas Leaderboard API (Spot After-Top-1,000)
        # 3. Ethereum/BSC JSON-RPC On-Chain Mint Logs (DeFi vaults)
        # Unverified direct /alpha-trade/airdrop/list and /wallet-direct/*/campaign/list
        # currently return HTTP 404 live and are NOT polled to avoid noise & degraded health.
        checkers = {
            "announcements": ann_checker,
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

        app.bot_data["settings"] = settings
        app.bot_data["db"] = db
        app.bot_data["cache"] = cache
        app.bot_data["rate_limiter"] = rate_limiter
        app.bot_data["error_log"] = error_log
        app.bot_data["gemini"] = gemini
        app.bot_data["price_service"] = price_service
        app.bot_data["explanation_service"] = explanation_service
        app.bot_data["translation_service"] = translation_service
        app.bot_data["notifier"] = notifier
        app.bot_data["event_service"] = event_service
        app.bot_data["checkers"] = checkers
        app.bot_data["scanner"] = scanner
        app.bot_data["scheduler"] = scheduler
        app.bot_data["leaderboard_scheduler"] = leaderboard_scheduler

        async def log_heartbeat() -> None:
            last_check = await db.get_last_check_time()
            logger.info(
                "heartbeat ok, last check at %s | cache=%s",
                format_utc_dhaka(last_check) if last_check else "none yet",
                cache.stats(),
            )

        # Schedule background polling jobs for live-verified sources only (§1B, §9)
        # Staggered jitter prevents simultaneous 5-minute thundering-herd DB/network spikes
        scheduler.add_job(
            _bounded,
            "interval",
            args=[ann_checker.run_once],
            seconds=settings.announcement_poll_seconds,
            jitter=5,
            id="announcements",
            max_instances=1,
            coalesce=True,
        )
        # Independent 5-minute leaderboard probe on its OWN isolated scheduler
        # (never wrapped in checker_sem; coalesce=False; small misfire_grace_time=30s)
        leaderboard_scheduler.add_job(
            lb_checker.run_probe_cycle,
            "interval",
            seconds=settings.leaderboard_probe_seconds,
            id="leaderboard_probe",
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
        # Independent background token price refresh job (240s < 300s TTL so healthy cached
        # quotes stay continuously fresh for 5-min leaderboard notifications without blocking)
        scheduler.add_job(
            lb_checker.refresh_active_token_prices,
            "interval",
            seconds=240,
            jitter=10,
            id="price_refresh",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _bounded,
            "interval",
            args=[onchain_checker.run_once],
            seconds=settings.defi_onchain_poll_seconds,
            jitter=30,
            id="onchain",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            notifier.process_lifecycle_notifications,
            "interval",
            seconds=60,
            id="lifecycle",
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
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            error_log.prune_old_logs,
            "interval",
            hours=12,
            jitter=60,
            id="error_log_retention",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _prune_db_tables,
            "interval",
            hours=24,
            jitter=120,
            id="db_table_retention",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _bounded_gemini,
            "interval",
            args=[explanation_service.process_pending_and_backfill],
            seconds=300,
            jitter=20,
            id="join_guide_backfill",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            _bounded_gemini,
            "interval",
            args=[translation_service.process_pending_and_backfill],
            seconds=300,
            jitter=25,
            id="bn_translation_backfill",
            max_instances=1,
            coalesce=True,
        )
        scheduler.add_job(
            log_heartbeat,
            "interval",
            seconds=settings.heartbeat_seconds,
            jitter=10,
            id="heartbeat",
            max_instances=1,
            coalesce=True,
        )
        scheduler.start()
        leaderboard_scheduler.start()

        async def _staggered_startup(delay_seconds: float, fn: Any, *, gemini_job: bool = False) -> None:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            if gemini_job:
                await _bounded_gemini(fn)
            else:
                await _bounded(fn)

        async def _independent_lb_startup(delay_seconds: float) -> None:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)
            await lb_checker.run_startup_catchup_probe()

        # Warm token price cache immediately on boot (non-blocking) so startup catch-up
        # notifications already have a fresh cached price without waiting.
        app.bot_data["startup_price_warmup_task"] = _attach_task_logger(
            asyncio.create_task(lb_checker.refresh_active_token_prices()),
            "startup_price_warmup",
        )
        # Startup catch-up runs independently of checker_sem so changed snapshots notify immediately
        app.bot_data["startup_probe_task"] = _attach_task_logger(
            asyncio.create_task(_independent_lb_startup(1.5)),
            "startup_probe",
        )
        app.bot_data["startup_lifecycle_catchup_task"] = _attach_task_logger(
            asyncio.create_task(_staggered_startup(4.0, notifier.process_lifecycle_notifications)),
            "startup_lifecycle_catchup",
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
                    _staggered_startup(10.0, translation_service.process_pending_and_backfill, gemini_job=True)
                ),
                "startup_bn_translation_backfill",
            )
            app.bot_data["startup_guide_backfill_task"] = _attach_task_logger(
                asyncio.create_task(
                    _staggered_startup(20.0, explanation_service.process_pending_and_backfill, gemini_job=True)
                ),
                "startup_guide_backfill",
            )
        health_state.set_bot_polling(True)
        if getattr(app, "updater", None) is not None:
            health_state.set_polling_probe(
                lambda: bool(app.updater.running) if app.updater is not None else health_state.bot_polling
            )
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
            "startup_price_warmup_task",
            "startup_probe_task",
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
        if leaderboard_scheduler.running:
            leaderboard_scheduler.shutdown(wait=False)
        if scheduler.running:
            scheduler.shutdown(wait=False)
        try:
            await health_server.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Error stopping health server: %s", type(exc).__name__)
        error_log = app.bot_data.get("error_log")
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

    app = (
        ApplicationBuilder()
        .token(settings.bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    register_start_handlers(app)
    register_browse_handlers(app)
    register_settings_handlers(app)
    register_admin_handlers(app)
    register_fallback_handler(app)
    app.add_error_handler(handle_global_error)
    return app


def main() -> None:
    settings = load_settings()
    configure_logging(
        level=settings.log_level,
        secrets=settings.secrets_for_redaction(),
    )
    app = build_application(settings)
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
