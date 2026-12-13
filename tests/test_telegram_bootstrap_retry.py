"""Verification suite for v1.11.1: Telegram bootstrap timeout resilience, early health server,
exponential backoff + jitter cap, prolonged-failure error log + owner alert, and graceful shutdown.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telegram.error import InvalidToken, NetworkError, TimedOut

from bot.config import (
    BOT_VERSION,
    Settings,
    TELEGRAM_BOOTSTRAP_BACKOFF_CAP_SECONDS,
    TELEGRAM_CONNECT_TIMEOUT_SECONDS,
    TELEGRAM_GET_UPDATES_CONNECT_TIMEOUT_SECONDS,
    TELEGRAM_GET_UPDATES_POOL_TIMEOUT_SECONDS,
    TELEGRAM_GET_UPDATES_READ_TIMEOUT_SECONDS,
    TELEGRAM_GET_UPDATES_WRITE_TIMEOUT_SECONDS,
    TELEGRAM_MEDIA_WRITE_TIMEOUT_SECONDS,
    TELEGRAM_POOL_TIMEOUT_SECONDS,
    TELEGRAM_READ_TIMEOUT_SECONDS,
    TELEGRAM_WRITE_TIMEOUT_SECONDS,
)
from bot.health import HealthServer, HealthState
from bot.main import (
    _safe_bootstrap_error_summary,
    build_application,
    build_telegram_get_updates_request,
    build_telegram_request,
    compute_bootstrap_backoff,
    run_application_resilient,
)
from bot.services.error_log import ErrorLogService
from tests.conftest import FakeBot, InMemoryDatabase

REPO_ROOT = Path(__file__).resolve().parent.parent
OWNER_ID = 99001
FAKE_TOKEN = "123456789:AAFakeSecretTelegramToken_9876543210"


async def _http_get_healthz(port: int) -> tuple[int, dict[str, Any]]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(), timeout=3.0)
    finally:
        writer.close()
        await writer.wait_closed()
    head, _, body = raw.partition(b"\r\n\r\n")
    status_code = int(head.split(b" ", 2)[1])
    return status_code, json.loads(body.decode("utf-8"))


class _FakeUpdater:
    def __init__(self, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.calls = 0
        self.running = False
        self.stopped = False

    async def start_polling(self, **kwargs: Any) -> None:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise NetworkError("Transient polling handshake reset")
        self.running = True

    async def stop(self) -> None:
        self.running = False
        self.stopped = True


class _FakeApp:
    def __init__(
        self,
        *,
        init_failures: list[BaseException] | None = None,
        polling_fail_times: int = 0,
        health_state: HealthState | None = None,
        health_server: HealthServer | None = None,
        error_log: ErrorLogService | None = None,
        bot: FakeBot | None = None,
        owner_id: int = OWNER_ID,
        on_init_attempt: Any | None = None,
    ) -> None:
        self._init_failures = list(init_failures or [])
        self._on_init_attempt = on_init_attempt
        self.init_calls = 0
        self.running = False
        self.initialized = False
        self.shutdown_called = False
        self.bot_shutdown_called = False
        self.post_init_called = False
        self.post_shutdown_called = False
        self.bot = bot or FakeBot()

        async def _bot_shutdown() -> None:
            self.bot_shutdown_called = True

        self.bot.shutdown = _bot_shutdown  # type: ignore[attr-defined]
        self.updater = _FakeUpdater(fail_times=polling_fail_times)
        self.bot_data: dict[str, Any] = {
            "health_state": health_state,
            "health_server": health_server,
            "settings": SimpleNamespace(
                owner_telegram_id=owner_id,
                secrets_for_redaction=lambda: [FAKE_TOKEN],
            ),
        }
        self._error_log_to_attach = error_log

        async def _post_init(app: Any) -> None:
            self.post_init_called = True
            if self._error_log_to_attach is not None:
                app.bot_data["error_log"] = self._error_log_to_attach

        async def _post_shutdown(app: Any) -> None:
            self.post_shutdown_called = True

        self.post_init = _post_init
        self.post_shutdown = _post_shutdown

    async def initialize(self) -> None:
        self.init_calls += 1
        if self._on_init_attempt is not None:
            await self._on_init_attempt(self.init_calls)
        if self._init_failures:
            raise self._init_failures.pop(0)
        self.initialized = True

    async def start(self) -> None:
        self.running = True

    async def stop(self) -> None:
        self.running = False

    async def shutdown(self) -> None:
        self.shutdown_called = True
        self.initialized = False


# ---------------------------------------------------------------------------
# 1. Backoff Progression, Jitter & Hard 120s Cap + HTTPXRequest Timeouts
# ---------------------------------------------------------------------------


def test_backoff_schedule_jitter_cap_httpx_timeouts_and_secret_redaction() -> None:
    # Deterministic mid-jitter (factor=1.0) matches exact schedule: 5, 15, 30, 60, 120, 120...
    mid = lambda lo, hi: 1.0
    assert [compute_bootstrap_backoff(i, rng=mid) for i in range(1, 8)] == [
        5.0,
        15.0,
        30.0,
        60.0,
        120.0,
        120.0,
        120.0,
    ]
    # Max jitter (factor=1.2) is strictly capped at <= 120.0s!
    hi_rng = lambda lo, hi: hi
    for attempt in (1, 2, 3, 4, 5, 10, 50):
        val = compute_bootstrap_backoff(attempt, rng=hi_rng)
        assert 1.0 <= val <= TELEGRAM_BOOTSTRAP_BACKOFF_CAP_SECONDS == 120.0
    # Min jitter (factor=0.8) stays within -20%
    lo_rng = lambda lo, hi: lo
    assert compute_bootstrap_backoff(1, rng=lo_rng) == pytest.approx(4.0)
    assert compute_bootstrap_backoff(5, rng=lo_rng) == pytest.approx(96.0)

    # Secret-free error formatting strips bot token and raw URLs
    leaked = InvalidToken(f"The token `{FAKE_TOKEN}` at https://api.telegram.org/bot{FAKE_TOKEN}/getMe failed")
    safe = _safe_bootstrap_error_summary(leaked, secrets=[FAKE_TOKEN])
    assert FAKE_TOKEN not in safe
    assert "api.telegram.org" not in safe
    assert "InvalidToken" in safe

    # HTTPXRequest config uses increased Render-safe timeouts (and build_application wires them)
    req = build_telegram_request()
    upd_req = build_telegram_get_updates_request()
    assert req._client_kwargs["timeout"].connect == TELEGRAM_CONNECT_TIMEOUT_SECONDS == 15.0
    assert req._client_kwargs["timeout"].read == TELEGRAM_READ_TIMEOUT_SECONDS == 30.0
    assert req._client_kwargs["timeout"].write == TELEGRAM_WRITE_TIMEOUT_SECONDS == 20.0
    assert req._client_kwargs["timeout"].pool == TELEGRAM_POOL_TIMEOUT_SECONDS == 10.0
    assert req._media_write_timeout == TELEGRAM_MEDIA_WRITE_TIMEOUT_SECONDS == 30.0
    assert upd_req._client_kwargs["timeout"].connect == TELEGRAM_GET_UPDATES_CONNECT_TIMEOUT_SECONDS == 15.0
    assert upd_req._client_kwargs["timeout"].read == TELEGRAM_GET_UPDATES_READ_TIMEOUT_SECONDS == 35.0
    assert upd_req._client_kwargs["timeout"].write == TELEGRAM_GET_UPDATES_WRITE_TIMEOUT_SECONDS == 15.0
    assert upd_req._client_kwargs["timeout"].pool == TELEGRAM_GET_UPDATES_POOL_TIMEOUT_SECONDS == 10.0

    settings = Settings(
        bot_token=FAKE_TOKEN,
        owner_telegram_id=OWNER_ID,
        database_url="postgresql://postgres.projref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
    )
    app = build_application(settings)
    assert "health_server" in app.bot_data and "health_state" in app.bot_data
    assert app.bot_data["health_state"].bot_polling is False

    # Version 1.11.1 check
    assert BOT_VERSION == "1.11.1"
    assert HealthState().build_payload()["version"] == "1.11.1"
    assert "Schema Version : 1.11.1" in (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")[:400]


# ---------------------------------------------------------------------------
# 2. Bootstrap Timeout x3 Then Success + Health Server Live During Retries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_timeout_x3_then_success_with_health_server_live_during_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="bot.main")
    health_state = HealthState()
    health_server = HealthServer(health_state, host="127.0.0.1", port=0)
    stop_ev = asyncio.Event()
    observed_health_during_retry: list[dict[str, Any]] = []

    async def _probe_health_on_attempt(attempt_no: int) -> None:
        # Health server MUST ALREADY be running & serving /healthz with bot_polling=False!
        assert health_server.is_running is True
        assert health_server.bound_port is not None
        code, payload = await _http_get_healthz(health_server.bound_port)
        assert code == 200
        assert payload["bot_polling"] is False
        assert payload["status"] == "degraded"
        observed_health_during_retry.append(payload)

    app = _FakeApp(
        init_failures=[
            TimedOut(f"Timed out contacting https://api.telegram.org/bot{FAKE_TOKEN}/getMe"),
            NetworkError("Connection reset by peer"),
            TimedOut("Read timeout on getMe"),
        ],
        polling_fail_times=1,
        health_state=health_state,
        health_server=health_server,
        on_init_attempt=_probe_health_on_attempt,
    )

    async def _stop_after_connected() -> None:
        # Wait until polling is live, verify /healthz now reports bot_polling=True, then stop cleanly
        for _ in range(100):
            if app.updater.running:
                code, payload = await _http_get_healthz(health_server.bound_port)  # type: ignore[arg-type]
                assert code == 200
                assert payload["bot_polling"] is True
                stop_ev.set()
                return
            await asyncio.sleep(0.01)
        stop_ev.set()

    stopper = asyncio.create_task(_stop_after_connected())
    stats = await run_application_resilient(
        app,
        stop_event=stop_ev,
        install_signal_handlers=False,
        backoff_fn=lambda _attempt: 0.01,
    )
    await stopper

    assert stats["connected"] is True
    assert stats["initialize_attempts"] == 4  # 3 timeouts + 1 success
    assert stats["polling_attempts"] == 2  # 1 network error + 1 success
    assert len(observed_health_during_retry) == 4
    assert app.post_init_called is True
    assert app.post_shutdown_called is True
    assert app.updater.stopped is True
    assert health_server.is_running is False  # Cleanly stopped on exit

    # Verify every retry attempt was logged WITHOUT leaking bot token
    joined_logs = "\n".join(r.getMessage() for r in caplog.records)
    assert "attempt #1 failed" in joined_logs
    assert "attempt #2 failed" in joined_logs
    assert "attempt #3 failed" in joined_logs
    assert FAKE_TOKEN not in joined_logs


# ---------------------------------------------------------------------------
# 3. Prolonged Failure (>5 min) Writes Error Log & Alerts Owner Once Connected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prolonged_bootstrap_failure_logs_error_db_and_alerts_owner_once_connected() -> None:
    db = InMemoryDatabase()
    bot = FakeBot()
    err_log = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID, secrets=[FAKE_TOKEN])
    health_state = HealthState()
    health_server = HealthServer(health_state, host="127.0.0.1", port=0)
    stop_ev = asyncio.Event()

    # Simulated clock: starts at 0s, jumps to 120s, then 315s (>300s prolonged threshold!)
    clock_vals = iter([0.0, 120.0, 315.0, 340.0, 350.0, 360.0])
    last_t = 360.0

    def _fake_clock() -> float:
        nonlocal last_t
        try:
            last_t = next(clock_vals)
        except StopIteration:
            pass
        return last_t

    app = _FakeApp(
        init_failures=[
            TimedOut("Bootstrap getMe timeout 1"),
            TimedOut("Bootstrap getMe timeout 2"),
        ],
        health_state=health_state,
        health_server=health_server,
        error_log=err_log,
        bot=bot,
        owner_id=OWNER_ID,
    )

    async def _stop_when_ready() -> None:
        for _ in range(100):
            if app.updater.running and bot.sent_messages:
                stop_ev.set()
                return
            await asyncio.sleep(0.01)
        stop_ev.set()

    stopper = asyncio.create_task(_stop_when_ready())
    stats = await run_application_resilient(
        app,
        stop_event=stop_ev,
        install_signal_handlers=False,
        backoff_fn=lambda _attempt: 0.01,
        clock=_fake_clock,
        prolonged_threshold_seconds=300.0,
    )
    await stopper

    assert stats["connected"] is True
    assert stats["prolonged_failure_triggered"] is True
    assert stats["owner_alert_sent"] is True
    # Error-log entry persisted under component="telegram"
    assert any(
        r["component"] == "telegram" and r["error_type"] == "TelegramBootstrapTimeout"
        for r in db.store.error_logs
    )
    # Owner received recovery alert with no leaked secrets
    owner_alerts = [m for m in bot.sent_messages if m["chat_id"] == OWNER_ID]
    assert len(owner_alerts) == 1
    assert "Bootstrap Recovered" in owner_alerts[0]["text"]
    assert FAKE_TOKEN not in owner_alerts[0]["text"]


# ---------------------------------------------------------------------------
# 4. Graceful Shutdown During Long Retry Sleep + Fail-Fast on InvalidToken
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_graceful_shutdown_during_retry_sleep_and_invalid_token_fails_fast() -> None:
    health_state = HealthState()
    health_server = HealthServer(health_state, host="127.0.0.1", port=0)
    stop_ev = asyncio.Event()

    app = _FakeApp(
        init_failures=[TimedOut("Still unreachable"), TimedOut("Still unreachable")],
        health_state=health_state,
        health_server=health_server,
    )

    async def _trigger_shutdown_during_sleep() -> None:
        await asyncio.sleep(0.08)
        assert health_server.is_running is True
        assert health_state.build_payload()["bot_polling"] is False
        stop_ev.set()

    t0 = asyncio.get_running_loop().time()
    stopper = asyncio.create_task(_trigger_shutdown_during_sleep())
    stats = await run_application_resilient(
        app,
        stop_event=stop_ev,
        install_signal_handlers=False,
        backoff_fn=lambda _attempt: 120.0,  # Long 120s backoff sleep!
    )
    await stopper
    elapsed = asyncio.get_running_loop().time() - t0

    assert elapsed < 1.0  # Interrupted immediately, did NOT wait 120s!
    assert stats["connected"] is False
    assert stats["shutdown_during_retry"] is True
    assert stats["initialize_attempts"] == 1
    assert app.bot_shutdown_called is True
    assert health_server.is_running is False  # Health server stopped cleanly!

    # InvalidToken is non-transient and fails fast (no retry loop), still stopping health server
    hs2 = HealthState()
    srv2 = HealthServer(hs2, host="127.0.0.1", port=0)
    app_bad = _FakeApp(
        init_failures=[InvalidToken(f"The token `{FAKE_TOKEN}` was rejected")],
        health_state=hs2,
        health_server=srv2,
    )
    with pytest.raises(InvalidToken):
        await run_application_resilient(
            app_bad,
            stop_event=asyncio.Event(),
            install_signal_handlers=False,
            backoff_fn=lambda _attempt: 0.01,
        )
    assert app_bad.init_calls == 1
    assert srv2.is_running is False
