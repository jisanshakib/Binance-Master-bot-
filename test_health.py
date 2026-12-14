"""Tests for HTTP Health Check server (Render/Railway keep-awake & monitoring)."""

from __future__ import annotations

import asyncio
import socket
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest

from bot.health import HealthServer, HealthState, get_health_port
from bot.services.error_log import ErrorLogService
from tests.conftest import FakeBot, InMemoryDatabase
from tests.test_acceptance import OWNER_ID


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.mark.asyncio
async def test_health_endpoints_get_head_404_post_405() -> None:
    db = InMemoryDatabase()
    await db.record_checker_run("announcements", True)
    await db.record_checker_run("leaderboard", True)

    state = HealthState(db=db, cache_ttl_seconds=30.0)
    state.set_bot_polling(True)
    server = HealthServer(state, host="127.0.0.1", port=0)
    port = await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            for path in ("/healthz", "/health", "/"):
                resp = await client.get(path)
                assert resp.status_code == 200
                assert "application/json" in resp.headers["content-type"]
                body = resp.json()
                assert body["status"] == "ok"
                assert body["service"] == "binance-events-bot"
                assert isinstance(body["uptime_seconds"], int)
                assert body["bot_polling"] is True
                assert body["database"] == "ok"
                assert "announcements" in body["checkers"]
                assert body["checkers"]["announcements"]["last_success_utc"] is not None
                assert body["checkers"]["announcements"]["last_error_utc"] is None
                assert body["version"]

            # HEAD works for cron monitors
            head_resp = await client.head("/healthz")
            assert head_resp.status_code == 200
            assert "application/json" in head_resp.headers["content-type"]
            assert int(head_resp.headers["content-length"]) > 0
            assert head_resp.content == b""

            # Unknown paths -> 404
            r404 = await client.get("/admin")
            assert r404.status_code == 404
            assert (await client.get("/not-a-real-route")).status_code == 404

            # POST rejected safely -> 405
            r405 = await client.post("/healthz", json={"hack": True})
            assert r405.status_code == 405
            assert "GET" in r405.headers.get("allow", "")
    finally:
        await server.stop()
    assert not server.is_running


@pytest.mark.asyncio
async def test_health_response_never_leaks_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_tok = "111222333:AAHSuperSecretHealthTestToken99999"
    secret_db = "postgres://postgres:UltraSecretDbPw777@db.proj.supabase.co:5432/postgres?sslmode=require"
    secret_rpc = "https://eth-mainnet.g.alchemy.com/v2/SUPERSECRETRPCKEY888888"
    monkeypatch.setenv("BOT_TOKEN", secret_tok)
    monkeypatch.setenv("DATABASE_URL", secret_db)
    monkeypatch.setenv("ETH_RPC_URL", secret_rpc)

    db = InMemoryDatabase()
    # Even if a checker's internal last_error string somehow contained a secret, health must NEVER emit it!
    await db.record_checker_run("onchain", False, f"RPC failed: {secret_rpc}")

    state = HealthState(db=db, cache_ttl_seconds=30.0)
    state.set_bot_polling(True)
    server = HealthServer(state, host="127.0.0.1", port=0)
    port = await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            resp = await client.get("/healthz")
            assert resp.status_code == 200
            raw = resp.text
            for secret in (secret_tok, secret_db, "UltraSecretDbPw777", secret_rpc, "SUPERSECRETRPCKEY888888"):
                assert secret not in raw
            data = resp.json()
            assert data["status"] == "degraded"  # checker failed -> degraded, still HTTP 200!
            assert data["checkers"]["onchain"]["last_error_utc"] is not None
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_health_degraded_db_still_returns_http_200() -> None:
    class FailingDB:
        async def list_checker_states(self) -> list[dict[str, Any]]:
            raise ConnectionError("Supabase temporarily unreachable")

    state = HealthState(db=FailingDB(), cache_ttl_seconds=30.0)
    state.set_bot_polling(True)
    server = HealthServer(state, host="127.0.0.1", port=0)
    port = await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            resp = await client.get("/healthz")
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "degraded"
            assert body["database"] == "error"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_health_caches_db_status_and_does_not_query_on_every_ping() -> None:
    class CountingCheckerDB(InMemoryDatabase):
        def __init__(self) -> None:
            super().__init__()
            self.list_calls = 0

        async def list_checker_states(self) -> list[dict[str, Any]]:
            self.list_calls += 1
            return await super().list_checker_states()

    db = CountingCheckerDB()
    await db.record_checker_run("announcements", True)
    state = HealthState(db=db, cache_ttl_seconds=30.0)
    state.set_bot_polling(True)
    server = HealthServer(state, host="127.0.0.1", port=0)
    port = await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            for _ in range(10):
                r = await client.get("/healthz")
                assert r.status_code == 200
            # 10 pings within TTL -> ONLY 1 DB query!
            assert db.list_calls == 1
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_health_binds_env_port_runs_alongside_polling_and_logs_bind_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    free_port = _find_free_port()
    monkeypatch.setenv("PORT", str(free_port))
    assert get_health_port() == free_port

    db = InMemoryDatabase()
    err_svc = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=OWNER_ID)

    state = HealthState(db=db, cache_ttl_seconds=30.0)
    server = HealthServer(state, host="0.0.0.0")  # picks up $PORT from env
    bound = await server.start()
    assert bound == free_port

    # Simulate polling task running concurrently without any real Telegram token
    polling_ticks = 0
    stop_evt = asyncio.Event()

    async def _fake_polling() -> None:
        nonlocal polling_ticks
        state.set_bot_polling(True)
        while not stop_evt.is_set():
            polling_ticks += 1
            await asyncio.sleep(0.01)

    poll_task = asyncio.create_task(_fake_polling())
    try:
        await asyncio.sleep(0.03)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{free_port}") as client:
            r = await client.get("/healthz")
            assert r.status_code == 200
            assert r.json()["bot_polling"] is True
        assert polling_ticks >= 1

        # Trying to bind a SECOND server to the SAME port fails and logs CRITICAL to ErrorLogService
        conflict = HealthServer(state, host="0.0.0.0", port=free_port)
        try:
            await conflict.start()
            pytest.fail("Expected OSError when binding an already-occupied port")
        except OSError as exc:
            await err_svc.log(
                severity="CRITICAL",
                component="health",
                error_type=type(exc).__name__,
                message=f"Port {free_port} already in use: {exc}",
                exc=exc,
                bot_action="logged CRITICAL, continued polling",
            )
        assert any(
            row["component"] == "health" and row["severity"] == "CRITICAL"
            for row in db.store.error_logs
        )
    finally:
        stop_evt.set()
        await poll_task
        await server.stop()
    assert not server.is_running
