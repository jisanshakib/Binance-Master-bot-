"""Tests for v1.4.2 fixes:
1. Ordered 3-source price chain (api-gcp -> fapi -> CoinGecko), 60-min 418 rest,
   CoinGecko 10-min TTL & unknown-token handling, and Admin Stats source visibility.
2. error_logs.log_id uniqueness across restarts with pre-existing same-day IDs
   and atomic retry on duplicate key conflict.
3. BOT_VERSION == 1.4.2.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bot.checkers.http_client import OfficialBinanceClient
from bot.config import BOT_VERSION
from bot.handlers import admin as admin_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService
from bot.services.prices import (
    COINGECKO_SIMPLE_PRICE_URL,
    FUTURES_TICKER_URL,
    SOURCE_BINANCE_FUTURES,
    SOURCE_BINANCE_GCP,
    SOURCE_COINGECKO,
    SPOT_TICKER_GCP_URL,
    TokenPriceService,
    token_to_coingecko_id,
)
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    InMemoryStore,
)
from tests.test_acceptance import OWNER_ID


@pytest.mark.asyncio
async def test_three_source_price_order_60min_418_rest_and_coingecko_fallback() -> None:
    """Verify exact order api-gcp -> fapi -> CoinGecko, 60-min rest after 418, CoinGecko 10-min TTL, unknown hides $."""
    assert BOT_VERSION == "1.11.1"
    assert HealthState().build_payload()["version"] == "1.11.1"
    assert token_to_coingecko_id("BNB") == "binancecoin"
    assert token_to_coingecko_id("SENT") == "sentient"
    assert token_to_coingecko_id("USDT") is None
    assert token_to_coingecko_id("UNKNOWNXYZ") is None

    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    binance_calls: list[str] = []
    cg_calls: list[str] = []
    modes = {"gcp": 418, "fapi": 200, "cg": 200}

    def _mock_binance(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        binance_calls.append(url)
        host = request.url.host
        code = modes["gcp"] if host == "api-gcp.binance.com" else modes["fapi"]
        if code != 200:
            return httpx.Response(code, text=f"Blocked {code}")
        q_syms = request.url.params.get("symbols")
        prices = {"BNBUSDT": "457.580", "SENTUSDT": "0.0265300"}
        if q_syms:
            arr = json.loads(q_syms)
            return httpx.Response(200, json=[{"symbol": s, "price": prices[s]} for s in arr])
        sym = request.url.params.get("symbol", "")
        if sym in prices:
            return httpx.Response(200, json={"symbol": sym, "price": prices[sym]})
        return httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})

    def _mock_cg(request: httpx.Request) -> httpx.Response:
        cg_calls.append(str(request.url))
        if modes["cg"] != 200:
            return httpx.Response(modes["cg"], text=f"CG {modes['cg']}")
        return httpx.Response(
            200,
            json={"binancecoin": {"usd": 457.39}, "sentient": {"usd": 0.02659}},
        )

    http = OfficialBinanceClient(max_retries=0)
    http._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_mock_binance), follow_redirects=False
    )
    cg_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_cg))
    try:
        svc = TokenPriceService(
            http,
            okx_url=None,
            bybit_url=None,
            kraken_url=None,
            coinbase_base_url=None,
            coingecko_http_client=cg_client,
            ttl_seconds=300,
            coingecko_ttl_seconds=600,
            max_stale_seconds=3600,
            block_backoff_seconds=3600,
            error_log=err_log,
        )
        t0 = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)

        # 1. api-gcp returns 418 -> rests api-gcp 60 min, falls back to fapi.binance.com (no CoinGecko hit!)
        r1 = await svc.refresh_tokens(["BNB", "SENT"], now_utc=t0)
        assert binance_calls[0].startswith(SPOT_TICKER_GCP_URL)
        assert any(u.startswith(FUTURES_TICKER_URL) for u in binance_calls)
        assert len(cg_calls) == 0
        assert svc.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=t0) == pytest.approx(3600.0)
        assert r1["BNB"].source == SOURCE_BINANCE_FUTURES
        assert r1["BNB"].price_usdt == Decimal("457.580")
        assert svc.last_success_source == SOURCE_BINANCE_FUTURES

        # 2. At t0 + 6m: fapi also returns 418 -> rests fapi 60 min, falls back to CoinGecko!
        #    Unknown token UNKNOWNXYZ is ignored (hides $), BNB & SENT resolve cleanly!
        modes["fapi"] = 418
        t1 = t0 + timedelta(minutes=6)
        r2 = await svc.refresh_tokens(["BNB", "SENT", "UNKNOWNXYZ"], now_utc=t1)
        assert svc.source_block_remaining(SOURCE_BINANCE_FUTURES, now_utc=t1) == pytest.approx(3600.0)
        assert len(cg_calls) == 1
        assert cg_calls[0].startswith(COINGECKO_SIMPLE_PRICE_URL)
        assert r2["BNB"].source == SOURCE_COINGECKO
        assert r2["BNB"].price_usdt == Decimal("457.39")
        assert r2["SENT"].price_usdt == Decimal("0.02659")
        assert "UNKNOWNXYZ" not in r2
        assert svc.get_cached_quote("UNKNOWNXYZ", now_utc=t1) is None
        assert svc.last_success_source == SOURCE_COINGECKO

        # 3. CoinGecko 10-min TTL: at t1 + 7m (past 5m Binance TTL, still <10m CG TTL) -> 0 HTTP calls!
        b_cnt, c_cnt = len(binance_calls), len(cg_calls)
        r3 = await svc.refresh_tokens(["BNB", "SENT"], now_utc=t1 + timedelta(minutes=7))
        assert len(binance_calls) == b_cnt
        assert len(cg_calls) == c_cnt
        assert r3["BNB"].price_usdt == Decimal("457.39")

        # 4. At t1 + 11m: CoinGecko hits 429 -> rests 15m; both Binance sources still resting -> 0 further probes!
        modes["cg"] = 429
        t2 = t1 + timedelta(minutes=11)
        await svc.refresh_tokens(["BNB", "SENT"], now_utc=t2)
        assert svc.source_block_remaining(SOURCE_COINGECKO, now_utc=t2) == pytest.approx(900.0)
        b_cnt2, c_cnt2 = len(binance_calls), len(cg_calls)
        r_rest = await svc.refresh_tokens(["BNB", "SENT"], now_utc=t2 + timedelta(minutes=5))
        assert len(binance_calls) == b_cnt2
        assert len(cg_calls) == c_cnt2
        # Still serves <1h stale quote from t1
        assert r_rest["BNB"].is_stale is True
        assert r_rest["BNB"].fetched_at == t1
    finally:
        await http.close()
        await svc.close()


@pytest.mark.asyncio
async def test_admin_stats_displays_last_price_source_and_time_bn_and_en() -> None:
    """Admin Stats displays which price source last succeeded + Dhaka time (BN + EN)."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")

    price_svc = TokenPriceService(http_client=None)
    ts = datetime(2026, 12, 13, 4, 58, tzinfo=timezone.utc)  # 10:58 Dhaka
    price_svc.set_quote("BNB", Decimal("457.58"), fetched_at=ts, source=SOURCE_BINANCE_FUTURES)
    price_svc._record_source_success(SOURCE_BINANCE_FUTURES, ts)

    bot = FakeBot()
    ctx = FakeContext(bot, {"db": db, "price_service": price_svc, "owner_id": OWNER_ID})

    u_en = FakeUpdate(OWNER_ID, text="📊 Stats")
    await admin_handlers._show_admin_stats(u_en, ctx)
    en_txt = u_en.effective_message.replies[0]["text"]
    assert "Price source:" in en_txt
    assert "Binance Futures (approx)" in en_txt
    assert "10:58 Dhaka" in en_txt

    await db.set_user_language(OWNER_ID, "bn")
    u_bn = FakeUpdate(OWNER_ID, text="📊 পরিসংখ্যান")
    await admin_handlers._show_admin_stats(u_bn, ctx)
    bn_txt = u_bn.effective_message.replies[0]["text"]
    assert "প্রাইস সোর্স:" in bn_txt
    assert "Binance Futures (approx)" in bn_txt
    assert "সকাল ১০:৫৮ Dhaka" in bn_txt
    await price_svc.close()


