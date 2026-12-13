"""Tests for v1.4.4 multi-exchange public price fallbacks (OKX, Bybit, Kraken, Coinbase)
and optional COINGECKO_API_KEY header + redaction.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from bot.checkers.http_client import OfficialBinanceClient
from bot.config import BOT_VERSION, Settings
from bot.handlers import admin as admin_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService, format_error_logs_txt_report
from bot.services.prices import (
    SOURCE_BINANCE_FUTURES,
    SOURCE_BINANCE_GCP,
    SOURCE_BYBIT,
    SOURCE_COINBASE,
    SOURCE_COINGECKO,
    SOURCE_KRAKEN,
    SOURCE_OKX,
    TokenPriceService,
    parse_bybit_ticker,
    parse_coinbase_ticker,
    parse_kraken_ticker,
    parse_okx_ticker,
    token_to_kraken_pair,
)
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase
from tests.test_acceptance import OWNER_ID

FAKE_CG_KEY = "CG-DemoSecretKey987654321XYZ"


def test_exchange_ticker_parser_fixtures_and_symbol_mapping() -> None:
    """Verify exact live JSON shapes & unlisted-token handling for OKX, Bybit, Kraken, Coinbase."""
    assert BOT_VERSION == "1.11.0"
    assert HealthState().build_payload()["version"] == "1.11.0"

    # OKX fixture (BNB + SENT + unlisted)
    assert parse_okx_ticker(
        {"code": "0", "data": [{"instType": "SPOT", "instId": "BNB-USDT", "last": "456.87"}]}
    ) == (Decimal("456.87"), False)
    assert parse_okx_ticker(
        {"code": "0", "data": [{"instType": "SPOT", "instId": "SENT-USDT", "last": "0.02651"}]}
    ) == (Decimal("0.02651"), False)
    assert parse_okx_ticker(
        {"code": "51001", "msg": "Instrument ID does not exist", "data": []}
    ) == (None, True)

    # Bybit fixture (BNB + SENT + unlisted)
    assert parse_bybit_ticker(
        {"retCode": 0, "retMsg": "OK", "result": {"category": "spot", "list": [{"symbol": "BNBUSDT", "lastPrice": "456.85"}]}}
    ) == (Decimal("456.85"), False)
    assert parse_bybit_ticker(
        {"retCode": 0, "retMsg": "OK", "result": {"category": "spot", "list": [{"symbol": "SENTUSDT", "lastPrice": "0.02649"}]}}
    ) == (Decimal("0.02649"), False)
    assert parse_bybit_ticker({"retCode": 10001, "retMsg": "Not supported symbols", "result": {}}) == (
        None,
        True,
    )

    # Kraken fixture (BNB, SENT, ETH canonical key, BTC->XBT map, unlisted)
    assert token_to_kraken_pair("BNB") == "BNBUSD"
    assert token_to_kraken_pair("SENT") == "SENTUSD"
    assert token_to_kraken_pair("BTC") == "XBTUSD"
    assert token_to_kraken_pair("DOGE") == "XDGUSD"
    assert parse_kraken_ticker({"error": [], "result": {"BNBUSD": {"c": ["456.56000", "2.19"]}}}) == (
        Decimal("456.56000"),
        False,
    )
    assert parse_kraken_ticker(
        {"error": [], "result": {"XETHZUSD": {"c": ["1486.44000", "0.13"]}}}
    ) == (Decimal("1486.44000"), False)
    assert parse_kraken_ticker({"error": ["EQuery:Unknown asset pair"]}) == (None, True)

    # Coinbase fixture (BNB + SENT + unlisted)
    assert parse_coinbase_ticker({"price": "456.57", "ask": "456.8"}) == (Decimal("456.57"), False)
    assert parse_coinbase_ticker({"price": "0.02648", "ask": "0.0265"}) == (Decimal("0.02648"), False)
    assert parse_coinbase_ticker({"message": "NotFound"}) == (None, True)


@pytest.mark.asyncio
async def test_multi_exchange_fallback_order_unlisted_fallthrough_and_backoff() -> None:
    """When Binance returns 418, falls through OKX -> Bybit -> Kraken -> Coinbase -> CoinGecko;
    unlisted token on one exchange falls through silently without logging an error incident.
    """
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    ext_calls: list[tuple[str, str]] = []
    modes = {
        "okx": 200,
        "bybit": 200,
        "kraken": 200,
        "coinbase": 200,
        "coingecko": 200,
    }

    def _binance_418(request: httpx.Request) -> httpx.Response:
        return httpx.Response(418, text="Cloud IP blocked")

    def _ext_mock(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        ext_calls.append((host, str(request.url)))
        if host == "www.okx.com":
            if modes["okx"] != 200:
                return httpx.Response(modes["okx"])
            inst = request.url.params.get("instId", "")
            if inst == "BNB-USDT":
                return httpx.Response(200, json={"code": "0", "data": [{"instId": "BNB-USDT", "last": "456.87"}]})
            # SENT unlisted on OKX in this test -> MUST fall through to Bybit without error!
            return httpx.Response(200, json={"code": "51001", "msg": "Instrument ID does not exist", "data": []})

        if host == "api.bybit.com":
            if modes["bybit"] != 200:
                return httpx.Response(modes["bybit"])
            sym = request.url.params.get("symbol", "")
            if sym == "SENTUSDT":
                return httpx.Response(
                    200,
                    json={"retCode": 0, "result": {"list": [{"symbol": "SENTUSDT", "lastPrice": "0.02649"}]}},
                )
            if sym == "BNBUSDT":
                return httpx.Response(
                    200,
                    json={"retCode": 0, "result": {"list": [{"symbol": "BNBUSDT", "lastPrice": "456.85"}]}},
                )
            return httpx.Response(200, json={"retCode": 10001, "retMsg": "Not supported symbols"})

        if host == "api.kraken.com":
            if modes["kraken"] != 200:
                return httpx.Response(modes["kraken"])
            pair = request.url.params.get("pair", "")
            if pair == "BNBUSD":
                return httpx.Response(200, json={"error": [], "result": {"BNBUSD": {"c": ["456.56", "1"]}}})
            return httpx.Response(200, json={"error": ["EQuery:Unknown asset pair"]})

        if host == "api.exchange.coinbase.com":
            if modes["coinbase"] != 200:
                return httpx.Response(modes["coinbase"])
            if "/BNB-USD/" in request.url.path:
                return httpx.Response(200, json={"price": "456.57"})
            return httpx.Response(404, json={"message": "NotFound"})

        if host == "api.coingecko.com":
            if modes["coingecko"] != 200:
                return httpx.Response(modes["coingecko"])
            return httpx.Response(200, json={"binancecoin": {"usd": 457.11}})

        return httpx.Response(404)

    binance_http = OfficialBinanceClient(max_retries=0)
    binance_http._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_binance_418), follow_redirects=False
    )
    ext_client = httpx.AsyncClient(transport=httpx.MockTransport(_ext_mock))
    try:
        svc = TokenPriceService(
            binance_http,
            public_http_client=ext_client,
            ttl_seconds=300,
            block_backoff_seconds=3600,
            error_log=err_log,
        )
        t0 = datetime(2026, 12, 13, 5, 30, tzinfo=timezone.utc)

        # 1. Binance GCP 418 -> OKX resolves BNB, SENT unlisted on OKX -> Bybit resolves SENT; ZERO error incidents!
        r1 = await svc.refresh_tokens(["BNB", "SENT"], now_utc=t0)
        assert svc.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=t0) == pytest.approx(3600.0)
        assert r1["BNB"].source == SOURCE_OKX
        assert r1["BNB"].price_usdt == Decimal("456.87")
        assert r1["SENT"].source == SOURCE_BYBIT
        assert r1["SENT"].price_usdt == Decimal("0.02649")
        assert len(db.store.error_logs) == 0  # Resolved cleanly -> no incident!

        # 2. OKX 403 + Bybit 429 -> Kraken resolves BNB!
        modes["okx"] = 403
        modes["bybit"] = 429
        t1 = t0 + timedelta(minutes=6)
        r2 = await svc.refresh_tokens(["BNB"], now_utc=t1)
        assert svc.source_block_remaining(SOURCE_OKX, now_utc=t1) == pytest.approx(3600.0)
        assert svc.source_block_remaining(SOURCE_BYBIT, now_utc=t1) == pytest.approx(900.0)
        assert r2["BNB"].source == SOURCE_KRAKEN
        assert r2["BNB"].price_usdt == Decimal("456.56")

        # 3. Kraken 429 -> Coinbase resolves BNB!
        modes["kraken"] = 429
        t2 = t0 + timedelta(minutes=12)
        r3 = await svc.refresh_tokens(["BNB"], now_utc=t2)
        assert svc.source_block_remaining(SOURCE_KRAKEN, now_utc=t2) == pytest.approx(900.0)
        assert r3["BNB"].source == SOURCE_COINBASE
        assert r3["BNB"].price_usdt == Decimal("456.57")

        # 4. Coinbase 403 + Binance Futures 418 -> CoinGecko resolves BNB!
        modes["coinbase"] = 403
        t3 = t0 + timedelta(minutes=18)
        r4 = await svc.refresh_tokens(["BNB"], now_utc=t3)
        assert svc.source_block_remaining(SOURCE_COINBASE, now_utc=t3) == pytest.approx(3600.0)
        assert svc.source_block_remaining(SOURCE_BINANCE_FUTURES, now_utc=t3) == pytest.approx(3600.0)
        assert r4["BNB"].source == SOURCE_COINGECKO
        assert r4["BNB"].price_usdt == Decimal("457.11")

        # 5. Purely unlisted token across all healthy public exchanges -> returns None, ZERO error logs!
        for k in modes:
            modes[k] = 200
        # Keep Binance sources resting (from earlier 418), clear external exchange blocks
        for src in (SOURCE_OKX, SOURCE_BYBIT, SOURCE_KRAKEN, SOURCE_COINBASE, SOURCE_COINGECKO):
            svc._source_blocked_until.pop(src, None)
        r_unk = await svc.refresh_tokens(["NOTREALCOIN"], now_utc=t0 + timedelta(minutes=25))
        assert "NOTREALCOIN" not in r_unk
        assert len(db.store.error_logs) == 0
    finally:
        await binance_http.close()
        await ext_client.aclose()


@pytest.mark.asyncio
async def test_optional_coingecko_demo_key_header_redaction_and_admin_stats() -> None:
    """COINGECKO_API_KEY sends x-cg-demo-api-key header, is redacted everywhere, and Admin Stats shows winning source."""
    # 1. Settings redaction includes COINGECKO_API_KEY
    cfg = Settings(
        bot_token="123456789:ABCDEF1234567890ABCDEF1234567890",
        owner_telegram_id=OWNER_ID,
        database_url="postgresql://postgres.projref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
        coingecko_api_key=FAKE_CG_KEY,
    )
    assert FAKE_CG_KEY in cfg.secrets_for_redaction()

    # 2. Verify header sent ONLY when key configured, omitted when unset
    seen_headers: list[dict[str, str]] = []

    def _cg_mock(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return httpx.Response(200, json={"binancecoin": {"usd": 457.39}})

    cg_client = httpx.AsyncClient(transport=httpx.MockTransport(_cg_mock))
    try:
        # With key
        svc_key = TokenPriceService(
            http_client=None,
            okx_url=None,
            bybit_url=None,
            kraken_url=None,
            coinbase_base_url=None,
            futures_url=None,
            coingecko_api_key=FAKE_CG_KEY,
            public_http_client=cg_client,
        )
        t0 = datetime(2026, 12, 13, 5, 30, tzinfo=timezone.utc)
        await svc_key.refresh_tokens(["BNB"], now_utc=t0)
        assert seen_headers[0].get("x-cg-demo-api-key") == FAKE_CG_KEY
        assert svc_key.status_summary(now_utc=t0)["coingecko_key_configured"] is True

        # Without key -> header omitted
        svc_nokey = TokenPriceService(
            http_client=None,
            okx_url=None,
            bybit_url=None,
            kraken_url=None,
            coinbase_base_url=None,
            futures_url=None,
            coingecko_api_key="",
            public_http_client=cg_client,
        )
        await svc_nokey.refresh_tokens(["BNB"], now_utc=t0)
        assert "x-cg-demo-api-key" not in seen_headers[1]
        assert svc_nokey.status_summary(now_utc=t0)["coingecko_key_configured"] is False
    finally:
        await cg_client.aclose()

    # 3. Verify key is redacted in ErrorLogService & downloadable .txt export
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db, secrets=cfg.secrets_for_redaction())
    await err_log.log(
        severity="WARNING",
        component="leaderboard",
        error_type="TokenPriceFetchError",
        message=f"CoinGecko failed using key={FAKE_CG_KEY}",
    )
    assert FAKE_CG_KEY not in db.store.error_logs[0]["error_message"]
    _, raw_bytes, _, _ = format_error_logs_txt_report(db.store.error_logs, summary={})
    assert FAKE_CG_KEY not in raw_bytes.decode("utf-8")

    # 4. Admin Stats shows winning exchange source (OKX Spot) + Dhaka time in EN & BN
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")

    price_svc = TokenPriceService(http_client=None)
    ts = datetime(2026, 12, 13, 5, 26, tzinfo=timezone.utc)  # 11:26 Dhaka
    price_svc.set_quote("BNB", Decimal("456.87"), fetched_at=ts, source=SOURCE_OKX)
    price_svc._record_source_success(SOURCE_OKX, ts)

    bot = FakeBot()
    ctx = FakeContext(bot, {"db": db, "price_service": price_svc, "owner_id": OWNER_ID})
    u_en = FakeUpdate(OWNER_ID, text="📊 Stats")
    await admin_handlers._show_admin_stats(u_en, ctx)
    assert "OKX Spot" in u_en.effective_message.replies[0]["text"]
    assert "11:26 Dhaka" in u_en.effective_message.replies[0]["text"]

    await db.set_user_language(OWNER_ID, "bn")
    u_bn = FakeUpdate(OWNER_ID, text="📊 পরিসংখ্যান")
    await admin_handlers._show_admin_stats(u_bn, ctx)
    assert "OKX Spot" in u_bn.effective_message.replies[0]["text"]
    assert "সকাল ১১:২৬ Dhaka" in u_bn.effective_message.replies[0]["text"]
    await price_svc.close()
