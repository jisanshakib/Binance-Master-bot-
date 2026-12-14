"""Verification suite for v1.11.2:
1. PTB default HTTPXRequest wiring (no custom timeout overrides).
2. Fresh Application/Bot/HTTPXRequest client rebuilt on every bootstrap retry (old clients closed).
3. Strict startup order: HealthServer -> Telegram initialize/polling -> DB/checkers/schedulers (post_init) -> app.start().
4. HTTP status + elapsed logging per attempt (no token/URL), prolonged-failure error_log + owner alert, graceful shutdown.
5. SINGLE_SCREEN_ENABLED env kill-switch ON vs OFF.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from telegram.error import InvalidToken, NetworkError, TimedOut
from telegram.request import HTTPXRequest

from bot.cache import BotCache
from bot.config import (
    BOT_VERSION,
    Settings,
    TELEGRAM_BOOTSTRAP_BACKOFF_CAP_SECONDS,
    load_settings,
    parse_bool_env,
)
from bot.health import HealthServer, HealthState
from bot.main import (
    _extract_http_status,
    _safe_bootstrap_error_summary,
    build_application,
    compute_bootstrap_backoff,
    run_application_resilient,
)
from bot.services.error_log import ErrorLogService
from bot.ui import (
    is_single_screen_enabled,
    send_transient_screen,
    show_screen,
    track_extra_screen_message,
)
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase

REPO_ROOT = Path(__file__).resolve().parent.parent
OWNER_ID = 99001
FAKE_TOKEN = "123456789:AAFakeSecretTelegramToken_9876543210"
FAKE_DB_URL = (
    "postgresql://postgres.projref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
)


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
    def __init__(self, fail_exc: BaseException | None = None, trace: list[str] | None = None) -> None:
        self._fail_exc = fail_exc
        self._trace = trace
        self.calls = 0
        self.running = False
        self.stopped = False

    async def start_polling(self, **kwargs: Any) -> None:
        self.calls += 1
        if self._trace is not None:
            self._trace.append("telegram_start_polling")
        if self._fail_exc is not None:
            raise self._fail_exc
        self.running = True

    async def stop(self) -> None:
        self.running = False
        self.stopped = True


class _FakeApp:
    def __init__(
        self,
        *,
        instance_id: int = 1,
        init_exc: BaseException | None = None,
        polling_exc: BaseException | None = None,
        health_state: HealthState | None = None,
        health_server: HealthServer | None = None,
        error_log: ErrorLogService | None = None,
        bot: FakeBot | None = None,
        owner_id: int = OWNER_ID,
        trace: list[str] | None = None,
        on_init: Any | None = None,
    ) -> None:
        self.instance_id = instance_id
        self._init_exc = init_exc
        self._trace = trace
        self._on_init = on_init
        self.init_calls = 0
        self.running = False
        self.initialized = False
        self.shutdown_called = False
        self.bot_shutdown_called = False
        self.pre_init_cleanup_called = False
        self.post_init_called = False
        self.post_shutdown_called = False
        self.bot = bot or FakeBot()

        async def _bot_shutdown() -> None:
            self.bot_shutdown_called = True

        self.bot.shutdown = _bot_shutdown  # type: ignore[attr-defined]
        self.updater = _FakeUpdater(fail_exc=polling_exc, trace=trace)

        async def _cleanup_pre_init() -> None:
            self.pre_init_cleanup_called = True

        self.bot_data: dict[str, Any] = {
            "health_state": health_state,
            "health_server": health_server,
            "_cleanup_pre_init_resources": _cleanup_pre_init,
            "settings": SimpleNamespace(
                owner_telegram_id=owner_id,
                secrets_for_redaction=lambda: [FAKE_TOKEN],
            ),
        }
        self._error_log_to_attach = error_log

        async def _post_init(app: Any) -> None:
            self.post_init_called = True
            if self._trace is not None:
                self._trace.append("post_init_db_checkers")
            if self._error_log_to_attach is not None:
                app.bot_data["error_log"] = self._error_log_to_attach

        async def _post_shutdown(app: Any) -> None:
            self.post_shutdown_called = True

        self.post_init = _post_init
        self.post_shutdown = _post_shutdown

    async def initialize(self) -> None:
        self.init_calls += 1
        if self._trace is not None:
            self._trace.append("telegram_initialize")
        if self._on_init is not None:
            await self._on_init(self)
        if self._init_exc is not None:
            raise self._init_exc
        self.initialized = True

    async def start(self) -> None:
        if self._trace is not None:
            self._trace.append("app_start")
        self.running = True

    async def stop(self) -> None:
        self.running = False

    async def shutdown(self) -> None:
        self.shutdown_called = True
        self.initialized = False


# ---------------------------------------------------------------------------
# 1. PTB Default HTTPXRequest Wiring, Backoff Cap, HTTP Status Parsing & Version
# ---------------------------------------------------------------------------


def test_ptb_defaults_wiring_backoff_cap_http_status_and_version_1112() -> None:
    # Exact PTB defaults (no custom connect/read/write/pool overrides!)
    default_req = HTTPXRequest()
    settings = Settings(
        bot_token=FAKE_TOKEN,
        owner_telegram_id=OWNER_ID,
        database_url=FAKE_DB_URL,
    )
    app = build_application(settings)
    api_req = app.bot._request[0]
    upd_req = app.bot._request[1]
    assert api_req._client_kwargs["timeout"] == default_req._client_kwargs["timeout"]
    assert upd_req._client_kwargs["timeout"] == default_req._client_kwargs["timeout"]
    assert "health_server" in app.bot_data and "health_state" in app.bot_data
    assert app.bot_data["health_state"].bot_polling is False

    # Backoff schedule & hard 120s cap
    mid = lambda lo, hi: 1.0
    assert [compute_bootstrap_backoff(i, rng=mid) for i in range(1, 7)] == [5.0, 15.0, 30.0, 60.0, 120.0, 120.0]
    hi_rng = lambda lo, hi: hi
    for attempt in (1, 3, 5, 10, 50):
        assert 1.0 <= compute_bootstrap_backoff(attempt, rng=hi_rng) <= TELEGRAM_BOOTSTRAP_BACKOFF_CAP_SECONDS == 120.0

    # HTTP status extraction (502 Bad Gateway, httpx.HTTPStatusError, TimedOut -> None)
    assert _extract_http_status(NetworkError("Bad Gateway")) == 502
    assert _extract_http_status(NetworkError("503 Service Unavailable")) == 503
    req = httpx.Request("GET", "https://api.telegram.org/bot123/getMe")
    resp = httpx.Response(502, request=req)
    assert _extract_http_status(httpx.HTTPStatusError("Bad Gateway", request=req, response=resp)) == 502
    assert _extract_http_status(TimedOut("Timed out")) is None

    # Secret redaction removes token & URL
    leaked = InvalidToken(f"The token `{FAKE_TOKEN}` at https://api.telegram.org/bot{FAKE_TOKEN}/getMe failed")
    safe = _safe_bootstrap_error_summary(leaked, secrets=[FAKE_TOKEN])
    assert FAKE_TOKEN not in safe
    assert "api.telegram.org" not in safe

    # Version 1.11.2
    assert BOT_VERSION == "1.17.0"
    assert HealthState().build_payload()["version"] == "1.17.0"
    assert "Schema Version : 1.17.0" in (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")[:400]


# ---------------------------------------------------------------------------
# 2. Fresh Client on Every Retry + Strict Startup Order + Health Live + HTTP Logs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fresh_client_per_retry_strict_startup_order_health_live_and_http_status_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="bot.main")
    health_state = HealthState()
    health_server = HealthServer(health_state, host="127.0.0.1", port=0)
    stop_ev = asyncio.Event()
    trace: list[str] = []
    built_apps: list[_FakeApp] = []

    # Plan:
    # Attempt 1: initialize raises NetworkError("Bad Gateway") -> http_status=502 -> torn down!
    # Attempt 2: initialize raises TimedOut(...) -> http_status=none -> torn down!
    # Attempt 3: initialize succeeds, start_polling raises NetworkError("503 Service Unavailable") -> torn down!
    # Attempt 4: initialize + start_polling BOTH succeed -> ONLY THEN post_init (DB/checkers) -> app.start()!
    plans: list[tuple[BaseException | None, BaseException | None]] = [
        (NetworkError(f"Bad Gateway at https://api.telegram.org/bot{FAKE_TOKEN}/getMe"), None),
        (TimedOut("Timed out"), None),
        (None, NetworkError("503 Service Unavailable")),
        (None, None),
    ]

    async def _check_health_before_connect(app_obj: _FakeApp) -> None:
        assert health_server.is_running is True
        if "health_started" not in trace:
            trace.insert(0, "health_started")
        code, payload = await _http_get_healthz(health_server.bound_port)  # type: ignore[arg-type]
        assert code == 200
        assert payload["bot_polling"] is False
        assert payload["status"] == "degraded"
        # Nothing DB/post_init may have run yet!
        assert "post_init_db_checkers" not in trace

    def _app_factory() -> _FakeApp:
        idx = len(built_apps) + 1
        init_exc, poll_exc = plans[min(idx - 1, len(plans) - 1)]
        a = _FakeApp(
            instance_id=idx,
            init_exc=init_exc,
            polling_exc=poll_exc,
            health_state=health_state,
            health_server=health_server,
            trace=trace,
            on_init=_check_health_before_connect,
        )
        built_apps.append(a)
        return a

    async def _stop_after_connected() -> None:
        for _ in range(150):
            if built_apps and built_apps[-1].running and built_apps[-1].updater.running:
                code, payload = await _http_get_healthz(health_server.bound_port)  # type: ignore[arg-type]
                assert code == 200
                assert payload["bot_polling"] is True
                stop_ev.set()
                return
            await asyncio.sleep(0.01)
        stop_ev.set()

    stopper = asyncio.create_task(_stop_after_connected())
    stats = await run_application_resilient(
        _app_factory,
        health_state=health_state,
        health_server=health_server,
        stop_event=stop_ev,
        install_signal_handlers=False,
        backoff_fn=lambda _attempt: 0.01,
    )
    await stopper

    assert stats["connected"] is True
    assert stats["bootstrap_attempts"] == 4
    assert stats["fresh_clients_built"] == 4
    assert len(built_apps) == 4

    # Every failed attempt (#1, #2, #3) was completely torn down & never ran post_init!
    for failed_app in built_apps[:3]:
        assert failed_app.shutdown_called is True
        assert failed_app.bot_shutdown_called is True
        assert failed_app.pre_init_cleanup_called is True
        assert failed_app.post_init_called is False

    # Attempt #4 succeeded and ran post_init -> app.start() -> post_shutdown cleanly
    live_app = built_apps[3]
    assert live_app.post_init_called is True
    assert live_app.post_shutdown_called is True
    assert live_app.updater.stopped is True
    assert health_server.is_running is False

    # Strict startup order: health -> Telegram initialize -> Telegram start_polling -> post_init (DB) -> app.start()
    idx_health = trace.index("health_started")
    idx_post_init = trace.index("post_init_db_checkers")
    idx_app_start = trace.index("app_start")
    last_init_idx = len(trace) - 1 - trace[::-1].index("telegram_initialize")
    last_poll_idx = len(trace) - 1 - trace[::-1].index("telegram_start_polling")
    assert idx_health < last_init_idx < last_poll_idx < idx_post_init < idx_app_start

    # Logs include http_status & attempt_elapsed, ZERO bot token or raw URL!
    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "http_status=502" in joined
    assert "http_status=503" in joined
    assert "attempt_elapsed=" in joined
    assert FAKE_TOKEN not in joined
    assert "api.telegram.org" not in joined


# ---------------------------------------------------------------------------
# 3. SINGLE_SCREEN_ENABLED Env Kill-Switch (ON vs OFF)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_screen_enabled_kill_switch_on_and_off(monkeypatch: pytest.MonkeyPatch) -> None:
    assert parse_bool_env(None, default=True) is True
    assert parse_bool_env("true") is True
    assert parse_bool_env("false") is False
    assert parse_bool_env("0") is False
    assert parse_bool_env("OFF") is False

    # load_settings reads SINGLE_SCREEN_ENABLED env var
    monkeypatch.setenv("BOT_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER_ID))
    monkeypatch.setenv("DATABASE_URL", FAKE_DB_URL)
    monkeypatch.setenv("SINGLE_SCREEN_ENABLED", "false")
    s_off = load_settings(env_file=None)
    assert s_off.single_screen_enabled is False

    monkeypatch.setenv("SINGLE_SCREEN_ENABLED", "true")
    s_on = load_settings(env_file=None)
    assert s_on.single_screen_enabled is True

    # Kill-switch OFF: show_screen sends normally with ZERO delete, ZERO edit, ZERO screen_message_id tracking
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    uid = 51001
    await db.upsert_user(uid, "kill_user")
    await db.set_user_language(uid, "en")

    ctx_off = FakeContext(bot, {"db": db, "cache": cache, "settings": s_off})
    assert is_single_screen_enabled(ctx_off) is False

    m1 = await show_screen(
        FakeUpdate(uid, text="/start"),
        ctx_off,
        screen="main_menu",
        text="Screen 1",
        rows=[["A"]],
        button_map={"A": {"action": "main"}},
        lang="en",
    )
    m2 = await show_screen(
        FakeUpdate(uid, text="A"),
        ctx_off,
        screen="main_menu",
        text="Screen 2",
        rows=[["A"]],
        button_map={"A": {"action": "main"}},
        lang="en",
        prefer_edit=True,
    )
    m3 = await send_transient_screen(FakeUpdate(uid, text="progress"), ctx_off, "Working...")
    await track_extra_screen_message(ctx_off, uid, m3)

    assert m1.message_id != m2.message_id
    assert bot.deleted_messages == []
    assert bot.edited_messages == []
    sess_off = await db.get_user_session(uid)
    assert sess_off is not None
    assert sess_off.get("screen_message_id") is None
    assert "_screen_msg_id" not in (sess_off.get("state_json") or {})
    assert "_extra_screen_msgs" not in (sess_off.get("state_json") or {})

    # Kill-switch ON: single-screen replace/delete resumes immediately!
    ctx_on = FakeContext(bot, {"db": db, "cache": BotCache(), "settings": s_on})
    assert is_single_screen_enabled(ctx_on) is True
    m4 = await show_screen(
        FakeUpdate(uid, text="/start"),
        ctx_on,
        screen="main_menu",
        text="Screen 4",
        rows=[["A"]],
        button_map={"A": {"action": "main"}},
        lang="en",
    )
    m5 = await show_screen(
        FakeUpdate(uid, text="B"),
        ctx_on,
        screen="settings",
        text="Screen 5",
        rows=[["B"]],
        button_map={"B": {"action": "main"}},
        lang="en",
    )
    assert (uid, m4.message_id) in bot.deleted_messages
    sess_on = await db.get_user_session(uid)
    assert sess_on is not None and sess_on["screen_message_id"] == m5.message_id


# ---------------------------------------------------------------------------
# 4. Prolonged Failure (>5 min) Error Log + Owner Alert + Graceful Shutdown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prolonged_failure_owner_alert_and_graceful_shutdown_during_sleep() -> None:
    db = InMemoryDatabase()
    bot = FakeBot()
    err_log = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID, secrets=[FAKE_TOKEN])
    health_state = HealthState()
    health_server = HealthServer(health_state, host="127.0.0.1", port=0)
    stop_ev = asyncio.Event()

    # Clock crosses >300s on attempt 2
    clock_vals = iter([0.0, 0.0, 5.0, 310.0, 315.0, 320.0, 325.0, 330.0])
    last_t = 330.0

    def _fake_clock() -> float:
        nonlocal last_t
        try:
            last_t = next(clock_vals)
        except StopIteration:
            pass
        return last_t

    attempt_excs: list[BaseException | None] = [
        NetworkError("Bad Gateway"),
        TimedOut("Timed out"),
        None,
    ]
    made: list[_FakeApp] = []

    def _factory() -> _FakeApp:
        exc = attempt_excs[min(len(made), len(attempt_excs) - 1)]
        a = _FakeApp(
            instance_id=len(made) + 1,
            init_exc=exc,
            health_state=health_state,
            health_server=health_server,
            error_log=err_log,
            bot=bot,
            owner_id=OWNER_ID,
        )
        made.append(a)
        return a

    async def _stop_when_ready() -> None:
        for _ in range(150):
            if made and made[-1].updater.running and bot.sent_messages:
                stop_ev.set()
                return
            await asyncio.sleep(0.01)
        stop_ev.set()

    stopper = asyncio.create_task(_stop_when_ready())
    stats = await run_application_resilient(
        _factory,
        health_state=health_state,
        health_server=health_server,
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
    assert any(
        r["component"] == "telegram" and r["error_type"] == "TelegramBootstrapTimeout"
        for r in db.store.error_logs
    )
    assert any(m["chat_id"] == OWNER_ID and "Bootstrap Recovered" in m["text"] for m in bot.sent_messages)

    # Graceful shutdown during long 120s retry sleep exits immediately & tears down client + health server
    hs2 = HealthState()
    srv2 = HealthServer(hs2, host="127.0.0.1", port=0)
    stop2 = asyncio.Event()
    built2: list[_FakeApp] = []

    def _always_fail_factory() -> _FakeApp:
        a = _FakeApp(init_exc=NetworkError("Bad Gateway"), health_state=hs2, health_server=srv2)
        built2.append(a)
        return a

    async def _stop_soon() -> None:
        await asyncio.sleep(0.08)
        assert srv2.is_running is True
        stop2.set()

    t0 = asyncio.get_running_loop().time()
    t_stop = asyncio.create_task(_stop_soon())
    st2 = await run_application_resilient(
        _always_fail_factory,
        health_state=hs2,
        health_server=srv2,
        stop_event=stop2,
        install_signal_handlers=False,
        backoff_fn=lambda _a: 120.0,
    )
    await t_stop
    assert (asyncio.get_running_loop().time() - t0) < 1.0
    assert st2["shutdown_during_retry"] is True
    assert built2[0].bot_shutdown_called is True
    assert built2[0].pre_init_cleanup_called is True
    assert srv2.is_running is False