@pytest.mark.asyncio
async def test_error_log_id_unique_across_restarts_with_preexisting_same_day_ids_and_conflict_retry() -> None:
    """Restarting the worker with pre-existing same-day error_logs IDs never collides; forced conflict retries atomically."""
    shared_store = InMemoryStore()
    same_day = datetime(2026, 12, 13, 4, 55, tzinfo=timezone.utc)

    # Pre-seed legacy same-day log_ids from before restart (exact production failure scenario)
    db_boot1 = InMemoryDatabase(store=shared_store)
    await db_boot1.upsert_error_log(
        log_id="ERR-20261213-0001",
        dedupe_hash="legacy-hash-1",
        severity="INFO",
        component="health",
        event_id=None,
        event_name=None,
        error_type="HealthServerStarted",
        error_message="boot 1 health",
        traceback_short="",
        bot_action="ok",
        now_utc=same_day,
    )
    await db_boot1.upsert_error_log(
        log_id="ERR-20261213-0002",
        dedupe_hash="legacy-hash-2",
        severity="INFO",
        component="main",
        event_id=None,
        event_name=None,
        error_type="WorkerStarted",
        error_message="boot 1 worker",
        traceback_short="",
        bot_action="ok",
        now_utc=same_day,
    )

    # Simulate 3 fresh worker restarts on the SAME UTC day (each starts with empty _daily_seq!)
    logged_ids: list[str] = []
    for restart_idx in (2, 3, 4):
        db_r = InMemoryDatabase(store=shared_store)
        err_r = ErrorLogService(db=db_r)
        row = await err_r.log(
            severity="WARNING",
            component="leaderboard",
            error_type=f"RestartError{restart_idx}",
            message=f"Distinct error after restart #{restart_idx}",
            now_utc=same_day + timedelta(minutes=restart_idx),
        )
        assert row is not None
        assert re.fullmatch(r"ERR-20261213-0001-[0-9A-F]{4}", row["log_id"])
        logged_ids.append(row["log_id"])

    # Every single restart row persisted uniquely without any duplicate key failure
    assert len(set(logged_ids)) == 3
    assert len(shared_store.error_logs) == 5

    # Belt-and-suspenders: even if _next_log_id collides once with an existing log_id,
    # ErrorLogService retries atomically with a fresh suffix and persists cleanly!
    db_col = InMemoryDatabase(store=shared_store)
    err_col = ErrorLogService(db=db_col)
    orig_next = err_col._next_log_id
    first = {"hit": True}

    def _collide_once(dt: datetime, *, suffix_len: int = 4) -> str:
        if first["hit"]:
            first["hit"] = False
            return "ERR-20261213-0002"  # guaranteed collision!
        return orig_next(dt, suffix_len=suffix_len)

    err_col._next_log_id = _collide_once  # type: ignore[method-assign]
    recovered = await err_col.log(
        severity="ERROR",
        component="main",
        error_type="ForcedCollisionTest",
        message="Must recover from log_id duplicate key",
        now_utc=same_day + timedelta(minutes=10),
    )
    assert recovered is not None
    assert recovered["log_id"] != "ERR-20261213-0002"
    assert len(shared_store.error_logs) == 6
