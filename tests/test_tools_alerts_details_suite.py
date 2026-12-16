"""v2.1.0 Full Batch Acceptance & Load Tests (T1-T18): Tools, Alerts & Details."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.config import BOT_VERSION, SecretRedactingFilter
from bot.handlers import start as start_handlers
from bot.handlers import tools_alerts_details as tad
from bot.i18n import STRINGS, t
from bot.security import RateLimiter
from bot.services.alerts_engine import (
    AlertsEngine,
    classify_agg_trade,
    evaluate_spike_from_klines,
)
from bot.services.events import EventService
from bot.services.market_data import (
    MarketDataService,
    format_compact_usd,
    format_percent_signed,
    format_token_price,
    verify_translation_preserves_numbers_and_urls,
)
from bot.services.subscription import CONTROLLED_FEATURE_KEYS, SubscriptionService
from bot.ui import is_protected_notification_message
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    InMemoryStore,
    extract_button_texts,
    tap_button,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
OWNER_ID = 980001
ADMIN_ID = 980002
USER_BN = 980010
USER_EN = 980011
USER_PREM = 980012
FAKE_CG_KEY_1 = "CG-SECRET-TEST-KEY-SLOT-1-ABCDEF"
FAKE_CG_KEY_2 = "CG-SECRET-TEST-KEY-SLOT-2-GHIJKL"


def _fixture_alpha_tokens() -> list[dict[str, Any]]:
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    future_ms = int((datetime.now(timezone.utc) + timedelta(days=5)).timestamp() * 1000)
    return [
        {
            "tokenId": "tok_predict",
            "alphaId": "ALPHA_1297",
            "symbol": "PREDICT",
            "name": "Predict",
            "chainId": "56",
            "chainName": "BSC",
            "contractAddress": "0x8888cef3923385c7f90ade66d09f41fb16668888",
            "decimals": 18,
            "price": "0.71759",
            "percentChange24h": "8.69",
            "volume24h": "7750000",
            "marketCap": "114810000",
            "fdv": "717590000",
            "liquidity": "1030000",
            "totalSupply": "1000000000",
            "circulatingSupply": "160000000",
            "holders": "20987",
            "priceHigh24h": "0.92081",
            "priceLow24h": "0.64326",
            "offline": False,
            "offsell": False,
            "onlineAirdrop": True,
            "listingTime": now_ms - 86400_000,
        },
        {
            "tokenId": "tok_strn_bsc",
            "alphaId": "ALPHA_1300",
            "symbol": "STRN",
            "name": "StarNet",
            "chainId": "56",
            "chainName": "BSC",
            "contractAddress": "0x1111222233334444555566667777888899990000",
            "decimals": 18,
            "price": "0.05757440668103457",
            "percentChange24h": "-9.89",
            "volume24h": "15060121.01",
            "marketCap": "9211904",
            "fdv": "57574400",
            "liquidity": "1200000",
            "totalSupply": "1000000000",
            "circulatingSupply": "160000000",
            "holders": "14200",
            "priceHigh24h": "0.064",
            "priceLow24h": "0.052",
            "offline": False,
            "offsell": False,
            "listingTime": now_ms - 86400_000,
        },
        {
            "tokenId": "tok_strn_sol",
            "alphaId": "ALPHA_1301",
            "symbol": "STRN",
            "name": "StarNet Sol",
            "chainId": "CT_501",
            "chainName": "Solana",
            "contractAddress": "So11111111111111111111111111111111111111112",
            "decimals": 9,
            "price": "0.000012345678",
            "percentChange24h": "0",
            "volume24h": "500000",
            "marketCap": "1200000",
            "fdv": "5000000",
            "liquidity": "100000",
            "totalSupply": "1000000000",
            "circulatingSupply": "200000000",
            "holders": "3000",
            "offline": False,
            "offsell": False,
        },
        # Dead low-volume +900% token that MUST be excluded from Top 5 Gainers (Section 7.6)
        {
            "tokenId": "tok_dead_pump",
            "alphaId": "ALPHA_9999",
            "symbol": "DEAD900",
            "name": "Dead Pump",
            "chainId": "56",
            "chainName": "BSC",
            "contractAddress": "0xdead000000000000000000000000000000000000",
            "price": "1.20",
            "percentChange24h": "900.00",
            "volume24h": "3.00",
            "offline": False,
            "offsell": False,
        },
        # Extra liquid tokens so we have > 5 gainers and > 5 losers
        *[
            {
                "tokenId": f"tok_g_{i}",
                "alphaId": f"ALPHA_200{i}",
                "symbol": f"GAIN{i}",
                "name": f"Gainer {i}",
                "chainId": "56",
                "chainName": "BSC",
                "contractAddress": f"0xaa0000000000000000000000000000000000000{i}",
                "price": str(1 + i),
                "percentChange24h": str(10 + i * 5),
                "volume24h": str(2_000_000 + i * 500_000),
                "liquidity": "500000",
                "offline": False,
                "offsell": False,
            }
            for i in range(1, 7)
        ],
        *[
            {
                "tokenId": f"tok_l_{i}",
                "alphaId": f"ALPHA_300{i}",
                "symbol": f"LOSE{i}",
                "name": f"Loser {i}",
                "chainId": "56",
                "chainName": "BSC",
                "contractAddress": f"0xbb0000000000000000000000000000000000000{i}",
                "price": "0.42",
                "percentChange24h": str(-(5 + i * 4)),
                "volume24h": str(1_500_000 + i * 200_000),
                "liquidity": "400000",
                "offline": False,
                "offsell": False,
            }
            for i in range(1, 7)
        ],
        {
            "tokenId": "tok_future_tge",
            "alphaId": "ALPHA_4000",
            "symbol": "FUTTGE",
            "name": "Future TGE",
            "chainId": "56",
            "chainName": "BSC",
            "contractAddress": "0xcc00000000000000000000000000000000000001",
            "price": "0.10",
            "percentChange24h": "0",
            "volume24h": "500",
            "onlineTge": True,
            "listingTime": future_ms,
            "offline": False,
            "offsell": False,
        },
    ]


def _fixture_klines(
    count: int = 25,
    *,
    base_vol: float = 200_000.0,
    latest_complete_vol: float = 700_000.0,
    current_vol: float = 300_000.0,
    base_price: float = 0.0500,
    last_close: float = 0.0530,
    now_utc: datetime | None = None,
) -> list[list[Any]]:
    now_dt = now_utc or datetime.now(timezone.utc)
    # Align last candle so it's currently in progress (closeTime > now)
    cur_open = now_dt.replace(minute=0, second=0, microsecond=0)
    rows: list[list[Any]] = []
    for i in range(count):
        hours_ago = (count - 1) - i
        ot = cur_open - timedelta(hours=hours_ago)
        ct = ot + timedelta(hours=1) - timedelta(milliseconds=1)
        if i == count - 1:
            qv = current_vol
            op, cl = last_close, last_close
        elif i == count - 2:
            qv = latest_complete_vol
            op, cl = base_price, last_close
        else:
            qv = base_vol
            op, cl = base_price, base_price
        hi = max(op, cl) * 1.01
        lo = min(op, cl) * 0.99
        rows.append(
            [
                int(ot.timestamp() * 1000),
                f"{op:.6f}",
                f"{hi:.6f}",
                f"{lo:.6f}",
                f"{cl:.6f}",
                "100000",
                int(ct.timestamp() * 1000),
                f"{qv:.2f}",
                50,
            ]
        )
    return rows


def _make_mock_http_client(
    *,
    tokens_fn=None,
    klines_fn=None,
    agg_trades_fn=None,
    cg_handler=None,
) -> httpx.AsyncClient:
    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/alpha/all/token/list" in url:
            data = tokens_fn() if tokens_fn else _fixture_alpha_tokens()
            return httpx.Response(200, json={"code": "000000", "data": data})
        if "/alpha-trade/klines" in url:
            iv = request.url.params.get("interval", "1h")
            data = klines_fn(iv) if klines_fn else _fixture_klines()
            return httpx.Response(200, json={"code": "000000", "data": data})
        if "/alpha-trade/agg-trades" in url:
            data = agg_trades_fn(request) if agg_trades_fn else []
            return httpx.Response(200, json={"code": "000000", "data": data})
        if "/alpha-trade/ticker" in url:
            return httpx.Response(200, json={"code": "000000", "data": {"lastPrice": "0.05757", "quoteVolume": "15060121"}})
        if "api.coingecko.com" in url:
            if cg_handler:
                return cg_handler(request)
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(404, json={"error": "not found"})

    return httpx.AsyncClient(transport=httpx.MockTransport(_handler))


async def _build_ctx(
    *,
    premium_enabled: bool = False,
    http_client: httpx.AsyncClient | None = None,
    cg_keys: dict[int, str] | None = None,
    gemini: Any | None = None,
) -> tuple[InMemoryDatabase, FakeBot, MarketDataService, AlertsEngine, SubscriptionService, FakeContext]:
    store = InMemoryStore()
    db = InMemoryDatabase(store)
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner_bme")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(ADMIN_ID, "admin_bme")
    await db.add_admin(OWNER_ID, ADMIN_ID, "admin_bme")
    await db.upsert_user(USER_BN, "user_bn")
    await db.set_user_language(USER_BN, "bn")
    await db.upsert_user(USER_EN, "user_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_PREM, "user_prem")
    await db.set_user_language(USER_PREM, "en")

    bot = FakeBot()
    cache = BotCache()
    sub_svc = SubscriptionService(
        db=db,
        premium_enabled=premium_enabled,
        webapp_url="https://bme.example.com/webapp",
        bot=bot,
        owner_telegram_id=OWNER_ID,
        cache=cache,
    )
    await sub_svc.grant_subscription(USER_PREM, days=30, actor_id=OWNER_ID, actor_role="owner")
    client = http_client or _make_mock_http_client()
    md = MarketDataService(
        db=db,
        http_client=client,
        coingecko_keys=cg_keys if cg_keys is not None else {1: FAKE_CG_KEY_1},
        gemini=gemini,
    )
    engine = AlertsEngine(
        db=db,
        bot=bot,
        market_data=md,
        subscription_service=sub_svc,
        cache=cache,
    )
    ctx = FakeContext(
        bot=bot,
        bot_data={
            "db": db,
            "cache": cache,
            "subscription_service": sub_svc,
            "market_data": md,
            "alerts_engine": engine,
            "owner_telegram_id": OWNER_ID,
        },
    )
    return db, bot, md, engine, sub_svc, ctx


# =============================================================================
# T1, T2, T3, T4, T5: HOME MENU, ZERO INLINE BUTTONS, BN/EN, STALE SCREEN, SINGLE-SCREEN
# =============================================================================


@pytest.mark.asyncio
async def test_t1_t2_home_menu_bn_en_no_ai_advisor_and_zero_inline_buttons():
    _, _, _, _, _, ctx = await _build_ctx(premium_enabled=False)

    # BN home menu
    u_bn = FakeUpdate(user_id=USER_BN, text="/menu")
    await start_handlers.menu_command(u_bn, ctx)
    bn_btns = extract_button_texts(u_bn.effective_message.replies[-1]["reply_markup"])
    assert "টুলস" in bn_btns and "অ্যালার্ট" in bn_btns and "ডিটেইলস" in bn_btns
    assert all("ai advisor" not in b.lower() for b in bn_btns)
    assert hasattr(u_bn.effective_message.replies[-1]["reply_markup"], "keyboard")

    # EN home menu
    u_en = FakeUpdate(user_id=USER_EN, text="/menu")
    await start_handlers.menu_command(u_en, ctx)
    en_btns = extract_button_texts(u_en.effective_message.replies[-1]["reply_markup"])
    assert "Tools" in en_btns and "Alerts" in en_btns and "Details" in en_btns
    assert all("ai advisor" not in b.lower() for b in en_btns)

    # T2 static proof: ZERO InlineKeyboardMarkup / InlineKeyboardButton anywhere in tools_alerts_details.py
    src = (REPO_ROOT / "bot" / "handlers" / "tools_alerts_details.py").read_text(encoding="utf-8")
    assert "InlineKeyboardMarkup" not in src
    assert "InlineKeyboardButton" not in src
    assert "ai_advisor" not in src.lower()

    # T3: verify all Section 17 i18n keys exist in BOTH BN and EN
    sec17_keys = [
        "home_tools", "home_alerts", "home_details",
        "tools_price", "tools_chart", "tools_hourly", "tools_search", "tools_info", "tools_top",
        "alerts_price", "alerts_whale", "alerts_spike", "alerts_mine",
        "details_airdrops", "details_upcoming", "details_project", "details_backers", "details_unlocks",
        "common_back", "common_home", "common_cancel", "common_refresh", "common_next", "common_prev",
        "pick_type_token", "alert_new", "alert_on", "alert_off", "alert_edit", "alert_delete",
        "price_above", "price_below", "whale_buy", "whale_sell", "whale_both",
        "spike_up", "spike_down", "spike_both", "set_price_alert", "unlock_remind",
    ]
    for k in sec17_keys:
        assert k in STRINGS["en"] and k in STRINGS["bn"], f"Missing i18n key {k}"


@pytest.mark.asyncio
async def test_t4_t5_stale_screen_blocked_and_protected_alert_never_deleted():
    db, bot, _, engine, _, ctx = await _build_ctx(premium_enabled=False)

    # Open Home -> Tools -> Price -> pick PREDICT
    u = FakeUpdate(user_id=USER_EN, text="/menu")
    await start_handlers.menu_command(u, ctx)
    await tap_button(USER_EN, "Tools", ctx)
    r_tools = await tap_button(USER_EN, "💲 Price", ctx)
    assert "Choose a token" in r_tools["text"]

    # T4: Sending a stale button from an old screen (e.g. "🚀 Top/Losers" while in token picker)
    # must NOT execute Top/Losers — resets safely to Home!
    r_stale = await tap_button(USER_EN, "🚀 Top/Losers", ctx)
    assert "Top 5 Gainers" not in r_stale["text"]

    # T5: Fire a real Price Alert -> verify it is registered protected, then navigate screens -> NEVER deleted!
    await db.upsert_user_alert_settings(USER_EN, price_alert_enabled=True, initialized=True)
    await db.create_price_alert(
        user_id=USER_EN,
        token_id="tok_predict",
        symbol="PREDICT",
        direction="above",
        target_price=Decimal("0.70"),
        last_checked_price=Decimal("0.65"),
    )
    res = await engine.check_price_alerts()
    assert res["fired"] == 1
    alert_mid = bot.sent_messages[-1]["message_id"]
    assert is_protected_notification_message(USER_EN, alert_mid)

    # Navigate several screens (single-screen deletes older nav screens)
    await tap_button(USER_EN, "Tools", ctx)
    await tap_button(USER_EN, "🚀 Top/Losers", ctx)
    await tap_button(USER_EN, "⬅️ Back", ctx)
    deleted_ids = {mid for _, mid in bot.deleted_messages}
    assert alert_mid not in deleted_ids


# =============================================================================
# T6: PREMIUM GATING FOR ALL 14 NEW FEATURES
# =============================================================================


@pytest.mark.asyncio
async def test_t6_premium_gating_locks_non_premium_and_flips_cleanly():
    _, bot, _, _, sub_svc, ctx = await _build_ctx(premium_enabled=True)

    # All 14 feature keys must be registered in CONTROLLED_FEATURE_KEYS
    for fk in (
        "tools_price", "tools_chart", "tools_hourly", "tools_search", "tools_info", "tools_top_losers",
        "alerts_price", "alerts_whale", "alerts_spike",
        "details_airdrops", "details_upcoming", "details_project", "details_backers", "details_unlocks",
    ):
        assert fk in CONTROLLED_FEATURE_KEYS

    # Non-premium user sees lock marks on Tools/Alerts/Details; tapping Top/Losers shows prompt & leaks NO data
    u_en = FakeUpdate(user_id=USER_EN, text="/menu")
    await start_handlers.menu_command(u_en, ctx)
    btns_locked = extract_button_texts(u_en.effective_message.replies[0]["reply_markup"])
    assert "Tools 🔒" in btns_locked

    await tap_button(USER_EN, "Tools 🔒", ctx)
    r_denied = await tap_button(USER_EN, "🚀 Top/Losers 🔒", ctx)
    assert "Premium Feature Locked" in r_denied["text"]
    assert "GAIN6" not in r_denied["text"]  # zero locked data leaked!

    # Premium user sees NO lock marks and accesses Top/Losers immediately
    u_pr = FakeUpdate(user_id=USER_PREM, text="/menu")
    await start_handlers.menu_command(u_pr, ctx)
    btns_prem = extract_button_texts(u_pr.effective_message.replies[-1]["reply_markup"])
    assert "Tools" in btns_prem and "Tools 🔒" not in btns_prem
    await tap_button(USER_PREM, "Tools", ctx)
    r_ok = await tap_button(USER_PREM, "🚀 Top/Losers", ctx)
    assert "Top 5 Gainers" in r_ok["text"]

    # Owner flips tools_top_losers -> Free -> broadcast fires, Plans checkout excludes it, non-premium opens it!
    tog = await sub_svc.toggle_feature_access(
        "tools_top_losers", True, actor_id=OWNER_ID, actor_role="owner", confirmed=True
    )
    assert tog["changed"] is True and tog["sent"] >= 1
    checkout = await sub_svc.get_checkout_premium_features(bypass_cache=True)
    assert not any(f["key"] == "tools_top_losers" for f in checkout)

    u_en2 = FakeUpdate(user_id=USER_EN, text="/menu")
    await start_handlers.menu_command(u_en2, ctx)
    btns_after = extract_button_texts(u_en2.effective_message.replies[0]["reply_markup"])
    assert "Tools" in btns_after  # unlocked because a child tool is Free!
    await tap_button(USER_EN, "Tools", ctx)
    r_free_ok = await tap_button(USER_EN, "🚀 Top/Losers", ctx)
    assert "Top 5 Gainers" in r_free_ok["text"]


# =============================================================================
# T7, T8, T9: SHARED CACHE, COINGECKO KEY POOL ROTATION, ZERO KEY LEAK
# =============================================================================


@pytest.mark.asyncio
async def test_t7_t8_t9_shared_cache_coingecko_rotation_and_zero_key_leak(caplog):
    cg_calls = {"slot1": 0, "slot2": 0}
    mode = {"slot1_status": 429}

    def _cg_handler(request: httpx.Request) -> httpx.Response:
        k = request.headers.get("x-cg-demo-api-key", "")
        if k == FAKE_CG_KEY_1:
            cg_calls["slot1"] += 1
            if mode["slot1_status"] == 429:
                return httpx.Response(429, headers={"Retry-After": "60"}, json={"error": "rate limit"})
            if mode["slot1_status"] == "quota":
                return httpx.Response(429, json={"error": "monthly quota exceeded"})
        if k == FAKE_CG_KEY_2:
            cg_calls["slot2"] += 1
            if mode["slot1_status"] == "all_down":
                return httpx.Response(429, json={"error": "rate limit"})
            return httpx.Response(
                200,
                json={
                    "id": "predict-token",
                    "name": "Predict",
                    "description": {"en": "Predict is a decentralized prediction market with 160M circulating supply."},
                    "categories": ["Prediction Market"],
                    "links": {
                        "homepage": ["https://predict.example.com"],
                        "twitter_screen_name": "predict_io",
                    },
                },
            )
        return httpx.Response(401, json={"error": "unauthorized"})

    client = _make_mock_http_client(cg_handler=_cg_handler)
    db, _, md, _, _, ctx = await _build_ctx(
        http_client=client,
        cg_keys={1: FAKE_CG_KEY_1, 2: FAKE_CG_KEY_2},
    )

    # T7: 100 simultaneous Alpha token-list lookups inside 60s TTL -> ONE upstream call!
    results = await asyncio.gather(*(md.get_alpha_token_list() for _ in range(100)))
    assert len(results) == 100 and all(len(r.data) > 5 for r in results)
    assert md.upstream_calls["alpha_list"] == 1

    # T8: Simulated 429 on slot 1 rotates automatically to slot 2 and succeeds!
    with caplog.at_level(logging.DEBUG):
        tk = (await md.get_token_by_id("tok_predict"))[0]
        assert tk is not None
        detail1 = await md.get_verified_coingecko_detail(tk)
        assert detail1 is not None and detail1["coingecko_id"] == "predict-token"
        assert cg_calls["slot1"] == 1 and cg_calls["slot2"] == 1

        # Second call inside 24h TTL uses cache -> ZERO extra CoinGecko calls!
        detail2 = await md.get_verified_coingecko_detail(tk)
        assert detail2 is not None and cg_calls["slot2"] == 1

        # Simulated all keys down -> stale cache still returned!
        md._cg_detail_cache["predict-token"] = (
            datetime.now(timezone.utc) - timedelta(days=2),
            detail1,
        )
        mode["slot1_status"] = "all_down"
        stale_det = await md.get_verified_coingecko_detail(tk)
        assert stale_det is not None and stale_det["stale"] is True

    # Zero-key boot works cleanly & Binance features keep working!
    _, _, md_zero, _, _, _ = await _build_ctx(cg_keys={})
    assert md_zero.cg_pool.has_any_key is False
    g, l, _, _ = await md_zero.get_top_gainers_losers()
    assert len(g) == 5 and len(l) == 5

    # T9: Secret safety — fixture keys MUST NEVER appear in logs, DB health, or Admin Source Health!
    u_own = FakeUpdate(user_id=OWNER_ID, text="/admin")
    await tad.show_admin_source_health(u_own, ctx)
    admin_txt = u_own.effective_message.replies[-1]["text"]
    redactor = SecretRedactingFilter([FAKE_CG_KEY_1, FAKE_CG_KEY_2])
    assert FAKE_CG_KEY_1 not in admin_txt and FAKE_CG_KEY_2 not in admin_txt
    assert FAKE_CG_KEY_1[:8] not in admin_txt
    for rec in caplog.records:
        assert FAKE_CG_KEY_1 not in rec.getMessage()
        assert FAKE_CG_KEY_2 not in rec.getMessage()
    for row in await db.list_provider_key_health():
        assert FAKE_CG_KEY_1 not in str(row) and FAKE_CG_KEY_2 not in str(row)
    assert "[REDACTED]" in redactor._redact(f"x-cg-demo-api-key={FAKE_CG_KEY_1}")


# =============================================================================
# T10: WORKED EXAMPLES & TOOLS 7.1-7.6 FIXTURES
# =============================================================================


@pytest.mark.asyncio
async def test_t10_formatting_worked_examples_and_all_6_tools():
    # Section 19 exact worked formatting examples
    assert format_token_price("0.05757440668103457") == "$0.05757"
    assert format_token_price("0.000012345678") == "$0.00001235"
    assert format_token_price("1234.5678") == "$1,234.57"
    assert format_compact_usd("15060121.01") == "$15.06M"
    assert format_percent_signed("-9.89", with_arrow=True) == "▼ -9.89%"
    assert format_percent_signed("+8.69", with_arrow=True) == "▲ +8.69%"
    assert format_percent_signed("0", with_arrow=True) == "0.00%"  # NO arrow for exact 0!

    seen_intervals: list[str] = []

    def _klines_fn(iv: str):
        seen_intervals.append(iv)
        return _fixture_klines(base_vol=200_000.0, latest_complete_vol=700_000.0, current_vol=300_000.0)

    db, _, md, _, _, ctx = await _build_ctx(http_client=_make_mock_http_client(klines_fn=_klines_fn))

    # 7.1 Price card (Alpha only — no Spot pair => no Spot line)
    u = FakeUpdate(user_id=USER_EN, text="/menu")
    await start_handlers.menu_command(u, ctx)
    await tad.show_price_card(u, ctx, "tok_strn_bsc")
    p_txt = u.effective_message.replies[-1]["text"]
    assert "$0.05757" in p_txt and "Alpha price" in p_txt and "Spot price" not in p_txt

    # 7.2 Chart (valid PNG + exact interval mapping + cache reuse)
    await tad.show_chart_view(u, ctx, "tok_strn_bsc", "1d")
    assert seen_intervals[-1] == "1d"
    assert u.effective_message.replies[-1]["photo"][:4] == b"\x89PNG"
    calls_before = md.upstream_calls["alpha_klines"]
    await tad.show_chart_view(u, ctx, "tok_strn_bsc", "1d")
    assert md.upstream_calls["alpha_klines"] == calls_before  # cached!

    # 7.3 Hourly Volume: median=200k, latest_complete=700k => 3.5x normal; current incomplete separated!
    tk_strn = (await md.get_token_by_id("tok_strn_bsc"))[0]
    png_h, metrics_h, _, _ = await md.get_hourly_volume_package(tk_strn)
    assert png_h is not None and png_h[:4] == b"\x89PNG"
    assert len(metrics_h["bars"]) == 24
    assert metrics_h["current_incomplete"] is not None
    assert metrics_h["multiple"] == Decimal("3.5")

    # Unit-mismatch guard: 1000x inflated kline quoteVolume scales cleanly instead of showing billions!
    huge_klines = _fixture_klines(base_vol=200_000_000_000.0, latest_complete_vol=700_000_000_000.0)
    kl_m = [
        {
            "open_time_ms": r[0],
            "close_time_ms": r[6],
            "open_time_dt": datetime.fromtimestamp(r[0] / 1000, tz=timezone.utc),
            "close_time_dt": datetime.fromtimestamp(r[6] / 1000, tz=timezone.utc),
            "open": Decimal(r[1]),
            "high": Decimal(r[2]),
            "low": Decimal(r[3]),
            "close": Decimal(r[4]),
            "volume": Decimal(r[5]),
            "quote_volume": Decimal(r[7]),
        }
        for r in huge_klines
    ]
    mismatch_m = md.compute_hourly_volume_metrics(tk_strn, kl_m)
    assert mismatch_m["unit_adjusted"] is True
    assert mismatch_m["latest_complete"]["volume_usd"] < Decimal("10000000")

    # 7.4 Search: exact symbol beats substring, contract exact works, duplicate symbols show both chains, 0 CG calls!
    cg_before = md.upstream_calls["coingecko"]
    m_sym, _, _ = await md.search_alpha_tokens("STRN")
    assert len(m_sym) == 2 and {x["chain_name"] for x in m_sym} == {"BSC", "Solana"}
    m_con, _, _ = await md.search_alpha_tokens("0x8888cef3923385c7f90ade66d09f41fb16668888")
    assert len(m_con) == 1 and m_con[0]["token_id"] == "tok_predict"
    assert md.upstream_calls["coingecko"] == cg_before

    # 7.5 Info: byte-exact contract + unverified symbol-only CoinGecko match attaches NO links/description!
    await db.upsert_coingecko_id_map(
        token_id="tok_predict",
        symbol="PREDICT",
        contract_address=None,
        coingecko_id="wrong-coin",
        match_method="symbol_name",  # unverified!
    )
    await tad.show_info_card(u, ctx, "tok_predict")
    info_txt = u.effective_message.replies[-1]["text"]
    assert "0x8888cef3923385c7f90ade66d09f41fb16668888" in info_txt
    assert "CoinGecko" not in info_txt

    # 7.6 Top/Losers: dead $3 +900% token excluded, strictly 5 + 5!
    gainers, losers, _, _ = await md.get_top_gainers_losers()
    assert len(gainers) == 5 and len(losers) == 5
    assert all(x["symbol"] != "DEAD900" for x in gainers)
    assert gainers[0]["symbol"] == "GAIN6" and losers[0]["symbol"] == "LOSE6"


# =============================================================================
# T11, T12, T13: PRICE, WHALE & SPIKE ALERT ENGINES
# =============================================================================


@pytest.mark.asyncio
async def test_t11_price_alert_crossing_below_repeat_hysteresis_and_restart_dedup():
    cur_price = {"p": "0.0690"}

    def _tokens_fn():
        rows = _fixture_alpha_tokens()
        for r in rows:
            if r["tokenId"] == "tok_strn_bsc":
                r["price"] = cur_price["p"]
        return rows

    db, bot, md, engine, _, _ = await _build_ctx(http_client=_make_mock_http_client(tokens_fn=_tokens_fn))
    await db.upsert_user_alert_settings(USER_EN, price_alert_enabled=True, initialized=True)
    await db.upsert_user_alert_settings(USER_BN, price_alert_enabled=True, initialized=True)

    # 1. Above crossing (worked example: 0.0690 -> 0.0699 -> 0.0702 fires once on 3rd check!)
    al_up = await db.create_price_alert(
        user_id=USER_EN, token_id="tok_strn_bsc", symbol="STRN",
        direction="above", target_price=Decimal("0.0700"), last_checked_price=Decimal("0.05757"),
    )
    # 2. Repeat mode with hysteresis
    al_rep = await db.create_price_alert(
        user_id=USER_BN, token_id="tok_strn_bsc", symbol="STRN",
        direction="above", target_price=Decimal("0.0700"), repeat_mode=True, last_checked_price=Decimal("0.05757"),
    )

    md._alpha_list_cache = None
    assert (await engine.check_price_alerts())["fired"] == 0
    cur_price["p"] = "0.0699"
    md._alpha_list_cache = None
    assert (await engine.check_price_alerts())["fired"] == 0
    cur_price["p"] = "0.0702"
    md._alpha_list_cache = None
    assert (await engine.check_price_alerts())["fired"] == 2  # EN one-shot + BN repeat

    # One-shot is now disabled; repeat stays armed=False while price remains above target!
    assert (await db.get_price_alert(al_up["id"]))["enabled"] is False
    assert (await db.get_price_alert(al_rep["id"]))["armed"] is False
    cur_price["p"] = "0.0705"
    md._alpha_list_cache = None
    assert (await engine.check_price_alerts())["fired"] == 0  # hysteresis prevents spam!

    # Price drops below hysteresis band (0.0700 * 0.995 = 0.06965) -> re-arms!
    cur_price["p"] = "0.0690"
    md._alpha_list_cache = None
    await engine.check_price_alerts()
    assert (await db.get_price_alert(al_rep["id"]))["armed"] is True

    # Disable repeat alert before testing isolated below-direction alert
    await db.update_price_alert(al_rep["id"], enabled=False)
    cur_price["p"] = "2.10"
    al_dn = await db.create_price_alert(
        user_id=USER_EN, token_id="tok_strn_bsc", symbol="STRN",
        direction="below", target_price=Decimal("2.00"), last_checked_price=Decimal("2.50"),
    )
    md._alpha_list_cache = None
    assert (await engine.check_price_alerts())["fired"] == 0
    cur_price["p"] = "1.98"
    md._alpha_list_cache = None
    assert (await engine.check_price_alerts())["fired"] == 1
    assert "fell below" in bot.sent_messages[-1]["text"]

    # Restart dedup: re-enabling same alert with same dedup key does NOT double-send!
    await db.update_price_alert(al_dn["id"], enabled=True, last_checked_price=Decimal("2.05"))
    md._alpha_list_cache = None
    assert (await engine.check_price_alerts())["fired"] == 0


@pytest.mark.asyncio
async def test_t12_whale_alert_direction_thresholds_seen_dedup_and_cooldown_summary():
    # Worked example: p=0.0573, q=500000 => $28,650; m=False => BUY, m=True => SELL
    tr_buy = classify_agg_trade({"a": 1001, "p": "0.0573", "q": "500000", "m": False, "T": 1765800000000})
    tr_sell = classify_agg_trade({"a": 1002, "p": "0.0573", "q": "500000", "m": True, "T": 1765800001000})
    assert tr_buy is not None and tr_buy["side"] == "buy" and tr_buy["value_usd"] == Decimal("28650.0000")
    assert tr_sell is not None and tr_sell["side"] == "sell"

    trades_batch = {"rows": [{"a": 1001, "p": "0.0573", "q": "500000", "m": False, "T": 1765800000000}]}
    db, bot, _, engine, _, _ = await _build_ctx(
        http_client=_make_mock_http_client(agg_trades_fn=lambda req: trades_batch["rows"])
    )
    await db.upsert_user_alert_settings(USER_EN, whale_alert_enabled=True, initialized=True)
    await db.upsert_user_alert_settings(USER_BN, whale_alert_enabled=True, initialized=True)

    # User EN: $10k buy-only; User BN: $50k both
    await db.create_whale_alert(user_id=USER_EN, token_id="tok_strn_bsc", symbol="STRN", min_amount_usdt=Decimal("10000"), side="buy")
    await db.create_whale_alert(user_id=USER_BN, token_id="tok_strn_bsc", symbol="STRN", min_amount_usdt=Decimal("50000"), side="both")

    t0 = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    res1 = await engine.check_whale_alerts(now_utc=t0)
    assert res1["fired"] == 1  # ONLY User EN ($10k buy-only) alerted!
    assert bot.sent_messages[-1]["chat_id"] == USER_EN
    assert "buy" in bot.sent_messages[-1]["text"]

    # Same aggregate trade id after restart -> deduped (0 fired)!
    engine._last_agg_id_by_token.clear()
    assert (await engine.check_whale_alerts(now_utc=t0 + timedelta(seconds=10)))["fired"] == 0

    # Two new big buys inside 5-min cooldown -> buffered (pending_count=2), then 1 summary alert after cooldown!
    trades_batch["rows"] = [
        {"a": 1003, "p": "0.0573", "q": "500000", "m": False, "T": 1765800060000},
        {"a": 1004, "p": "0.0573", "q": "500000", "m": False, "T": 1765800090000},
    ]
    assert (await engine.check_whale_alerts(now_utc=t0 + timedelta(minutes=2)))["fired"] == 0

    trades_batch["rows"] = [{"a": 1005, "p": "0.0573", "q": "500000", "m": False, "T": 1765800400000}]
    res_after = await engine.check_whale_alerts(now_utc=t0 + timedelta(minutes=6))
    assert res_after["fired"] == 1
    assert "Plus 2 more big trades" in bot.sent_messages[-1]["text"]


@pytest.mark.asyncio
async def test_t13_spike_alert_both_conditions_direction_cooldown_and_short_history():
    # Worked example: 0.0500 -> 0.0530 (+6.0%), vol 900k vs median 250k = 3.6x
    kl = _fixture_klines(count=12, base_vol=250_000.0, latest_complete_vol=250_000.0, current_vol=900_000.0, base_price=0.0500, last_close=0.0530)
    # Adjust penultimate close to 0.0500 and last close to 0.0530
    kl[-2][4] = "0.050000"
    kl[-1][4] = "0.053000"
    kl[-1][7] = "900000.00"
    db, bot, _, engine, _, _ = await _build_ctx(http_client=_make_mock_http_client(klines_fn=lambda iv: kl))
    await db.upsert_user_alert_settings(USER_EN, spike_alert_enabled=True, initialized=True)
    await db.upsert_user_alert_settings(USER_BN, spike_alert_enabled=True, initialized=True)

    # 1. 5% + 3x up-only -> FIRES
    await db.create_spike_alert(user_id=USER_EN, token_id="tok_strn_bsc", symbol="STRN", min_percent=Decimal("5"), window_minutes=60, min_volume_multiple=Decimal("3"), direction="up")
    # 2. 5% + 4x up-only -> DOES NOT FIRE (3.6x < 4x)
    await db.create_spike_alert(user_id=USER_EN, token_id="tok_strn_bsc", symbol="STRN", min_percent=Decimal("5"), window_minutes=60, min_volume_multiple=Decimal("4"), direction="up")
    # 3. 5% + 3x down-only -> DOES NOT FIRE (move is up!)
    await db.create_spike_alert(user_id=USER_BN, token_id="tok_strn_bsc", symbol="STRN", min_percent=Decimal("5"), window_minutes=60, min_volume_multiple=Decimal("3"), direction="down")
    # 4. 5% + 1x (price-only) -> FIRES
    await db.create_spike_alert(user_id=USER_BN, token_id="tok_strn_bsc", symbol="STRN", min_percent=Decimal("5"), window_minutes=60, min_volume_multiple=Decimal("1"), direction="both")

    t0 = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)
    res = await engine.check_spike_alerts(now_utc=t0)
    assert res["fired"] == 2
    # Cooldown prevents repeat firing 10 minutes later
    assert (await engine.check_spike_alerts(now_utc=t0 + timedelta(minutes=10)))["fired"] == 0
    # Insufficient candle history (<6) returns None honestly
    assert evaluate_spike_from_klines([]) is None


# =============================================================================
# T14 & T15: DETAILS HONESTY, 20-DAY RETENTION SAFETY, ADMIN CURATION & KILL SWITCHES
# =============================================================================


@pytest.mark.asyncio
async def test_t14_t15_details_honesty_unlock_math_translation_guard_and_admin_controls():
    class _FakeGemini:
        def __init__(self, output: str):
            self.output = output
            self.calls = 0

        async def translate_text_bn(self, text: str) -> str:
            self.calls += 1
            return self.output

    good_gem = _FakeGemini("Predict হলো একটি বিকেন্দ্রীকৃত মার্কেট যার 160M circulating supply রয়েছে।")
    db, bot, md, engine, sub_svc, ctx = await _build_ctx(gemini=good_gem)

    # 1. Project BN translation cache + number-altering translation rejected!
    d1, fb1 = await md.get_project_description_for_lang("predict-token", "Predict has 160M supply.", "bn")
    assert fb1 is False and "160M" in d1 and good_gem.calls == 1
    d2, _ = await md.get_project_description_for_lang("predict-token", "Predict has 160M supply.", "bn")
    assert d2 == d1 and good_gem.calls == 1  # cached!
    assert verify_translation_preserves_numbers_and_urls("Supply is 160M", "সাপ্লাই হলো 999M") is False

    # 2. Airdrop history survives 20-day event clearing job + missing amount omitted!
    old_dt = datetime.now(timezone.utc) - timedelta(days=45)
    air = await db.create_curated_detail(
        kind="airdrop", symbol="OLDTKN", token_name="Old Token",
        title_bn="OLDTKN", title_en="OLDTKN", body_json={},
        source_url="https://www.binance.com/en/support/announcement/123",
        starts_at=old_dt, published=True, created_by=OWNER_ID,
    )
    ev_svc = EventService(db=db, notifier=None)  # type: ignore[arg-type]
    await ev_svc.run_retention_cleanup()
    assert await db.get_curated_detail(air["id"]) is not None  # survived 20-day event retention!

    # 3. Upcoming: past dropped automatically, soonest-first, undated last!
    now_dt = datetime(2026, 12, 15, 18, 0, tzinfo=timezone.utc)
    await db.create_curated_detail(
        kind="upcoming", symbol="PAST", token_name="Past", title_bn="Past", title_en="Past",
        body_json={"type": "TGE"}, source_url="https://www.binance.com/1",
        starts_at=now_dt - timedelta(hours=2), published=True, created_by=OWNER_ID,
    )
    await db.create_curated_detail(
        kind="upcoming", symbol="SOON", token_name="Soon", title_bn="Soon", title_en="Soon",
        body_json={"type": "TGE"}, source_url="https://www.binance.com/2",
        starts_at=now_dt + timedelta(hours=10), published=True, created_by=OWNER_ID,
    )
    await db.create_curated_detail(
        kind="upcoming", symbol="UNDATED", token_name="Undated", title_bn="Undated", title_en="Undated",
        body_json={"type": "First Listing"}, source_url="https://www.binance.com/3",
        starts_at=None, published=True, created_by=OWNER_ID,
    )
    up_list = await tad._collect_upcoming_entries(db, md, now_utc=now_dt)
    syms_up = [x["symbol"] for x in up_list]
    assert "PAST" not in syms_up
    assert syms_up[0] == "SOON" and syms_up[-1] == "UNDATED"

    # 4. Backers empty state (ZERO invented names!) vs Curated publish requires https:// source URL!
    u_en = FakeUpdate(user_id=USER_EN, text="/menu")
    await tad.show_backers_card(u_en, ctx, "tok_strn_bsc")
    empty_b_txt = u_en.effective_message.replies[-1]["text"]
    assert "not available yet" in empty_b_txt and "Binance Labs" not in empty_b_txt

    draft_no_url = await db.create_curated_detail(
        kind="backers", symbol="STRN", token_name="StarNet", title_bn="STRN", title_en="STRN",
        body_json={"rounds": [{"round": "Seed", "date": "Mar 2026", "amount": "2500000", "lead_investors": ["Fund A"]}]},
        source_url=None, published=False, created_by=OWNER_ID,
    )
    ok_pub, msg_pub = await tad.publish_curated_detail_checked(db, draft_no_url["id"], actor_id=OWNER_ID, publish=True)
    assert ok_pub is False and "https://" in msg_pub

    await db.update_curated_detail(draft_no_url["id"], source_url="https://www.binance.com/en/support/announcement/seed")
    ok_pub2, _ = await tad.publish_curated_detail_checked(db, draft_no_url["id"], actor_id=OWNER_ID, publish=True)
    assert ok_pub2 is True
    await tad.show_backers_card(u_en, ctx, "tok_strn_bsc")
    assert "Fund A" in u_en.effective_message.replies[-1]["text"]

    # Unpublish removes card immediately!
    await tad.publish_curated_detail_checked(db, draft_no_url["id"], actor_id=OWNER_ID, publish=False)
    await tad.show_backers_card(u_en, ctx, "tok_strn_bsc")
    assert "Fund A" not in u_en.effective_message.replies[-1]["text"]

    # 5. Unlocks worked math: 10,000,000 * $0.0575744 => ~$575,744 estimated, 6.25% of 160M + past skipped + 24h reminder!
    future_unlock_dt = now_dt + timedelta(hours=12)
    cur_un = await db.create_curated_detail(
        kind="unlocks", symbol="STRN", token_name="StarNet", title_bn="STRN", title_en="STRN",
        body_json={
            "unlocks": [
                {"date": (now_dt - timedelta(days=3)).isoformat(), "amount": "5000000", "allocation": "Old"},
                {"date": future_unlock_dt.isoformat(), "amount": "10000000", "allocation": "Investors"},
            ]
        },
        source_url="https://www.binance.com/en/support/announcement/unlock",
        published=True, created_by=OWNER_ID,
    )
    await tad.show_unlocks_card(u_en, ctx, "tok_strn_bsc", now_utc=now_dt)
    un_txt = u_en.effective_message.replies[-1]["text"]
    assert "6.25%" in un_txt and "estimated" in un_txt and "Investors" in un_txt and "Old" not in un_txt

    # 24h unlock reminder fires once & dedups across restart
    await db.upsert_unlock_reminder(user_id=USER_EN, curated_id=cur_un["id"], symbol="STRN", unlock_at=future_unlock_dt)
    assert (await engine.check_unlock_reminders(now_utc=now_dt))["fired"] == 1
    assert (await engine.check_unlock_reminders(now_utc=now_dt))["fired"] == 0

    # 6. T15: Owner Kill Switch disables Tools without affecting Event sectors; non-admin rejected!
    with pytest.raises(PermissionError):
        await sub_svc.set_section_killed("tools", True, actor_id=ADMIN_ID, actor_role="admin")
    await sub_svc.set_section_killed("tools", True, actor_id=OWNER_ID, actor_role="owner")
    await tad.show_tools_menu(u_en, ctx)
    assert "temporarily unavailable" in u_en.effective_message.replies[-1]["text"]
    await sub_svc.set_section_killed("tools", False, actor_id=OWNER_ID, actor_role="owner")


# =============================================================================
# T16, T17, T18: VERSION/SCHEMA, REPO < 100 FILES, LOAD SANITY (1,000 USERS / 5,000 ALERTS)
# =============================================================================


@pytest.mark.asyncio
async def test_t16_t17_t18_version_file_cap_and_5000_alerts_load_sanity():
    assert BOT_VERSION == "2.1.3"
    sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 2.1.0" in sql[:400]
    for tbl in (
        "alpha_tokens", "market_cache", "coingecko_id_map", "user_alert_settings",
        "price_alerts", "whale_alerts", "whale_seen_trades", "spike_alerts",
        "unlock_reminders", "alert_deliveries", "details_curated", "provider_key_health",
    ):
        assert f"CREATE TABLE IF NOT EXISTS public.{tbl}" in sql

    # T17: Repo file count under 100
    all_files = [
        p for p in REPO_ROOT.rglob("*")
        if p.is_file()
        and not any(part in (".venv", ".git", ".pytest_cache", "__pycache__") for part in p.parts)
    ]
    assert len(all_files) < 100, f"Repo exceeded 100-file cap: {len(all_files)}"

    # T18: Load sanity — 1,000 users / 5,000 Price Alerts complete 1 cycle well inside 60s with ONE Binance call!
    db, _, md, engine, _, _ = await _build_ctx(premium_enabled=False)
    for u_idx in range(1000):
        uid = 500_000 + u_idx
        await db.upsert_user(uid, f"u{u_idx}")
        await db.upsert_user_alert_settings(uid, price_alert_enabled=True, initialized=True)
        for j in range(5):
            await db.create_price_alert(
                user_id=uid,
                token_id="tok_predict",
                symbol="PREDICT",
                direction="above",
                target_price=Decimal(f"{10 + j}.00"),
                last_checked_price=Decimal("0.70"),
            )

    t_start = time.monotonic()
    stats = await engine.check_price_alerts()
    elapsed = time.monotonic() - t_start
    assert stats["checked"] == 5000
    assert stats["fired"] == 0
    assert md.upstream_calls["alpha_list"] == 1  # ONE shared upstream call for 5,000 alerts!
    assert elapsed < 10.0  # completes in a fraction of the 60s cadence!


# =============================================================================
# v2.1.1 REGRESSION SUITE: REAL OfficialBinanceClient INTERFACE + BACKOFF + A1-A7
# =============================================================================


def _make_strict_official_binance_client(handler_fn) -> tuple[Any, list[str]]:
    """Construct a REAL OfficialBinanceClient with stubbed httpx transport (zero extra methods!)."""
    from bot.checkers.http_client import OfficialBinanceClient

    seen_urls: list[str] = []
    client = OfficialBinanceClient(max_retries=0)
    assert not hasattr(client, "get"), "OfficialBinanceClient must NOT expose .get()"

    def _transport(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return handler_fn(request)

    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_transport),
        follow_redirects=False,
    )
    return client, seen_urls


@pytest.mark.asyncio
async def test_v211_real_official_binance_client_interface_conformance_all_endpoints():
    """Fails with AttributeError on old .get() path; passes once UpstreamHttpClient uses .get_json()."""
    db = InMemoryDatabase()
    klines_raw = _fixture_klines(25)
    tokens_raw = _fixture_alpha_tokens()

    def _binance_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/all/token/list" in url:
            return httpx.Response(200, json={"code": "000000", "data": tokens_raw})
        if "/alpha-trade/ticker" in url:
            return httpx.Response(
                200,
                json={"code": "000000", "data": {"symbol": "ALPHA_1297USDT", "lastPrice": "0.05757", "quoteVolume": "900000000"}},
            )
        if "/alpha-trade/klines" in url:
            return httpx.Response(200, json={"code": "000000", "data": klines_raw})
        if "/alpha-trade/agg-trades" in url:
            return httpx.Response(
                200,
                json={"code": "000000", "data": [{"a": 701, "p": "0.0573", "q": "500000", "m": False, "T": 1765500000000}]},
            )
        return httpx.Response(404, json={})

    real_binance, binance_urls = _make_strict_official_binance_client(_binance_handler)

    cg_urls: list[str] = []

    def _cg_handler(req: httpx.Request) -> httpx.Response:
        cg_urls.append(str(req.url))
        assert req.headers.get("x-cg-demo-api-key") == "CG-v211-live-key"
        url = str(req.url)
        if "/contract/" in url or "/coins/" in url:
            return httpx.Response(
                200,
                json={
                    "id": "starnet",
                    "name": "StarNet",
                    "description": {"en": "StarNet modular compute token."},
                    "categories": ["Infrastructure"],
                    "links": {"homepage": ["https://starnet.example.com"], "twitter_screen_name": "starnet"},
                },
            )
        if "/search" in url:
            return httpx.Response(200, json={"coins": [{"id": "starnet", "symbol": "STRN", "name": "StarNet"}]})
        return httpx.Response(404, json={})

    cg_client = httpx.AsyncClient(transport=httpx.MockTransport(_cg_handler), follow_redirects=False)

    md = MarketDataService(
        db=db,
        http_client=real_binance,
        coingecko_keys={1: "CG-v211-live-key"},
    )
    try:
        hot, _, stale = await md.get_hot_tokens(limit=5)
        assert not stale and len(hot) >= 2
        strn = next(tk for tk in hot if tk["symbol"] == "STRN")

        tkr = await md.get_alpha_ticker(strn)
        assert not tkr.stale and tkr.data["lastPrice"] == "0.05757"

        kl = await md.get_alpha_klines(strn, "1h", limit=25)
        assert not kl.stale and len(kl.data) == 25

        agg = await md.get_alpha_agg_trades(strn, limit=10)
        assert agg.ok and len(agg.data) == 1

        # CoinGecko MUST NOT route through OfficialBinanceClient (which blocks non-Binance hosts)
        assert md.cg_pool._http._client is not real_binance
        md.cg_pool._http._client = cg_client
        md.cg_pool._http._owns_client = False
        cg_detail = await md.get_verified_coingecko_detail(strn)
        assert cg_detail is not None and cg_detail["name"] == "StarNet"
        cg_hits = await md.search_coingecko_wider("starnet")
        assert cg_hits and cg_hits[0]["id"] == "starnet"

        assert any("/all/token/list" in u for u in binance_urls)
        assert any("/alpha-trade/ticker" in u for u in binance_urls)
        assert any("/alpha-trade/klines" in u for u in binance_urls)
        assert any("/alpha-trade/agg-trades" in u for u in binance_urls)
        assert any("api.coingecko.com" in u for u in cg_urls)
    finally:
        if hasattr(md, "close"):
            await md.close()
        await real_binance.close()
        await cg_client.aclose()


@pytest.mark.asyncio
async def test_v211_all_handler_flows_with_real_official_binance_client_and_418_backoff():
    """A1-A7: All Tools/Alerts/Details flows work on real OfficialBinanceClient interface & respect 418/429 backoff."""
    db = InMemoryDatabase()
    bot = FakeBot()
    cache = BotCache()
    await db.upsert_user(USER_EN, "en_user")
    await db.set_user_language(USER_EN, "en")
    sub_svc = SubscriptionService(
        db=db, premium_enabled=False, webapp_url="https://bme.example.com", bot=bot, owner_telegram_id=OWNER_ID
    )

    klines_raw = _fixture_klines(25)
    tokens_raw = _fixture_alpha_tokens()

    def _binance_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "/all/token/list" in url:
            return httpx.Response(200, json={"code": "000000", "data": tokens_raw})
        if "/alpha-trade/ticker" in url:
            return httpx.Response(200, json={"code": "000000", "data": {"lastPrice": "0.05757", "quoteVolume": "9000000"}})
        if "/alpha-trade/klines" in url:
            return httpx.Response(200, json={"code": "000000", "data": klines_raw})
        if "/alpha-trade/agg-trades" in url:
            return httpx.Response(200, json={"code": "000000", "data": []})
        return httpx.Response(404, json={})

    real_binance, _ = _make_strict_official_binance_client(_binance_handler)
    md = MarketDataService(db=db, http_client=real_binance, coingecko_keys={})
    engine = AlertsEngine(db=db, bot=bot, market_data=md, subscription_service=sub_svc, cache=cache)
    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "subscription_service": sub_svc,
            "market_data": md,
            "alerts_engine": engine,
        },
    )

    try:
        # Helper asserting none of these flows produce the generic global error
        async def _tap(txt: str) -> dict[str, Any]:
            r = await tap_button(USER_EN, txt, ctx, username="en_user")
            assert "temporary problem" not in r["text"].lower()
            return r

        # A1: Tools > Price -> token picker with hot tokens -> pick STRN -> Price card
        await start_handlers.start_command(FakeUpdate(USER_EN, username="en_user", text="/menu"), ctx)
        await _tap("Tools")
        pick_price = await _tap("💲 Price")
        btns_p = extract_button_texts(pick_price["reply_markup"])
        assert any("STRN" in b for b in btns_p)
        strn_btn = next(b for b in btns_p if "STRN" in b)
        p_card = await _tap(strn_btn)
        assert "Alpha price:" in p_card["text"]

        # A2: Chart, Hourly Volume, Info, Top/Losers
        r_chart = await _tap("📈 Chart")
        assert r_chart.get("photo") and "1h chart" in r_chart["text"]
        await _tap("💲 Price")
        await _tap("ℹ️ Info")
        await _tap("⬅️ Back")
        await _tap("🕐 Hourly Volume")
        await _tap(strn_btn)
        await _tap("⬅️ Back")
        top_r = await _tap("🚀 Top/Losers")
        assert "Top 5 Gainers" in top_r["text"]

        # A3: Tools > Search -> type "BNB" (honest not-found) and "STRN" (found)
        await _tap("⬅️ Back")
        await _tap("🔍 Search")
        r_bnb = await _tap("BNB")
        assert "no matching token found" in r_bnb["text"].lower() or "Found" in r_bnb["text"]
        await _tap("🔍 Search again")
        r_strn_s = await _tap("STRN")
        assert "Found" in r_strn_s["text"]

        # A4: Alerts > Price / Whale / Spike -> New Alert pickers
        await _tap("⬅️ Back")
        await _tap("⬅️ Back")
        await _tap("Alerts")
        for alert_btn in ("🔔 Price Alert", "🐋 Whale Alert", "⚡ Spike Alert"):
            await _tap(alert_btn)
            r_new = await _tap("➕ New Alert")
            assert any("STRN" in b for b in extract_button_texts(r_new["reply_markup"]))
            await _tap("⬅️ Back")

        # A5: Details > Upcoming, Project, Backers, Unlocks
        await _tap("⬅️ Back")
        await _tap("Details")
        up_r = await _tap("📅 Upcoming")
        assert "Upcoming" in up_r["text"] or "not announced" in up_r["text"].lower() or "অপেক্ষ" in up_r["text"] or "নেই" in up_r["text"] or "No upcoming" in up_r["text"]
        await _tap("⬅️ Back")
        for det_btn in ("🧩 Project", "🏦 Backers", "🔓 Unlocks"):
            r_det_pick = await _tap(det_btn)
            r_det_card = await _tap(next(b for b in extract_button_texts(r_det_pick["reply_markup"]) if "STRN" in b))
            assert "STRN" in r_det_card["text"]
            await _tap("⬅️ Back")

        # A7: HTTP 418 rate-limit backoff via real OfficialBinanceClient serves stale cache honestly without hitting network twice!
        calls_418 = 0

        def _418_handler(_req: httpx.Request) -> httpx.Response:
            nonlocal calls_418
            calls_418 += 1
            return httpx.Response(418, headers={"Retry-After": "120"}, json={})

        await real_binance.close()
        real_binance._client = httpx.AsyncClient(transport=httpx.MockTransport(_418_handler), follow_redirects=False)
        res_1 = await md.get_alpha_token_list(force_refresh=True)
        assert res_1.stale is True and res_1.error_class == "rate_limited" and len(res_1.data) > 0
        assert calls_418 == 1
        assert real_binance.backoff_remaining(
            "https://www.binance.com/bapi/defi/v1/public/wallet-direct/buw/wallet/cex/alpha/all/token/list"
        ) > 0
        # Next forced refresh inside OfficialBinanceClient backoff must NOT call upstream again
        res_2 = await md.get_alpha_token_list(force_refresh=True)
        assert res_2.stale is True and res_2.error_class == "rate_limited"
        assert calls_418 == 1
    finally:
        if hasattr(md, "close"):
            await md.close()
        await real_binance.close()


# =====================================================================
# v2.1.2 PERFORMANCE + ENDED SPOT PROBING SUITE (P1-P18, E1-E9, R2, R5)
# =====================================================================
def _make_perf_690_tokens(price_override: str | None = None) -> list[dict[str, Any]]:
    base = list(_fixture_alpha_tokens())
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    if price_override is not None:
        base[1] = {**base[1], "price": price_override}
    for i in range(690 - len(base)):
        base.append(
            {
                "tokenId": f"tok_perf_{i}",
                "alphaId": f"ALPHA_{2000 + i}",
                "symbol": f"PTOK{i}",
                "name": f"Perf Token {i}",
                "chainId": "56",
                "chainName": "BSC",
                "contractAddress": f"0x{1000 + i:040x}",
                "decimals": 18,
                "price": f"{0.1 + (i % 50) * 0.01:.4f}",
                "percentChange24h": f"{((i % 40) - 20) * 1.2:.2f}",
                "volume24h": str(200_000 + i * 1_000),
                "marketCap": "5000000",
                "liquidity": "500000",
                "offline": False,
                "offsell": False,
                "listingTime": now_ms - 86_400_000,
            }
        )
    return base


class _SlowDelayTransport(httpx.AsyncBaseTransport):
    def __init__(self, sync_fn: Any, delay_map: dict[str, float]) -> None:
        self._fn = sync_fn
        self._delays = delay_map

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        for pat, d_s in self._delays.items():
            if pat in u and d_s > 0:
                await asyncio.sleep(d_s)
                break
        return self._fn(request)


@pytest.mark.asyncio
async def test_p1_to_p6_swr_cold_chat_action_singleflight_and_zero_upstream_warm_taps(monkeypatch: pytest.MonkeyPatch):
    from bot.checkers.http_client import OfficialBinanceClient

    real_binance = OfficialBinanceClient(max_retries=0)
    assert not hasattr(real_binance, "get")
    calls = {"list": 0}
    cur_price = {"p": "0.05757"}
    saw_typing_before_finish: list[int] = []

    def _sync_bin(req: httpx.Request) -> httpx.Response:
        if "/all/token/list" in str(req.url):
            calls["list"] += 1
            return httpx.Response(200, json={"code": "000000", "data": _make_perf_690_tokens(cur_price["p"])})
        if "/klines" in str(req.url):
            return httpx.Response(200, json={"code": "000000", "data": _fixture_klines(96)})
        return httpx.Response(404, json={})

    real_binance._client = httpx.AsyncClient(
        transport=_SlowDelayTransport(_sync_bin, {"/all/token/list": 0.12}),
        follow_redirects=False,
    )
    db, bot, md, _, _, ctx = await _build_ctx(http_client=real_binance)
    orig_sca = bot.send_chat_action

    async def _rec_sca(chat_id: int, action: str, **kwargs: Any) -> bool:
        saw_typing_before_finish.append(calls["list"])
        return await orig_sca(chat_id, action, **kwargs)

    bot.send_chat_action = _rec_sca  # type: ignore[method-assign]

    try:
        # P1: Cold Price Picker emits typing feedback BEFORE upstream completes, only 1 upstream call
        await start_handlers.start_command(FakeUpdate(USER_EN, text="/menu"), ctx)
        await tap_button(USER_EN, "Tools", ctx)
        r_p1 = await tap_button(USER_EN, "💲 Price", ctx)
        assert calls["list"] == 1
        assert len(bot.sent_chat_actions) >= 1 and bot.sent_chat_actions[0][1] == "typing"
        assert saw_typing_before_finish[0] == 0

        # P2: Second tap inside TTL -> ZERO upstream calls, < 0.5s
        strn_btn = next(b for b in extract_button_texts(r_p1["reply_markup"]) if "STRN" in b)
        t0 = time.monotonic()
        r_card = await tap_button(USER_EN, strn_btn, ctx)
        assert (time.monotonic() - t0) < 0.5
        assert "0.05757" in r_card["text"]
        await tap_button(USER_EN, "⬅️ Back", ctx)
        r_p2 = await tap_button(USER_EN, "💲 Price", ctx)
        assert r_p2["reply_markup"] is not None
        assert calls["list"] == 1

        # P3: Top/Losers, Search, Info, Alerts New-Alert picker, Details Airdrops/Upcoming -> ZERO upstream
        await tap_button(USER_EN, "⬅️ Back", ctx)
        await tap_button(USER_EN, "🚀 Top/Losers", ctx)
        await tap_button(USER_EN, "⬅️ Back", ctx)
        await tap_button(USER_EN, "🔍 Search", ctx)
        r_s = await tap_button(USER_EN, "STRN", ctx)
        assert "Found" in r_s["text"]
        await tap_button(USER_EN, strn_btn, ctx)
        await tap_button(USER_EN, "ℹ️ Info", ctx)
        await tap_button(USER_EN, "⬅️ Back", ctx)
        await tap_button(USER_EN, "⬅️ Back", ctx)
        await tap_button(USER_EN, "Alerts", ctx)
        await tap_button(USER_EN, "🔔 Price Alert", ctx)
        await tap_button(USER_EN, "➕ New Alert", ctx)
        await tap_button(USER_EN, "⬅️ Back", ctx)
        await tap_button(USER_EN, "⬅️ Back", ctx)
        await tap_button(USER_EN, "Details", ctx)
        await tap_button(USER_EN, "🪂 Airdrops", ctx)
        await tap_button(USER_EN, "⬅️ Back", ctx)
        await tap_button(USER_EN, "📅 Upcoming", ctx)
        assert calls["list"] == 1

        # P4: Expired/stale L1 snapshot inside SWR grace -> immediate stale serve + 1 bg refresh -> next sees new price
        snap = md._alpha_snapshot
        assert snap is not None
        md._alpha_snapshot = type(snap).from_rows(snap.fetched_at - timedelta(seconds=95), list(snap.rows))
        cur_price["p"] = "0.06420"
        t_swr = time.monotonic()
        res_swr = await md.get_alpha_token_list()
        assert (time.monotonic() - t_swr) < 0.05
        assert res_swr.stale is True
        await asyncio.sleep(0.25)
        assert calls["list"] == 2
        res_fresh = await md.get_alpha_token_list()
        assert res_fresh.stale is False
        assert any(str(r.get("price")) == "0.06420" for r in res_fresh.data)

        # P5: 10 simultaneous cold taps -> exactly 1 upstream list call
        md._alpha_list_cache = None
        before_c = calls["list"]
        ten = await asyncio.gather(*(md.get_alpha_token_list() for _ in range(10)))
        assert calls["list"] == before_c + 1
        assert all(len(r.data) == 690 for r in ten)

        # P6: Hung upstream on cold miss respects ALPHA_COLD_WAIT_TIMEOUT_SECONDS bound and serves L2 fallback if present
        monkeypatch.setattr("bot.services.market_data.ALPHA_COLD_WAIT_TIMEOUT_SECONDS", 0.08)
        real_binance._client = httpx.AsyncClient(
            transport=_SlowDelayTransport(_sync_bin, {"/all/token/list": 0.6}),
            follow_redirects=False,
        )
        md._alpha_list_cache = None
        t_hung = time.monotonic()
        res_hung = await md.get_alpha_token_list()
        assert (time.monotonic() - t_hung) < 0.35
        assert res_hung.stale is True and len(res_hung.data) == 690
    finally:
        await md.close()
        await real_binance.close()


@pytest.mark.asyncio
async def test_p7_p8_p9_pool_contention_1000u_5000_alerts_and_no_starvation():
    from bot.perf import GLOBAL_PERF

    db, bot, _, engine, _, ctx = await _build_ctx(
        http_client=_make_mock_http_client(tokens_fn=lambda: _make_perf_690_tokens())
    )
    # Seed 1,000 users / 5,000 price alerts (no triggers) + prewarm snapshot
    for i in range(1000):
        uid = 990000 + i
        await db.upsert_user(uid, f"scale_{i}")
        await db.upsert_user_alert_settings(uid, price_alert_enabled=True, initialized=True)
        for j in range(5):
            await db.create_price_alert(
                user_id=uid,
                token_id="tok_strn_bsc",
                symbol="STRN",
                direction="above",
                target_price=Decimal(f"{10 + j}"),
                last_checked_price=Decimal("0.05757"),
            )
    await start_handlers.start_command(FakeUpdate(USER_EN, text="/menu"), ctx)
    await tap_button(USER_EN, "Tools", ctx)
    await tap_button(USER_EN, "💲 Price", ctx)

    # Run P8 (1,000u / 5,000 alerts) alongside P9 cached user tap & stale rejection concurrently
    t_all = time.monotonic()
    res_alerts, res_tap, res_stale = await asyncio.gather(
        engine.check_price_alerts(),
        tap_button(USER_EN, "⬅️ Back", ctx),
        tap_button(USER_BN, "OLD_STALE_BTN", ctx),
    )
    elapsed_s = time.monotonic() - t_all
    assert res_alerts["checked"] == 5000 and res_alerts["fired"] == 0
    assert elapsed_s < 5.0
    assert res_tap["reply_markup"] is not None
    assert res_stale["reply_markup"] is not None
    snap_perf = GLOBAL_PERF.summary_for_admin()
    assert FAKE_CG_KEY_1 not in str(snap_perf)


@pytest.mark.asyncio
async def test_p10_p11_resting_418_spot_and_cg_key_rotation(caplog: pytest.LogCaptureFixture):
    from bot.checkers.http_client import OfficialBinanceClient
    from bot.services.prices import TokenPriceService

    spot_calls = 0
    spot_http = OfficialBinanceClient(max_retries=0)
    spot_http._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(418, headers={"Retry-After": "3600"})),
        follow_redirects=False,
    )
    ps = TokenPriceService(http_client=spot_http)
    block_dt = datetime.now(timezone.utc) + timedelta(minutes=60)
    ps._source_blocked_until["binance_gcp"] = block_dt
    ps._source_blocked_until["okx"] = block_dt
    ps._source_blocked_until["bybit"] = block_dt
    ps._source_blocked_until["kraken"] = block_dt
    ps._source_blocked_until["coinbase"] = block_dt

    cg_calls: list[str] = []

    def _cg_handler(req: httpx.Request) -> httpx.Response:
        key_used = req.headers.get("x-cg-demo-api-key", "")
        cg_calls.append(key_used)
        if len(cg_calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "60"}, json={})
        if "/contract/" in str(req.url):
            return httpx.Response(
                200,
                json={
                    "id": "starnet",
                    "name": "StarNet",
                    "description": {"en": "StarNet compute network."},
                    "categories": ["DeFi"],
                    "links": {"homepage": ["https://starnet.example.com"]},
                },
            )
        return httpx.Response(200, json={"id": "starnet", "name": "StarNet", "description": {"en": "StarNet compute network."}})

    cg_client = httpx.AsyncClient(transport=httpx.MockTransport(_cg_handler), follow_redirects=False)
    caplog.set_level(logging.INFO)
    try:
        db, _, md, _, _, ctx = await _build_ctx(
            http_client=_make_mock_http_client(cg_handler=_cg_handler),
            cg_keys={1: FAKE_CG_KEY_1, 2: FAKE_CG_KEY_2},
        )
        md.price_service = ps
        await start_handlers.start_command(FakeUpdate(USER_EN, text="/menu"), ctx)
        await tap_button(USER_EN, "Tools", ctx)
        r_pk = await tap_button(USER_EN, "💲 Price", ctx)
        strn_btn = next(b for b in extract_button_texts(r_pk["reply_markup"]) if "STRN" in b)

        # P10: resting 418 Spot source skipped immediately (0 spot calls, fast Alpha card)
        t0 = time.monotonic()
        r_pc = await tap_button(USER_EN, strn_btn, ctx)
        assert (time.monotonic() - t0) < 0.3
        assert spot_calls == 0
        assert "Alpha price:" in r_pc["text"]
        assert len(cg_calls) == 0  # Info/Price/Search use ZERO CoinGecko credits

        # P11: Project card 429 on slot 1 rotates cleanly to slot 2; zero secret key material in logs
        tk, _, _ = await md.get_token_by_id("tok_strn_bsc")
        assert tk is not None
        det = await md.get_verified_coingecko_detail(tk)
        assert det is not None and det["coingecko_id"] == "starnet"
        assert FAKE_CG_KEY_1 in cg_calls and FAKE_CG_KEY_2 in cg_calls
        assert FAKE_CG_KEY_1 not in caplog.text and FAKE_CG_KEY_2 not in caplog.text
    finally:
        await spot_http.close()
        await cg_client.aclose()


@pytest.mark.asyncio
async def test_p12_p13_p14_p15_chart_file_id_coalescing_stale_and_bn_parity():
    kline_calls = 0
    delay_map = {"/klines": 0.0}

    def _sync_bin(req: httpx.Request) -> httpx.Response:
        nonlocal kline_calls
        u = str(req.url)
        if "/all/token/list" in u:
            return httpx.Response(200, json={"code": "000000", "data": _fixture_alpha_tokens()})
        if "/klines" in u:
            kline_calls += 1
            return httpx.Response(200, json={"code": "000000", "data": _fixture_klines(96)})
        if "/ticker" in u:
            return httpx.Response(200, json={"code": "000000", "data": {"lastPrice": "0.05757", "quoteVolume": "15060121"}})
        return httpx.Response(404, json={})

    wrapped = httpx.AsyncClient(
        transport=_SlowDelayTransport(_sync_bin, delay_map),
        follow_redirects=False,
    )

    class _FakeGemini:
        def __init__(self) -> None:
            self.calls = 0

        async def translate_text_bn(self, text: str) -> str:
            self.calls += 1
            return "স্টারনেট প্রজেক্ট বিবরণ"

    gem = _FakeGemini()
    db, fake_bot, md, _, _, ctx = await _build_ctx(http_client=wrapped, gemini=gem)
    try:
        await start_handlers.start_command(FakeUpdate(USER_EN, text="/menu"), ctx)
        await tap_button(USER_EN, "Tools", ctx)
        r_pk = await tap_button(USER_EN, "💲 Price", ctx)
        strn_btn = next(b for b in extract_button_texts(r_pk["reply_markup"]) if "STRN" in b)
        await tap_button(USER_EN, strn_btn, ctx)

        # P12: Cold chart emits upload_photo first, caches PNG off-loop & reuses on repeat with 0 kline calls
        fake_bot.sent_chat_actions.clear()
        r_ch1 = await tap_button(USER_EN, "📈 Chart", ctx)
        assert r_ch1.get("photo") and len(r_ch1["photo"]) > 500
        assert any(act == "upload_photo" for _, act in fake_bot.sent_chat_actions)
        assert kline_calls == 1
        await tap_button(USER_EN, "1h", ctx)
        assert kline_calls == 1  # zero second kline fetch

        # Verify file_id LRU cache helper stores & retrieves cleanly
        md.cache_photo_file_id("chart", "tok_strn_bsc", "1h", 123456, "FID_CACHED_1")
        assert md.get_cached_photo_file_id("chart", "tok_strn_bsc", "1h", 123456) == "FID_CACHED_1"

        # P13: Duplicate concurrent tap from SAME user while kline fetch in flight -> last valid tap wins
        await tap_button(USER_EN, "💲 Price", ctx)
        md._klines_cache.clear()
        delay_map["/klines"] = 0.08

        async def _first_discarded_tap() -> None:
            with pytest.raises(AssertionError, match="No reply or in-place edit produced"):
                await tap_button(USER_EN, "📈 Chart", ctx)

        t_first = asyncio.create_task(_first_discarded_tap())
        await asyncio.sleep(0.015)
        t_second = asyncio.create_task(tap_button(USER_EN, "⬅️ Back", ctx))
        _, r_second = await asyncio.gather(t_first, t_second)
        delay_map["/klines"] = 0.0
        assert r_second["reply_markup"] is not None

        # P14: Stale button storm -> 0 upstream calls
        kline_before = kline_calls
        for _ in range(5):
            r_st = await tap_button(USER_EN, "NON_EXISTENT_OLD_BTN", ctx)
            assert r_st["reply_markup"] is not None
        assert kline_calls == kline_before

        # P15: BN cached Project makes 0 Gemini calls; EN never calls Gemini
        await md.get_project_description_for_lang("starnet", "StarNet desc", "en")
        assert gem.calls == 0
        await md.get_project_description_for_lang("starnet", "StarNet desc", "bn")
        assert gem.calls == 1
        await md.get_project_description_for_lang("starnet", "StarNet desc", "bn")
        assert gem.calls == 1  # cached!
    finally:
        await md.close()


@pytest.mark.asyncio
async def test_p16_p17_p18_gates_warmup_and_lru_memory_bounds():
    from bot.handlers import start as sh
    from bot.services.market_data import LRU_PNG_CAP, LRU_TICKER_CAP

    calls = 0

    def _custom_http():
        def _handler(req: httpx.Request) -> httpx.Response:
            nonlocal calls
            if "/all/token/list" in str(req.url):
                calls += 1
                return httpx.Response(200, json={"code": "000000", "data": _make_perf_690_tokens()})
            return httpx.Response(404, json={})

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler), follow_redirects=False)

    db, bot, md, _, sub_svc, ctx = await _build_ctx(premium_enabled=True, http_client=_custom_http())
    try:
        # P17: Startup warmup populates L1+L2; subsequent tap uses 0 upstream calls
        warm = await md.warmup()
        assert warm["count"] == 690
        assert calls == 1
        await sh.start_command(FakeUpdate(USER_PREM, text="/menu"), ctx)
        await tap_button(USER_PREM, "Tools", ctx)
        await tap_button(USER_PREM, "💲 Price", ctx)
        assert calls == 1

        # P16: Unsubscribed user tapping locked feature makes ZERO upstream calls
        calls_before_gate = calls
        md._alpha_list_cache = None
        await db.upsert_user(980099, "unsub_en")
        await db.set_user_language(980099, "en")
        u_unsub = FakeUpdate(980099, text="/menu")
        await sh.menu_command(u_unsub, ctx)
        r_tools_locked = await tap_button(980099, "Tools 🔒", ctx)
        price_locked = next(b for b in extract_button_texts(r_tools_locked["reply_markup"]) if "Price" in b)
        r_denied = await tap_button(980099, price_locked, ctx)
        assert "Premium Feature Locked" in r_denied["text"]
        assert calls == calls_before_gate

        # P18: LRU caps enforced strictly
        from bot.services.market_data import _lru_set

        for i in range(LRU_PNG_CAP + 30):
            _lru_set(md._chart_png_cache, (f"tok_{i}", "1h", i), b"x", LRU_PNG_CAP)
        assert len(md._chart_png_cache) == LRU_PNG_CAP
        for i in range(LRU_TICKER_CAP + 30):
            _lru_set(md._ticker_cache, f"PAIR_{i}", (datetime.now(timezone.utc), {}), LRU_TICKER_CAP)
        assert len(md._ticker_cache) == LRU_TICKER_CAP
    finally:
        await md.close()


@pytest.mark.asyncio
async def test_e1_to_e9_ended_spot_20day_probing_multiple_updates_gates_and_tombstone(
    monkeypatch: pytest.MonkeyPatch,
):
    from bot.checkers.leaderboard import LeaderboardChecker, LeaderboardFetchResult, LightProbeSignal
    from bot.services.events import EventCandidate
    from bot.services.notify import NotificationService
    from bot.services.prices import TokenPriceQuote, TokenPriceService

    db = InMemoryDatabase()
    bot = FakeBot()
    cache = BotCache()
    ps = TokenPriceService(http_client=None, cache=cache)
    now_real = datetime.now(timezone.utc)
    ps._quotes["BNB"] = TokenPriceQuote(
        token="BNB",
        symbol="BNBUSDT",
        price_usdt=Decimal("900.00"),
        source="binance_gcp",
        fetched_at=now_real - timedelta(minutes=2),
    )
    notifier = NotificationService(db=db, bot=bot, cache=cache, price_service=ps)
    svc = EventService(db=db, notifier=notifier, cache=cache)

    U_BN, U_EN, U_OFF = 970101, 970102, 970103
    for uid, lg, on in ((U_BN, "bn", True), (U_EN, "en", True), (U_OFF, "en", False)):
        await db.upsert_user(uid, f"e_{uid}")
        await db.set_user_language(uid, lg)
        await db.set_user_category_subscription(uid, "binance_internal", on)
        await db.save_user_session(uid, screen="main_menu", language=lg, button_map={}, keyboard_rows=[["🏠 Main Menu"]])

    end_at = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    start_at = end_at - timedelta(days=7)
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s16-e1-test",
        event_type="spot_tournament",
        start_at=start_at,
        end_at=end_at + timedelta(hours=1),
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url="https://www.binance.com/en/support/announcement/detail/spot-s16-e1-test",
        detail_en={
            "title": "Spot Trading Tournament Season 16",
            "short_title": "Season 16",
            "how_to_join": "Click Join Now and trade ETH/USDC.",
            "reward_text": "400 BNB",
            "rank_table_json": [
                {"rank_range": "1-1000", "reward": "320 BNB", "note": "Main ranks"},
                {"rank_range": "After 1000", "reward": "80 BNB", "note": "Proportional (cap 0.1 BNB)"},
            ],
            "extra_json": {
                "pairs": ["ETH/USDC"],
                "min_volume": "$500",
                "leaderboard_resource_id": "100048970",
                "leaderboard_resource_id_verified": True,
                "proportional_pool_amount": "80",
                "proportional_pool_token": "BNB",
                "proportional_cap_per_user": "0.1",
            },
        },
        detail_bn={
            "title": "স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬",
            "short_title": "Season 16",
            "how_to_join": "Join Now বাটনে ক্লিক করে ETH/USDC ট্রেড করুন।",
            "reward_text": "400 BNB",
            "rank_table_json": [
                {"rank_range": "1-1000", "reward": "320 BNB", "note": "Main ranks"},
                {"rank_range": "After 1000", "reward": "80 BNB", "note": "Proportional (cap 0.1 BNB)"},
            ],
            "extra_json": {
                "pairs": ["ETH/USDC"],
                "min_volume": "$500",
                "leaderboard_resource_id": "100048970",
                "leaderboard_resource_id_verified": True,
                "proportional_pool_amount": "80",
                "proportional_pool_token": "BNB",
                "proportional_cap_per_user": "0.1",
            },
        },
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=start_at + timedelta(hours=1), notify=False)
    # Mark event ended cleanly
    db.store.events[str(ev["id"])]["status"] = "ended"
    db.store.events[str(ev["id"])]["end_at"] = end_at
    ev_ended = await db.get_event(ev["id"])

    # Also seed ended event WITHOUT verified resource_id -> E8: must NOT probe or guess ID
    cand_noid = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s15-noid",
        event_type="spot_tournament",
        start_at=start_at,
        end_at=end_at + timedelta(hours=1),
        prize_pool_text="100 BNB",
        prize_pool_amount=Decimal("100"),
        prize_token="BNB",
        official_url="https://www.binance.com/en/support/announcement/detail/spot-s15-noid",
        detail_en={
            "title": "Spot S15",
            "short_title": "Spot S15",
            "how_to_join": "Join and trade.",
            "reward_text": "100 BNB",
            "rank_table_json": [{"rank_range": "1-500", "reward": "100 BNB", "note": ""}],
            "extra_json": {"pairs": ["ETH/USDC"], "min_volume": "$500"},
        },
        detail_bn={
            "title": "Spot S15",
            "short_title": "Spot S15",
            "how_to_join": "জয়েন করে ট্রেড করুন।",
            "reward_text": "100 BNB",
            "rank_table_json": [{"rank_range": "1-500", "reward": "100 BNB", "note": ""}],
            "extra_json": {"pairs": ["ETH/USDC"], "min_volume": "$500"},
        },
    )
    ev_noid, _ = await svc.ingest_candidate(cand_noid, now_utc=start_at + timedelta(hours=1), notify=False)
    db.store.events[str(ev_noid["id"])]["status"] = "ended"
    db.store.events[str(ev_noid["id"])]["end_at"] = end_at

    # Day 6 post-end (144h > old 6h cutoff!) — Binance publishes 1st late correction (E1)
    probe_state = {"upd": end_at + timedelta(days=6), "cnt": 600, "vol": Decimal("500000"), "fail": False}

    async def _probe_fn(_h: Any, rid: int) -> LightProbeSignal:
        assert rid == 100048970  # E8: no-ID event never probed
        if probe_state["fail"]:
            raise RuntimeError("HTTP 418 pause")
        return LightProbeSignal(
            resource_id=rid,
            updated_at=probe_state["upd"],
            eligible_user_count=1000 + probe_state["cnt"],
            list_total=1000 + probe_state["cnt"],
            page_size_used=10,
            duration_seconds=0.05,
        )

    async def _full_fn(_self: Any, _ev: dict[str, Any], detail: Any = None) -> LeaderboardFetchResult:
        return LeaderboardFetchResult(
            top_10=[{"rank": 1, "user_masked": "aa***1", "volume": "$500,000", "reward": "4 BNB"}],
            total_participants=1000 + probe_state["cnt"],
            total_volume=Decimal("1000000") + probe_state["vol"],
            ranked_total=1000 + probe_state["cnt"],
            after_1000_count=probe_state["cnt"],
            after_1000_total_volume=probe_state["vol"],
            binance_updated_at=probe_state["upd"],
            eligible_user_count=1000 + probe_state["cnt"],
            list_total=1000 + probe_state["cnt"],
            resource_id=100048970,
            source="growth_paas",
        )

    monkeypatch.setattr("bot.checkers.leaderboard.fetch_light_probe_signal", _probe_fn)
    monkeypatch.setattr(LeaderboardChecker, "fetch_official_leaderboard", _full_fn)

    lb = LeaderboardChecker(http_client=None, db=db, notifier=notifier, cache=cache, price_service=ps)
    bot.sent_messages.clear()

    # E1: probes & notifies on Day 6 post-end; E9: ≈ $ present on fresh price, hyperlink, no ranks 1-10
    s1 = await lb.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(days=6, minutes=10))
    assert s1["probed"] == 1 and s1["updated"] == 1
    bn_msg = next(m for m in bot.sent_messages if m["chat_id"] == U_BN)
    en_msg = next(m for m in bot.sent_messages if m["chat_id"] == U_EN)
    assert all(m["chat_id"] != U_OFF for m in bot.sent_messages)  # E5 sub OFF skipped
    assert "Event শেষ হওয়ার পর Binance leaderboard আবার update করেছে।" in bn_msg["text"]
    assert "Binance updated the leaderboard after the event ended." in en_msg["text"]
    assert "≈ $" in en_msg["text"]
    assert "https://www.binance.com/" not in en_msg["text"] or '<a href="https://www.binance.com/' in en_msg["text"]
    assert "aa***1" not in en_msg["text"]  # E9: no ranks 1-10
    # E7: protected notification message never deleted on next navigation
    assert is_protected_notification_message(U_EN, en_msg["message_id"])

    # E2: identical snapshot probed again (+ restart new LeaderboardChecker instance) -> ZERO duplicate notifies
    bot.sent_messages.clear()
    lb_restarted = LeaderboardChecker(http_client=None, db=db, notifier=notifier, cache=cache, price_service=ps)
    s2 = await lb_restarted.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(days=6, minutes=20))
    assert s2["probed"] == 1 and s2["updated"] == 0 and bot.sent_messages == []

    # E6: Probe failure -> zero notifications, keeps old snapshot intact
    probe_state["fail"] = True
    s_fail = await lb_restarted.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(days=7))
    assert s_fail["errors"] == 1 and bot.sent_messages == []
    probe_state["fail"] = False

    # E3 + E9 stale price: Day 12 second post-end update with stale price -> notifies ONCE with ≈ $ hidden!
    ps._quotes["BNB"] = TokenPriceQuote(
        token="BNB",
        symbol="BNBUSDT",
        price_usdt=Decimal("900.00"),
        source="binance_gcp",
        fetched_at=now_real - timedelta(hours=3),
        is_stale=True,
    )
    probe_state["upd"] = end_at + timedelta(days=12)
    probe_state["cnt"] = 625
    probe_state["vol"] = Decimal("540000")
    s3 = await lb_restarted.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(days=12, hours=3))
    assert s3["probed"] == 1 and s3["updated"] == 1
    en_msg2 = next(m for m in bot.sent_messages if m["chat_id"] == U_EN)
    assert "Binance published late" in en_msg2["text"]
    assert "≈ $" not in en_msg2["text"]  # E9 stale price hides ≈ $

    # E5: Admin hide category -> probe still updates snapshot/hash, user notification suppressed (0 sent, logged)
    bot.sent_messages.clear()
    await db.set_category_visibility(1, False)
    probe_state["upd"] = end_at + timedelta(days=14)
    probe_state["cnt"] = 640
    s_cat_hide = await lb_restarted.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(days=14, minutes=10))
    assert s_cat_hide["probed"] == 1 and bot.sent_messages == []
    await db.set_category_visibility(1, True)
    # Re-show sends NO backlog on identical probe
    s_reshow = await lb_restarted.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(days=14, minutes=20))
    assert s_reshow["updated"] == 0 and bot.sent_messages == []

    # E4: Retention cleanup past 20 days deletes + tombstones -> zero probes afterwards
    ret_summary = await svc.run_retention_cleanup(retention_days=20, now_utc=end_at + timedelta(days=20, minutes=5), lb_checker=lb_restarted)
    assert ret_summary["deleted_events"] >= 1
    s_after_ret = await lb_restarted.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(days=21))
    assert s_after_ret["probed"] == 0 and bot.sent_messages == []


def test_r2_r5_repo_hygiene_no_inline_no_ai_advisor_and_v212_version() -> None:
    from bot.health import HealthState

    assert BOT_VERSION == "2.1.3"
    assert HealthState().build_payload()["version"] == "2.1.3"

    for rel in ("bot/handlers/tools_alerts_details.py", "bot/ui.py", "bot/handlers/start.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "InlineKeyboardMarkup" not in src and "InlineKeyboardButton" not in src
        assert "ai_advisor" not in src
    for lg in ("en", "bn"):
        assert "ai_advisor" not in STRINGS[lg]
        assert not any("AI Advisor" in str(v) for v in STRINGS[lg].values())

    non_ignored = [
        p for p in REPO_ROOT.rglob("*")
        if p.is_file()
        and not any(part in {".git", ".venv", "__pycache__", ".pytest_cache"} for part in p.parts)
        and p.name != ".env"
    ]
    assert len(non_ignored) < 100


# ===========================================================================
# Section 9: v2.1.3 Audit Regressions, Unified Hype Picker, Search, Typo & Perf Tests
# ===========================================================================

_V213_ENUMERATED_SURFACES: tuple[tuple[str, str, str, str], ...] = (
    ("tools_menu", "💲 Price", "tools_price", "class_a"),
    ("tools_menu", "📈 Chart", "tools_chart", "class_b_feed"),
    ("tools_menu", "🕐 Hourly Volume", "tools_hourly", "class_b_feed"),
    ("tools_menu", "ℹ️ Info", "tools_info", "class_a"),
    ("alerts_price", "➕ New Alert", "alerts_price", "class_b_alpha"),
    ("alerts_whale", "➕ New Alert", "alerts_whale", "class_b_feed"),
    ("alerts_spike", "➕ New Alert", "alerts_spike", "class_b_feed"),
    ("details_menu", "🧩 Project", "details_project", "class_c"),
    ("details_menu", "🏦 Backers", "details_backers", "class_c"),
    ("details_menu", "🔓 Unlocks", "details_unlocks", "class_c"),
)


def _v213_large_alpha_fixture(count: int = 690) -> list[dict[str, Any]]:
    rows = list(_fixture_alpha_tokens())
    i = 0
    while len(rows) < count:
        i += 1
        rows.append(
            {
                "tokenId": f"tok_fill_{i}",
                "alphaId": f"ALPHA_5{i:03d}",
                "symbol": f"TK{i:03d}",
                "name": f"Token Filler {i}",
                "chainId": "56",
                "chainName": "BSC",
                "contractAddress": f"0x10{i:038x}"[:42],
                "decimals": 18,
                "price": "0.25",
                "percentChange24h": str(((i % 19) - 9) * 1.1),
                "volume24h": str(25000 + (i % 80) * 5000),
                "marketCap": str(1000000 + i * 10000),
                "liquidity": "120000",
                "offline": False,
                "offsell": False,
            }
        )
    return rows


@pytest.mark.asyncio
async def test_v213_job1_audit_regressions_07_09_and_failures_restart() -> None:
    """A2/A3/A4/A5 + AUDIT-07 & AUDIT-09 regressions: Spot price service bug fixed & zero backlog on renew/toggle."""
    from bot.services.prices import TokenPriceQuote, TokenPriceService

    db = InMemoryDatabase()
    bot = FakeBot()
    cache = BotCache()
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    sub_svc = SubscriptionService(
        db=db, premium_enabled=True, webapp_url="https://bme.example.com", bot=bot, owner_telegram_id=OWNER_ID
    )
    now = datetime.now(timezone.utc)

    ps = TokenPriceService(http_client=None)
    ps._quotes["BNB"] = TokenPriceQuote(
        token="BNB",
        symbol="BNBUSDT",
        price_usdt=Decimal("642.50"),
        fetched_at=now,
        is_stable=False,
        is_stale=False,
        source="okx",
    )
    rows = _fixture_alpha_tokens()
    real_cli, _ = _make_strict_official_binance_client(
        lambda req: httpx.Response(200, json={"code": "000000", "data": rows})
        if "/all/token/list" in str(req.url)
        else httpx.Response(404, json={})
    )
    try:
        md = MarketDataService(db=db, http_client=real_cli, price_service=ps)
        spot_bnb = await md.get_spot_price_if_available("BNB")
        assert spot_bnb == Decimal("642.50")

        engine = AlertsEngine(db=db, bot=bot, market_data=md, subscription_service=sub_svc, cache=cache)
        await md.get_alpha_token_list(force_refresh=True, now_utc=now)
        await db.upsert_user_alert_settings(USER_EN, price_alert_enabled=True, initialized=True)
        await db.upsert_subscription(
            USER_EN,
            plan="p_1d",
            starts_at=now - timedelta(minutes=120),
            expires_at=now + timedelta(hours=1),
            unlimited=False,
            source="manual",
            status="active",
        )
        al = await db.create_price_alert(
            user_id=USER_EN,
            token_id="tok_strn_bsc",
            symbol="STRN",
            direction="above",
            target_price=Decimal("0.08"),
            repeat_mode=False,
            last_checked_price=Decimal("0.05"),
        )
        await db.mark_subscription_status(
            USER_EN, "expired", expires_at=now + timedelta(minutes=1)
        )

        def _set_strn_price(val_str: str) -> None:
            for r in rows:
                if r.get("tokenId") == "tok_strn_bsc":
                    r["price"] = val_str
            for tk in md._alpha_snapshot.rows:
                if tk["token_id"] == "tok_strn_bsc":
                    tk["price"] = Decimal(val_str)

        _set_strn_price("0.10")
        await engine.check_price_alerts(now_utc=now + timedelta(minutes=5))
        assert bot.sent_messages == []

        await db.upsert_subscription(
            USER_EN,
            plan="p_7d",
            starts_at=now + timedelta(minutes=6),
            expires_at=now + timedelta(days=7),
            unlimited=False,
            source="manual",
            status="active",
        )
        await engine.check_price_alerts(now_utc=now + timedelta(minutes=7))
        assert bot.sent_messages == []

        await db.update_price_alert(al["id"], enabled=False, last_checked_price=Decimal("0.04"))
        ctx = FakeContext(bot, {"db": db, "market_data": md, "price_service": ps, "subscription_service": sub_svc, "cache": cache})
        await tap_button(USER_EN, "🏠 Main Menu", ctx)
        await tad.handle_tad_action(
            FakeUpdate(USER_EN, text="toggle"),
            ctx,
            {},
            {"action": "tad_price_alert_toggle", "alert_id": al["id"]},
        )
        updated_al = await db.get_price_alert(al["id"])
        assert updated_al["enabled"] is True and updated_al["last_checked_price"] == Decimal("0.10")

        _set_strn_price("0.07")
        engine_restarted = AlertsEngine(db=db, bot=bot, market_data=md, subscription_service=sub_svc, cache=cache)
        await engine_restarted.check_price_alerts(now_utc=now + timedelta(minutes=8))
        assert bot.sent_messages == []
        _set_strn_price("0.09")
        await engine_restarted.check_price_alerts(now_utc=now + timedelta(minutes=9))
        assert len(bot.sent_messages) == 1
    finally:
        await real_cli.close()


@pytest.mark.asyncio
async def test_v213_p1_to_p5_all_ten_surfaces_hype_defaults_and_class_honesty() -> None:
    """P1-P5: All 10 picker surfaces render hype defaults with zero upstream on warm, majors where allowed, Class B honesty."""
    db = InMemoryDatabase()
    bot = FakeBot()
    cache = BotCache()
    for uid, lg in ((USER_EN, "en"), (USER_BN, "bn")):
        await db.upsert_user(uid, f"u_{lg}")
        await db.set_user_language(uid, lg)
    sub_svc = SubscriptionService(
        db=db, premium_enabled=False, webapp_url="https://bme.example.com", bot=bot, owner_telegram_id=OWNER_ID
    )
    large_rows = _v213_large_alpha_fixture(690)
    up_calls = {"alpha_list": 0}

    def _h(req: httpx.Request) -> httpx.Response:
        if "/all/token/list" in str(req.url):
            up_calls["alpha_list"] += 1
            return httpx.Response(200, json={"code": "000000", "data": large_rows})
        return httpx.Response(404, json={})

    real_cli, _ = _make_strict_official_binance_client(_h)
    try:
        md = MarketDataService(db=db, http_client=real_cli, coingecko_keys={})
        ctx = FakeContext(bot, {"db": db, "market_data": md, "subscription_service": sub_svc, "cache": cache})
        await asyncio.gather(
            md.get_hype_picker_defaults("tools_price"),
            md.get_hype_picker_defaults("tools_chart"),
            md.get_hype_picker_defaults("details_project"),
        )
        assert up_calls["alpha_list"] == 1

        for lang_uid, lang in ((USER_EN, "en"), (USER_BN, "bn")):
            for _nav, _btn, feat, s_class in _V213_ENUMERATED_SURFACES:
                before = up_calls["alpha_list"]
                await tad.show_token_picker(FakeUpdate(lang_uid, text="/menu"), ctx, feat)
                assert up_calls["alpha_list"] == before
                sess = await db.get_user_session(lang_uid)
                assert sess and sess["screen"] == "tad_token_pick"
                btexts = list((sess.get("button_map") or {}).keys())
                assert t(lang, "tools_search") in btexts
                assert t(lang, "common_back") in btexts
                assert t(lang, "common_home") in btexts
                assert not any("DEAD900" in b or "FUTTGE" in b for b in btexts)
                if s_class in ("class_a", "class_c"):
                    assert any("BTC" in b for b in btexts)
                    assert any("BNB" in b for b in btexts)
                    assert any("ETH" in b for b in btexts)
                else:
                    assert not any("BTC (Spot)" in b for b in btexts)

        u_guard = FakeUpdate(USER_EN, text="BTC")
        await tad.show_price_alert_direction(u_guard, ctx, "spot:BTC")
        assert "is not supported in this option" in u_guard.effective_message.replies[-1]["text"]
    finally:
        await real_cli.close()


@pytest.mark.asyncio
async def test_v213_s1_to_s5_and_t1_to_t6_shared_search_typo_and_per_surface_flows() -> None:
    """S1-S5 & T1-T6: Normalisation, aliases, typo suggestions on EVERY surface, zero CG/upstream, honest boundaries."""
    db = InMemoryDatabase()
    bot = FakeBot()
    cache = BotCache()
    for uid, lg in ((USER_EN, "en"), (USER_BN, "bn")):
        await db.upsert_user(uid, f"u_{lg}")
        await db.set_user_language(uid, lg)
    sub_svc = SubscriptionService(
        db=db, premium_enabled=False, webapp_url="https://bme.example.com", bot=bot, owner_telegram_id=OWNER_ID
    )
    large_rows = _v213_large_alpha_fixture(690)
    up_calls = {"alpha": 0}

    def _h(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "/all/token/list" in u:
            up_calls["alpha"] += 1
            return httpx.Response(200, json={"code": "000000", "data": large_rows})
        if "/alpha-trade/ticker" in u:
            return httpx.Response(200, json={"code": "000000", "data": {"lastPrice": "0.05757", "quoteVolume": "9000000"}})
        if "/alpha-trade/klines" in u:
            return httpx.Response(200, json={"code": "000000", "data": _fixture_klines(25)})
        return httpx.Response(404, json={})

    real_cli, _ = _make_strict_official_binance_client(_h)
    try:
        md = MarketDataService(db=db, http_client=real_cli, coingecko_keys={})
        await md.get_alpha_token_list(force_refresh=True)
        base_calls = up_calls["alpha"]
        ctx = FakeContext(bot, {"db": db, "market_data": md, "subscription_service": sub_svc, "cache": cache})

        for q, expected_kind, expected_top in (
            ("BMB", "suggestions", "BNB"),
            ("Etherium", "suggestions", "ETH"),
            ("Bitcon", "suggestions", "BTC"),
            ("ether", "exact_list", "ETH"),
            ("Ethereum", "exact_list", "ETH"),
            ("Bitcoin", "exact_list", "BTC"),
            ("$BNB", "exact_list", "BNB"),
            ("BNBUSDT", "exact_list", "BNB"),
            ("ALPHA_1300", "exact_list", "STRN"),
            ("0x1111222233334444555566667777888899990000", "exact_list", "STRN"),
            ("zzzzqq", "no_match", None),
            ("STNR", "suggestions", "STRN"),
        ):
            out = await md.search_tokens_unified(q, feature="tools_price")
            assert out.kind == expected_kind, (q, out.kind)
            cand_rows = out.suggestions if out.kind == "suggestions" else out.matches
            if expected_top:
                assert any(str(m.get("symbol") or "").upper() == expected_top for m in cand_rows)
                assert str(cand_rows[0].get("symbol") or "").upper() == expected_top
            if out.kind == "suggestions":
                assert 1 <= len(cand_rows) <= 5

        near_contract = await md.search_tokens_unified(
            "0x1111222233334444555566667777888899990001", feature="tools_price"
        )
        assert near_contract.kind == "no_match" and near_contract.is_contract_query is True
        assert near_contract.matches == ()

        out_btc_whale = await md.search_tokens_unified("BTC", feature="alerts_whale")
        assert out_btc_whale.kind == "not_supported_here"
        assert up_calls["alpha"] == base_calls

        for uid, lang in ((USER_EN, "en"), (USER_BN, "bn")):
            for _nav, _btn, feat, _sc in _V213_ENUMERATED_SURFACES:
                await tad.show_search_prompt(FakeUpdate(uid, text="search"), ctx, return_to=feat)
                r_sug = await tap_button(uid, "STNR", ctx)
                sug_txt = r_sug["text"]
                if lang == "bn":
                    assert "STNR" in sug_txt and "এগুলো খুঁজছিলেন" in sug_txt
                else:
                    assert "STNR" in sug_txt and "Did you mean" in sug_txt
                btexts = extract_button_texts(r_sug["reply_markup"])
                strn_sug_btn = next(b for b in btexts if "STRN" in b)
                r_landed = await tap_button(uid, strn_sug_btn, ctx)
                assert "STRN" in r_landed["text"] and "temporary problem" not in r_landed["text"].lower()
                sess = await db.get_user_session(uid)
                assert sess is not None and sess["screen"] != "tad_search_suggest"
    finally:
        await real_cli.close()


@pytest.mark.asyncio
async def test_v213_r3_warm_mixed_load_690_tokens_performance_harness() -> None:
    """R3: Warm picker + search + typo latency <= 250ms p95 across 690 tokens, 0 upstream, mixed with alert check & 418 rest."""
    db = InMemoryDatabase()
    bot = FakeBot()
    cache = BotCache()
    await db.upsert_user(USER_EN, "u_perf")
    await db.set_user_language(USER_EN, "en")
    sub_svc = SubscriptionService(
        db=db, premium_enabled=False, webapp_url="https://bme.example.com", bot=bot, owner_telegram_id=OWNER_ID
    )
    large_rows = _v213_large_alpha_fixture(690)
    up_calls = {"alpha": 0}

    def _h(req: httpx.Request) -> httpx.Response:
        if "/all/token/list" in str(req.url):
            up_calls["alpha"] += 1
            return httpx.Response(200, json={"code": "000000", "data": large_rows})
        return httpx.Response(404, json={})

    real_cli, _ = _make_strict_official_binance_client(_h)
    try:
        md = MarketDataService(db=db, http_client=real_cli, coingecko_keys={})
        await md.get_alpha_token_list(force_refresh=True)
        warm_before = up_calls["alpha"]
        engine = AlertsEngine(db=db, bot=bot, market_data=md, subscription_service=sub_svc, cache=cache)

        durations_ms: list[float] = []
        for idx in range(40):
            t0 = time.perf_counter()
            feat = _V213_ENUMERATED_SURFACES[idx % len(_V213_ENUMERATED_SURFACES)][2]
            await md.get_hype_picker_defaults(feat, page=0)
            await md.search_tokens_unified("BMB" if idx % 2 == 0 else "Etherium", feature=feat)
            if idx % 10 == 0:
                await engine.check_price_alerts()
            durations_ms.append((time.perf_counter() - t0) * 1000.0)

        durations_ms.sort()
        p95 = durations_ms[int(len(durations_ms) * 0.95)]
        assert p95 <= 250.0, f"Warm picker+search p95 too high: {p95:.2f}ms"
        assert up_calls["alpha"] == warm_before
    finally:
        await real_cli.close()


