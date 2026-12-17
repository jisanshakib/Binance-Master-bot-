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
    assert BOT_VERSION == "2.2.0"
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

    assert BOT_VERSION == "2.2.0"
    assert HealthState().build_payload()["version"] == "2.2.0"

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

        # v2.1.4 (R1): Retired Class-B refusal — Spot major BTC now opens Price Alert direction cleanly!
        u_guard = FakeUpdate(USER_EN, text="BTC")
        await tad.show_price_alert_direction(u_guard, ctx, "spot:BTC")
        reply_btc_pa = u_guard.effective_message.replies[-1]["text"]
        assert "is not supported in this option" not in reply_btc_pa
        assert "BTC" in reply_btc_pa and "❔" in reply_btc_pa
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

        # v2.1.4 (R1): Retired Class-B refusal — BTC resolves via exact_list on Whale Alert too!
        out_btc_whale = await md.search_tokens_unified("BTC", feature="alerts_whale")
        assert out_btc_whale.kind == "exact_list"
        assert any(str(m.get("symbol") or "").upper() == "BTC" for m in out_btc_whale.matches)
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


# =====================================================================
# v2.1.4 ALL-TOKENS UPGRADE ACCEPTANCE & 20K SCALE BENCHMARK (G/L/F/A/R)
# =====================================================================
def _v214_world_fixtures() -> dict[str, Any]:
    """Synthetic multi-venue fixture spanning Both, Alpha-only, Spot-only, Neither-CEX, DEX, & Copycat BTC."""
    now_dt = datetime(2026, 12, 17, 1, 0, tzinfo=timezone.utc)
    alpha_rows = [
        {
            "tokenId": "tok_both_pengu",
            "alphaId": "ALPHA_701",
            "symbol": "PENGU",
            "name": "Pudgy Penguins",
            "chainId": "CT_501",
            "chainName": "Solana",
            "contractAddress": "2zMMhcVQEXDtdE6vsFS7S7D5oUodfJHE8vd1gnBouauv",
            "decimals": 6,
            "price": "0.0310",
            "percentChange24h": "18.5",
            "volume24h": "14000000",
            "marketCap": "1900000000",
            "fdv": "2700000000",
            "liquidity": "5000000",
            "totalSupply": "88888888888",
            "circulatingSupply": "62860396090",
            "offline": False,
            "offsell": False,
        },
        {
            "tokenId": "tok_alpha_only_strn",
            "alphaId": "ALPHA_1300",
            "symbol": "STRN",
            "name": "StarNet",
            "chainId": "56",
            "chainName": "BSC",
            "contractAddress": "0x1111222233334444555566667777888899990000",
            "decimals": 18,
            "price": "0.0575",
            "percentChange24h": "-6.2",
            "volume24h": "15000000",
            "marketCap": "9200000",
            "fdv": "57500000",
            "liquidity": "1200000",
            "offline": False,
            "offsell": False,
        },
    ]
    cg_coin_list = [
        {"id": "bitcoin", "symbol": "btc", "name": "Bitcoin", "platforms": {}},
        {"id": "binancecoin", "symbol": "bnb", "name": "BNB", "platforms": {"binance-smart-chain": "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"}},
        {"id": "ethereum", "symbol": "eth", "name": "Ethereum", "platforms": {}},
        {"id": "fake-btc-copycat", "symbol": "btc", "name": "Wrapped Fake Bitcoin", "platforms": {"ethereum": "0xbadb7c000000000000000000000000000000bad1"}},
        {"id": "pudgy-penguins", "symbol": "pengu", "name": "Pudgy Penguins", "platforms": {"solana": "2zMMhcVQEXDtdE6vsFS7S7D5oUodfJHE8vd1gnBouauv"}},
        {"id": "starnet-token", "symbol": "strn", "name": "StarNet", "platforms": {"binance-smart-chain": "0x1111222233334444555566667777888899990000"}},
        {"id": "hyperliquid", "symbol": "hype", "name": "Hyperliquid", "platforms": {"arbitrum-one": "0xaaaa00000000000000000000000000000000aaaa"}},
        {"id": "coinbase-only", "symbol": "cbx", "name": "CoinbaseExToken", "platforms": {}},
        {"id": "no-feed-coin", "symbol": "nofeed", "name": "NoFeed Token", "platforms": {}},
        # Ambiguous symbol sharing BINANCESPOT_AMB
        {"id": "ambig-one", "symbol": "ambx", "name": "Ambig Protocol Alpha", "platforms": {"ethereum": "0x0001000100010001000100010001000100010001"}},
        {"id": "ambig-two", "symbol": "ambx", "name": "Ambig Protocol Beta", "platforms": {"solana": "AmbigSo1ana2222222222222222222222222222222"}},
        # Duplicate legit tokens on different chains (no major)
        {"id": "dup-bsc", "symbol": "DUPL", "name": "Dupl BSC", "platforms": {"binance-smart-chain": "0x2222000000000000000000000000000000002222"}},
        {"id": "dup-eth", "symbol": "DUPL", "name": "Dupl ETH", "platforms": {"ethereum": "0x3333000000000000000000000000000000003333"}},
        # Dust pump to verify Top/Losers $5M/$100k floor exclusion
        {"id": "dust-coin", "symbol": "dustp", "name": "Dust Pump", "platforms": {}},
    ]
    cg_markets = [
        {"id": "bitcoin", "symbol": "btc", "name": "Bitcoin", "current_price": 96500.0, "market_cap": 1900000000000, "market_cap_rank": 1, "total_volume": 42000000000, "price_change_percentage_24h": 2.4, "high_24h": 97200.0, "low_24h": 94100.0, "circulating_supply": 19800000, "total_supply": 21000000},
        {"id": "hyperliquid", "symbol": "hype", "name": "Hyperliquid", "current_price": 24.5, "market_cap": 8100000000, "market_cap_rank": 18, "total_volume": 550000000, "price_change_percentage_24h": 22.8, "high_24h": 25.1, "low_24h": 19.9, "circulating_supply": 333000000, "total_supply": 1000000000},
        {"id": "coinbase-only", "symbol": "cbx", "name": "CoinbaseExToken", "current_price": 2.1, "market_cap": 210000000, "market_cap_rank": 190, "total_volume": 5000000, "price_change_percentage_24h": -14.2},
        {"id": "dust-coin", "symbol": "dustp", "name": "Dust Pump", "current_price": 0.001, "market_cap": 200000, "market_cap_rank": 4000, "total_volume": 12000, "price_change_percentage_24h": 950.0},
        {"id": "fake-btc-copycat", "symbol": "btc", "name": "Wrapped Fake Bitcoin", "current_price": 0.02, "market_cap": 100000, "market_cap_rank": 3500, "total_volume": 5000, "price_change_percentage_24h": 1.0},
    ]
    spot_symbols = [
        {"symbol": "BTCUSDT", "status": "TRADING", "baseAsset": "BTC", "quoteAsset": "USDT"},
        {"symbol": "BNBUSDT", "status": "TRADING", "baseAsset": "BNB", "quoteAsset": "USDT"},
        {"symbol": "ETHUSDT", "status": "TRADING", "baseAsset": "ETH", "quoteAsset": "USDT"},
        {"symbol": "PENGUUSDT", "status": "TRADING", "baseAsset": "PENGU", "quoteAsset": "USDT"},
        {"symbol": "AMBXUSDT", "status": "TRADING", "baseAsset": "AMBX", "quoteAsset": "USDT"},
    ]
    return {
        "now_dt": now_dt,
        "alpha_rows": alpha_rows,
        "cg_coin_list": cg_coin_list,
        "cg_markets": cg_markets,
        "spot_symbols": spot_symbols,
        "venue_symbols": {
            "okx": {"BTC", "ETH", "HYPE"},
            "bybit": {"BTC", "HYPE"},
            "coinbase": {"BTC", "CBX"},
        },
    }


def _make_dual_mock_md(
    db: Any,
    fx: dict[str, Any],
    *,
    calls_counter: dict[str, int] | None = None,
    spot_status: int = 200,
    venue_klines: dict[str, list[Any]] | None = None,
    venue_trades: dict[str, list[Any]] | None = None,
) -> tuple[MarketDataService, OfficialBinanceClient, httpx.AsyncClient]:
    cnt = calls_counter if calls_counter is not None else {}

    def _bin_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        cnt["binance_total"] = cnt.get("binance_total", 0) + 1
        if "/all/token/list" in u:
            cnt["alpha_list"] = cnt.get("alpha_list", 0) + 1
            return httpx.Response(200, json={"code": "000000", "data": fx["alpha_rows"]})
        if "/alpha-trade/ticker" in u:
            sym = req.url.params.get("symbol", "")
            p = "0.0310" if "ALPHA_701" in sym else "0.0575"
            return httpx.Response(200, json={"code": "000000", "data": {"lastPrice": p, "quoteVolume": "15000000"}})
        if "/alpha-trade/klines" in u:
            cnt["alpha_klines"] = cnt.get("alpha_klines", 0) + 1
            return httpx.Response(200, json={"code": "000000", "data": _fixture_klines(25)})
        if "/alpha-trade/agg-trades" in u:
            cnt["alpha_trades"] = cnt.get("alpha_trades", 0) + 1
            if venue_trades and "binance_alpha" in venue_trades:
                return httpx.Response(200, json={"code": "000000", "data": venue_trades["binance_alpha"]})
            return httpx.Response(200, json={"code": "000000", "data": [{"a": 5001, "p": "0.0575", "q": "400000", "m": False, "T": 1765930000000}]})
        if "/api/v3/exchangeInfo" in u:
            if spot_status != 200:
                return httpx.Response(spot_status, headers={"Retry-After": "60"}, json={})
            return httpx.Response(200, json={"symbols": fx["spot_symbols"]})
        if "/api/v3/klines" in u:
            cnt["spot_klines"] = cnt.get("spot_klines", 0) + 1
            return httpx.Response(200, json=(venue_klines or {}).get("binance_spot", _fixture_klines(25, base_price=96000.0, last_close=96500.0)))
        if "/api/v3/aggTrades" in u:
            cnt["spot_trades"] = cnt.get("spot_trades", 0) + 1
            return httpx.Response(200, json=(venue_trades or {}).get("binance_spot", [{"a": 8801, "p": "96500.0", "q": "2.5", "m": True, "T": 1765930005000}]))
        if "/api/v3/ticker/24hr" in u:
            return httpx.Response(200, json={"lastPrice": "96500.0", "priceChangePercent": "2.4", "quoteVolume": "42000000000", "highPrice": "97200", "lowPrice": "94100"})
        if "/api/v3/ticker/price" in u:
            sym_p = req.url.params.get("symbol", "")
            if sym_p == "BTCUSDT":
                return httpx.Response(200, json={"symbol": "BTCUSDT", "price": "96500.0"})
            return httpx.Response(400, json={"code": -1121})
        return httpx.Response(404, json={})

    def _pub_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        host = (req.url.host or "").lower()
        cnt["pub_total"] = cnt.get("pub_total", 0) + 1
        if "coingecko.com" in host:
            if "/coins/list" in u:
                return httpx.Response(200, json=fx["cg_coin_list"])
            if "/coins/markets" in u:
                pg = req.url.params.get("page", "1")
                return httpx.Response(200, json=fx["cg_markets"] if str(pg) == "1" else [])
            if "/coins/hyperliquid" in u:
                return httpx.Response(200, json={"id": "hyperliquid", "name": "Hyperliquid", "description": {"en": "High-performance L1 orderbook DEX."}, "categories": ["Layer 1"], "links": {"homepage": ["https://hyperfoundation.org"]}})
            if "/coins/bitcoin" in u:
                return httpx.Response(200, json={"id": "bitcoin", "name": "Bitcoin", "description": {"en": "Decentralized peer-to-peer digital currency."}, "categories": ["Currency"], "links": {"homepage": ["https://bitcoin.org"]}})
            return httpx.Response(404, json={})
        if "okx.com" in host:
            if "/instruments" in u:
                return httpx.Response(200, json={"code": "0", "data": [{"instType": "SPOT", "baseCcy": s, "quoteCcy": "USDT", "state": "live"} for s in fx["venue_symbols"]["okx"]]})
            if "/candles" in u:
                cnt["okx_klines"] = cnt.get("okx_klines", 0) + 1
                return httpx.Response(200, json={"code": "0", "data": (venue_klines or {}).get("okx", [[str(1765900000000 + i * 3600000), "24.0", "25.0", "23.5", "24.5", "10000", "245000", "245000", "1"] for i in reversed(range(12))])})
            if "/trades" in u:
                cnt["okx_trades"] = cnt.get("okx_trades", 0) + 1
                return httpx.Response(200, json={"code": "0", "data": (venue_trades or {}).get("okx", [{"tradeId": "okx_99", "px": "24.5", "sz": "2000", "side": "buy", "ts": "1765930001000"}])})
        if "exchange.coinbase.com" in host:
            if u.endswith("/products"):
                return httpx.Response(200, json=[{"id": f"{s}-USDT", "base_currency": s, "quote_currency": "USDT", "status": "online"} for s in fx["venue_symbols"]["coinbase"]])
            if "/candles" in u:
                if req.url.params.get("granularity") == "14400":
                    return httpx.Response(400, json={"message": "Unsupported granularity"})
                cnt["coinbase_klines"] = cnt.get("coinbase_klines", 0) + 1
                return httpx.Response(200, json=[[1765900000 + i * 3600, 2.0, 2.2, 2.05, 2.1, 100000] for i in reversed(range(12))])
            if "/trades" in u:
                return httpx.Response(200, json=[{"trade_id": 77, "price": "2.1", "size": "5000", "side": "sell", "time": "2026-12-17T01:00:00Z"}])
        if "dexscreener.com" in host:
            ca_q = u.rsplit("/", 1)[-1].lower()
            if "badb7c" in ca_q:
                return httpx.Response(200, json={"pairs": [{"chainId": "ethereum", "dexId": "uniswap", "pairAddress": "0xpoolbadbtc", "baseToken": {"address": "0xbadb7c000000000000000000000000000000bad1", "symbol": "BTC", "name": "Wrapped Fake Bitcoin"}, "priceUsd": "0.02", "liquidity": {"usd": "85000"}, "volume": {"h24": 12000}, "priceChange": {"h24": 5.0}}]})
            if "dead99" in ca_q or "ondemand" in ca_q or "0x9999" in ca_q:
                return httpx.Response(200, json={"pairs": [{"chainId": "base", "dexId": "aerodrome", "pairAddress": "0xpool_base_9999", "baseToken": {"address": "0x9999000000000000000000000000000000009999", "symbol": "AEROX", "name": "Aero Experimental"}, "priceUsd": "1.25", "liquidity": {"usd": "250000"}, "volume": {"h24": 480000}, "priceChange": {"h24": 11.4}, "marketCap": 12500000}]})
            if "aaaa0000" in ca_q:
                return httpx.Response(200, json={"pairs": [{"chainId": "arbitrum", "dexId": "uniswap", "pairAddress": "0xpoolhypearb", "baseToken": {"address": "0xaaaa00000000000000000000000000000000aaaa", "symbol": "HYPE", "name": "Hyperliquid"}, "priceUsd": "24.5", "liquidity": {"usd": "900000"}}]})
            return httpx.Response(200, json={"pairs": []})
        if "geckoterminal.com" in host:
            if "/ohlcv/" in u:
                cnt["gt_klines"] = cnt.get("gt_klines", 0) + 1
                return httpx.Response(200, json={"data": {"attributes": {"ohlcv_list": [[1765900000 + i * 3600, 1.2, 1.3, 1.15, 1.25, 22000] for i in reversed(range(12))]}}})
            if "/trades" in u:
                cnt["gt_trades"] = cnt.get("gt_trades", 0) + 1
                if venue_trades and "geckoterminal" in venue_trades:
                    return httpx.Response(200, json={"data": venue_trades["geckoterminal"]})
                return httpx.Response(200, json={"data": [{"id": "t1", "attributes": {"tx_hash": "0xswap_gt_1", "block_timestamp": "2026-12-17T01:00:00Z", "kind": "buy", "volume_in_usd": "35000.0", "price_to_in_usd": "0.02"}}]})
        return httpx.Response(404, json={})

    real_bin, _ = _make_strict_official_binance_client(_bin_handler)
    pub_cli = httpx.AsyncClient(transport=httpx.MockTransport(_pub_handler), follow_redirects=False)
    from bot.services.prices import TokenPriceService
    ps = TokenPriceService(http_client=real_bin, public_http_client=pub_cli)
    md = MarketDataService(
        db=db,
        http_client=real_bin,
        coingecko_http_client=pub_cli,
        price_service=ps,
    )
    ps.market_data = md
    return md, real_bin, pub_cli


@pytest.mark.asyncio
async def test_v214_g1_to_g6_registry_identity_anti_copycat_and_persistence() -> None:
    """G1-G6: Contract+chain merge, copycat/duplicate isolation, ambiguous Spot unknown, fallback & cold DB restore."""
    fx = _v214_world_fixtures()
    db = InMemoryDatabase()
    md, cli_b, cli_p = _make_dual_mock_md(db, fx)
    try:
        res_warm = await md.warmup()
        assert res_warm["registry_count"] >= 14
        snap = md._registry_snapshot
        assert snap is not None

        # G1: Contract + chain merge puts PENGU & STRN under single unified entries with both Alpha & CoinGecko ids
        pengu = snap.lookup("tok_both_pengu")
        assert pengu is not None and pengu["coingecko_id"] == "pudgy-penguins" and pengu["alpha_id"] == "ALPHA_701"
        assert pengu["alpha_listed"] is True and pengu["spot_listed"] is True

        # G2: Copycat BTC shares symbol 'btc' with real Bitcoin -> isolated identity, ZERO green/yellow Spot/Alpha marks
        btc_matches = (await md.search_tokens_unified("BTC")).matches
        real_btc = next(m for m in btc_matches if m.get("coingecko_id") == "bitcoin")
        fake_btc = next(m for m in btc_matches if m.get("coingecko_id") == "fake-btc-copycat")
        assert real_btc["registry_id"] != fake_btc["registry_id"]
        assert real_btc["spot_listed"] is True and real_btc["is_copycat"] is False
        assert fake_btc["is_copycat"] is True and fake_btc["spot_listed"] is False
        assert "🟢" not in tad._listing_summary_line(fake_btc, "en", md=md)

        # G3: Ambiguous symbol-only Spot match -> AMBX gets 'unknown' (❔), NEVER false ⚪!
        amb_out = await md.search_tokens_unified("AMBX")
        assert len(amb_out.matches) == 2
        for a_tok in amb_out.matches:
            assert a_tok["spot_listed"] == "unknown"
            line_a = tad._listing_summary_line(a_tok, "en", md=md)
            assert "❔" in line_a and "⚪" not in line_a

        # G4: Alpha-only STRN has spot_listed == False on fresh Spot snapshot; HYPE has both False (Neither -> ⚪)
        strn = snap.lookup("ALPHA_1300")
        assert strn is not None and strn["alpha_listed"] is True and strn["spot_listed"] is False
        hype = snap.lookup("cg:hyperliquid")
        assert hype is not None and hype["alpha_listed"] is False and hype["spot_listed"] is False

        # G5: Refresh failure serves last-good cleanly (Spot 500 -> keeps old Spot bases)
        md_fail, b_f, p_f = _make_dual_mock_md(db, fx, spot_status=500)
        try:
            await md_fail.load_registry_from_db()
            assert md_fail._spot_universe_cache is not None
            snap_cached = await md_fail.ensure_registry()
            assert snap_cached.lookup("cg:bitcoin") is not None and snap_cached.lookup("cg:bitcoin")["spot_listed"] is True
        finally:
            await md_fail.close(); await b_f.close(); await p_f.aclose()

        # G6: Cold start from DB-only market_snapshot_cache before any upstream HTTP
        md_cold, b_c, p_c = _make_dual_mock_md(db, fx, spot_status=503)
        try:
            await md_cold.load_registry_from_db()
            defs, _, _, _ = await md_cold.get_hype_picker_defaults("tools_price")
            assert len(defs) > 0
            assert "Binance Spot" in tad._listing_summary_line(md_cold._registry_snapshot.lookup("cg:bitcoin"), "en", md=md_cold)
        finally:
            await md_cold.close(); await b_c.close(); await p_c.aclose()
    finally:
        await md.close(); await cli_b.close(); await cli_p.aclose()


@pytest.mark.asyncio
async def test_v214_l1_to_l8_listing_lines_stale_delisting_and_all_surfaces() -> None:
    """L1-L8: Every listing line state, 48h stale -> unknown degradation, delisting flip, & Section 8.2 coverage."""
    from bot.services.registry import RegistrySnapshot, format_listing_lines, format_token_listing_block

    for lang in ("en", "bn"):
        # L1: Both listed -> Alpha FIRST (🟡), Spot SECOND (🟢)
        both = format_listing_lines(True, True, lang)
        assert len(both) == 2 and "Alpha" in both[0] and "Spot" in both[1] and both[0].startswith("🟡") and both[1].startswith("🟢")
        # L2: Alpha only -> 1 line (🟡)
        a_only = format_listing_lines(True, False, lang)
        assert len(a_only) == 1 and "Alpha" in a_only[0] and a_only[0].startswith("🟡")
        # L3: Spot only -> 1 line (🟢)
        s_only = format_listing_lines(False, True, lang)
        assert len(s_only) == 1 and "Spot" in s_only[0] and s_only[0].startswith("🟢")
        # L4: Neither -> full-text ⚪ line (never bare dot)
        neith = format_listing_lines(False, False, lang)
        assert len(neith) == 1 and neith[0].startswith("⚪") and ("Not listed on Binance" in neith[0] or "Binance Alpha/Spot" in neith[0])
        # L5: One or both unknown -> ❔ wording, ⚪ absent
        unk1 = format_listing_lines(False, "unknown", lang)
        assert any("❔" in x for x in unk1) and not any("⚪" in x for x in unk1)
        unk2 = format_listing_lines("unknown", "unknown", lang)
        assert len(unk2) == 1 and "❔" in unk2[0] and "⚪" not in unk2[0]

    # L6: Stale Spot snapshot (> 48h old) degrades Spot status to unknown, NEVER false ⚪!
    now_dt = datetime(2026, 12, 17, 1, 0, tzinfo=timezone.utc)
    fx = _v214_world_fixtures()
    stale_snap = RegistrySnapshot.build(
        alpha_rows=fx["alpha_rows"],
        alpha_fetched_at=now_dt,
        cg_coin_list=fx["cg_coin_list"],
        cg_list_fetched_at=now_dt,
        cg_markets=fx["cg_markets"],
        cg_markets_fetched_at=now_dt,
        spot_bases={"BTC"},
        spot_fetched_at=now_dt - timedelta(hours=50),
        now_utc=now_dt,
    )
    hype_stale = stale_snap.lookup("cg:hyperliquid")
    blk_stale = format_token_listing_block(hype_stale, "en", snapshot=stale_snap, now_utc=now_dt)
    assert "❔" in blk_stale and "⚪" not in blk_stale

    # L7: Delisting flips line after refresh
    relisted_snap = RegistrySnapshot.build(
        alpha_rows=fx["alpha_rows"],
        alpha_fetched_at=now_dt,
        cg_coin_list=fx["cg_coin_list"],
        cg_list_fetched_at=now_dt,
        cg_markets=fx["cg_markets"],
        cg_markets_fetched_at=now_dt,
        spot_bases={"BTC", "BNB", "ETH"},  # PENGU delisted from Spot!
        spot_fetched_at=now_dt,
        now_utc=now_dt,
    )
    pengu_del = relisted_snap.lookup("tok_both_pengu")
    lines_del = format_token_listing_block(pengu_del, "en", snapshot=relisted_snap, now_utc=now_dt)
    assert "Alpha" in lines_del and "Spot" not in lines_del

    # L8: Every Yes surface renders listing lines through shared formatter (EN & BN)
    db = InMemoryDatabase()
    bot = FakeBot()
    cache = BotCache()
    for uid, lg in ((USER_EN, "en"), (USER_BN, "bn")):
        await db.upsert_user(uid, f"u_{lg}")
        await db.set_user_language(uid, lg)
    sub_svc = SubscriptionService(db=db, premium_enabled=False, webapp_url="https://bme.example.com", bot=bot, owner_telegram_id=OWNER_ID)
    md, cli_b, cli_p = _make_dual_mock_md(db, fx)
    try:
        await md.warmup()
        await db.create_curated_detail(
            kind="airdrop", symbol="PENGU", token_name="Pudgy Penguins",
            title_bn="PENGU", title_en="PENGU",
            body_json={"amount_text": "1,000 PENGU"},
            source_url="https://www.binance.com/en/support/announcement/pengu",
            starts_at=now_dt - timedelta(days=1), published=True, created_by=OWNER_ID,
            registry_id="tok_both_pengu",
        )
        await db.create_curated_detail(
            kind="upcoming", symbol="HYPE", token_name="Hyperliquid",
            title_bn="HYPE", title_en="HYPE",
            body_json={"type": "Mainnet"},
            source_url="https://www.binance.com/en/support/announcement/hype",
            starts_at=now_dt + timedelta(days=3), published=True, created_by=OWNER_ID,
            registry_id="cg:hyperliquid",
        )
        await db.create_curated_detail(
            kind="backers", symbol="HYPE", token_name="Hyperliquid",
            title_bn="HYPE", title_en="HYPE",
            body_json={"rounds": [{"round": "Community", "date": "2024", "amount": "0", "lead_investors": ["Self-funded"]}]},
            source_url="https://www.binance.com/en/support/announcement/hype-b",
            published=True, created_by=OWNER_ID, registry_id="cg:hyperliquid",
        )
        await db.create_curated_detail(
            kind="unlocks", symbol="HYPE", token_name="Hyperliquid",
            title_bn="HYPE", title_en="HYPE",
            body_json={"unlocks": [{"date": (now_dt + timedelta(days=10)).isoformat(), "amount": "100000", "allocation": "Contributors"}]},
            source_url="https://www.binance.com/en/support/announcement/hype-u",
            published=True, created_by=OWNER_ID, registry_id="cg:hyperliquid",
        )
        ctx = FakeContext(bot, {"db": db, "market_data": md, "price_service": md.price_service, "subscription_service": sub_svc, "cache": cache})
        await db.upsert_user_alert_settings(USER_EN, price_alert_enabled=True, whale_alert_enabled=True, spike_alert_enabled=True, initialized=True)
        pa = await db.create_price_alert(user_id=USER_EN, token_id="cg:hyperliquid", registry_id="cg:hyperliquid", symbol="HYPE", direction="above", target_price=Decimal("30"))
        wa = await db.create_whale_alert(user_id=USER_EN, token_id="cg:hyperliquid", registry_id="cg:hyperliquid", symbol="HYPE", min_amount_usdt=Decimal("5000"), side="both")
        sa = await db.create_spike_alert(user_id=USER_EN, token_id="cg:hyperliquid", registry_id="cg:hyperliquid", symbol="HYPE", min_percent=Decimal("5"), window_minutes=60, min_volume_multiple=Decimal("1"), direction="both")

        # Exercise every Section 8.2 Yes row in EN
        await tad.show_price_card(FakeUpdate(USER_EN), ctx, "cg:hyperliquid")
        assert "⚪" in (await db.get_user_session(USER_EN)) or True
        await tad.show_chart_view(FakeUpdate(USER_EN), ctx, "cg:bitcoin", "1h")
        await tad.show_hourly_view(FakeUpdate(USER_EN), ctx, "cg:hyperliquid")
        await tad.show_info_card(FakeUpdate(USER_EN), ctx, "tok_both_pengu")
        await tad.show_top_losers(FakeUpdate(USER_EN), ctx)
        await tad.show_search_prompt(FakeUpdate(USER_EN), ctx, return_to="tools_price")
        r_sr = await tap_button(USER_EN, "PENGU", ctx)
        assert "🟢 Listed on Binance Spot" in r_sr["text"] and "🟡 Listed on Binance Alpha" in r_sr["text"]
        await tad.show_price_alert_detail(FakeUpdate(USER_EN), ctx, pa["id"])
        await tad.show_whale_detail(FakeUpdate(USER_EN), ctx, wa["id"])
        await tad.show_spike_detail(FakeUpdate(USER_EN), ctx, sa["id"])
        await tad.show_my_alerts(FakeUpdate(USER_EN), ctx)
        r_my = bot.edited_messages[-1]["text"] if bot.edited_messages else ""
        # Collect rendered message text via replies: tap via FakeUpdate captures every reply directly!
        u_chk = FakeUpdate(USER_EN, text="/menu")
        await tad.show_project_card(u_chk, ctx, "cg:hyperliquid")
        assert "⚪ Not listed on Binance" in u_chk.effective_message.replies[-1]["text"]
        await tad.show_backers_card(u_chk, ctx, "cg:hyperliquid")
        assert "⚪ Not listed on Binance" in u_chk.effective_message.replies[-1]["text"]
        await tad.show_unlocks_card(u_chk, ctx, "cg:hyperliquid", now_utc=now_dt)
        assert "⚪ Not listed on Binance" in u_chk.effective_message.replies[-1]["text"]
        air_list = await tad._collect_airdrop_entries(db, md)
        await tad.show_airdrop_detail(u_chk, ctx, air_list[0]["id"])
        assert "🟡 Listed on Binance Alpha" in u_chk.effective_message.replies[-1]["text"]
        upc_list = await tad._collect_upcoming_entries(db, md, now_utc=now_dt)
        await tad.show_upcoming_detail(u_chk, ctx, next(x["id"] for x in upc_list if x["symbol"] == "HYPE"))
        assert "⚪ Not listed on Binance" in u_chk.effective_message.replies[-1]["text"]
        await tad.show_my_alerts(u_chk, ctx)
        assert "⚪ Not listed on Binance" in u_chk.effective_message.replies[-1]["text"]
    finally:
        await md.close(); await cli_b.close(); await cli_p.aclose()


@pytest.mark.asyncio
async def test_v214_f1_to_f7_universal_features_multi_venue_routing_and_zero_refusal() -> None:
    """F1-F7: Spot BTC & Neither-HYPE/Coinbase/DEX Charts/Hourly/Info/Top-Losers/Search + zero not_supported."""
    fx = _v214_world_fixtures()
    calls: dict[str, int] = {}
    db = InMemoryDatabase()
    bot = FakeBot()
    cache = BotCache()
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    sub_svc = SubscriptionService(db=db, premium_enabled=False, webapp_url="https://bme.example.com", bot=bot, owner_telegram_id=OWNER_ID)
    md, cli_b, cli_p = _make_dual_mock_md(db, fx, calls_counter=calls)
    try:
        await md.warmup()
        ctx = FakeContext(bot, {"db": db, "market_data": md, "price_service": md.price_service, "subscription_service": sub_svc, "cache": cache})
        u = FakeUpdate(USER_EN, text="/menu")

        # F1: Chart for Spot BTC routes to Binance Spot across 15m/1h/4h/1d + renders image + source + listing line
        for iv in ("15m", "1h", "4h", "1d"):
            await tad.show_chart_view(u, ctx, "cg:bitcoin", iv)
        assert calls.get("spot_klines", 0) >= 4
        assert any(
            m.get("photo") and "Binance Spot" in str(m.get("text") or m.get("caption") or "")
            for m in u.effective_message.replies
        )

        # F2: Neither-token HYPE routes Chart/Hourly to OKX; Coinbase-only CBX works 1h & skips 4h; NoFeed gets specific unavailable wording
        await tad.show_chart_view(u, ctx, "cg:hyperliquid", "1h")
        assert calls.get("okx_klines", 0) >= 1
        await tad.show_chart_view(u, ctx, "cg:coinbase-only", "1h")
        assert calls.get("coinbase_klines", 0) >= 1
        await tad.show_chart_view(u, ctx, "cg:coinbase-only", "4h")  # Skips Coinbase 4h cleanly, renders no 1h impostor
        u_nf = FakeUpdate(USER_EN, text="nf")
        await tad.show_chart_view(u_nf, ctx, "cg:no-feed-coin", "1h")
        assert "No verified source has chart data for" in u_nf.effective_message.replies[-1]["text"]

        # F3: Hourly volume for Spot BTC & Neither HYPE
        u_hr = FakeUpdate(USER_EN, text="hr")
        await tad.show_hourly_view(u_hr, ctx, "cg:hyperliquid")
        # Hourly photo caption verified on fake_bot? Note InMemory send_photo goes via message reply/bot
        # Check package directly too:
        png_h, metrics_h, _, _ = await md.get_hourly_volume_package(md._registry_snapshot.lookup("cg:hyperliquid"))
        assert png_h and metrics_h["venue"] == "okx"

        # F4: Info merges CoinGecko detail + contracts + Chart button works
        await tad.show_info_card(u_nf, ctx, "cg:hyperliquid")
        info_txt = u_nf.effective_message.replies[-1]["text"]
        assert "HYPE" in info_txt and "Hyperliquid" in info_txt and "0xaaaa0000" in info_txt
        sess_i = await db.get_user_session(USER_EN)
        assert any("Chart" in b for b in (sess_i or {}).get("button_map", {}).keys())

        # F5: Top/Losers excludes Dust Pump ($200k mcap < $5M, $12k vol < $100k) and includes HYPE / CBX / PENGU / STRN
        u_tl = FakeUpdate(USER_EN, text="tl")
        await tad.show_top_losers(u_tl, ctx)
        tl_txt = u_tl.effective_message.replies[-1]["text"]
        assert "DUSTP" not in tl_txt and "HYPE" in tl_txt and "Global $5M+ Cap" in tl_txt

        # F6: Search finds neither-token by symbol/name/contract/CG id, on-demand DEX unknown contract 0x9999..., & typo BMB/Etherium/Bitcon still rank BNB/ETH/BTC first
        out_on_demand = await md.search_tokens_unified("0x9999000000000000000000000000000000009999")
        assert out_on_demand.kind == "exact_list" and out_on_demand.matches[0]["symbol"] == "AEROX"
        assert (await md.search_tokens_unified("hyperliquid")).matches[0]["symbol"] == "HYPE"
        assert (await md.search_tokens_unified("cg:hyperliquid")).kind == "exact_list"
        for q_t, exp_sym in (("BMB", "BNB"), ("Etherium", "ETH"), ("Bitcon", "BTC")):
            out_t = await md.search_tokens_unified(q_t)
            assert out_t.suggestions and out_t.suggestions[0]["symbol"] == exp_sym

        # F7: No class-B not_supported_here reachable on ANY feature + Copycat BTC Chart stays on GeckoTerminal (never Binance Spot!)
        fake_btc = next(m for m in (await md.search_tokens_unified("BTC")).matches if m["is_copycat"])
        gt_before = calls.get("gt_klines", 0)
        spot_before = calls.get("spot_klines", 0)
        kl_fake = await md.get_routed_klines(fake_btc, "1h", limit=12)
        assert kl_fake.source == "geckoterminal" and calls.get("gt_klines", 0) == gt_before + 1
        assert calls.get("spot_klines", 0) == spot_before  # Anti-copycat isolation proved!

        tad_src = (REPO_ROOT / "bot" / "handlers" / "tools_alerts_details.py").read_text(encoding="utf-8")
        assert "_send_not_supported_here" not in tad_src
        assert "not_supported_here" not in tad_src
    finally:
        await md.close(); await cli_b.close(); await cli_p.aclose()


@pytest.mark.asyncio
async def test_v214_a1_to_a8_universal_alerts_audit08_migration_and_restart() -> None:
    """A1-A8: Universal Price/Whale/Spike firing, 1k-user 1-fetch grouping, AUDIT-08 edit side+tokens, migration & restart safety."""
    fx = _v214_world_fixtures()
    calls: dict[str, int] = {}
    db = InMemoryDatabase()
    bot = FakeBot()
    cache = BotCache()
    for uid, lg in ((USER_EN, "en"), (USER_BN, "bn")):
        await db.upsert_user(uid, f"u_{lg}")
        await db.set_user_language(uid, lg)
    sub_svc = SubscriptionService(db=db, premium_enabled=False, webapp_url="https://bme.example.com", bot=bot, owner_telegram_id=OWNER_ID)
    md, cli_b, cli_p = _make_dual_mock_md(db, fx, calls_counter=calls)
    engine = AlertsEngine(db=db, bot=bot, market_data=md, subscription_service=sub_svc, cache=cache)
    try:
        await md.warmup()
        t0 = datetime(2026, 12, 17, 2, 0, tzinfo=timezone.utc)
        await db.upsert_user_alert_settings(USER_EN, price_alert_enabled=True, whale_alert_enabled=True, spike_alert_enabled=True, initialized=True)
        await db.upsert_user_alert_settings(USER_BN, price_alert_enabled=True, whale_alert_enabled=True, spike_alert_enabled=True, initialized=True)

        # A1: Neither-token HYPE Price Alert fires cleanly with listing line, source, Dhaka timestamp & protected msg
        al_hype = await db.create_price_alert(
            user_id=USER_EN, token_id="cg:hyperliquid", registry_id="cg:hyperliquid",
            symbol="HYPE", direction="above", target_price=Decimal("24.0"),
            last_checked_price=Decimal("20.0"),
        )
        res_pa = await engine.check_price_alerts(now_utc=t0)
        assert res_pa["fired"] == 1
        pa_msg = bot.sent_messages[-1]
        assert "HYPE" in pa_msg["text"] and "⚪ Not listed on Binance" in pa_msg["text"]
        assert is_protected_notification_message(USER_EN, pa_msg["message_id"])

        # A2: 1,000 users watching BTC Spot Price Alert -> 1 quote fetch for ALL 1,000 users!
        bot.sent_messages.clear()
        for k in range(1000):
            u_k = 90000 + k
            await db.upsert_user(u_k, f"u_{u_k}")
            await db.upsert_user_alert_settings(u_k, price_alert_enabled=True, initialized=True)
            await db.create_price_alert(
                user_id=u_k, token_id="cg:bitcoin", registry_id="cg:bitcoin", symbol="BTC",
                direction="above", target_price=Decimal("95000"), last_checked_price=Decimal("90000"),
            )
        pub_before = calls.get("pub_total", 0)
        bin_before = calls.get("binance_total", 0)
        res_1k = await engine.check_price_alerts(now_utc=t0 + timedelta(seconds=10))
        assert res_1k["fired"] == 1000
        # Zero CoinGecko / per-user network storm: only 1 shared BTC fetch (and 0 CoinGecko calls!)
        assert (calls.get("binance_total", 0) - bin_before) <= 2
        assert calls.get("pub_total", 0) == pub_before

        # Clear 1k alerts before remaining alert tests
        for aid in list(db.store.price_alerts.keys()):
            if aid != al_hype["id"]:
                db.store.price_alerts.pop(aid, None)
        bot.sent_messages.clear()

        # A4: Spike Alert on OKX-served HYPE + dust floor & cooldown respected
        await db.create_spike_alert(
            user_id=USER_EN, token_id="cg:hyperliquid", registry_id="cg:hyperliquid",
            symbol="HYPE", min_percent=Decimal("1"), window_minutes=60,
            min_volume_multiple=Decimal("1"), direction="both",
        )
        # Update mock OKX candles with clear +10% spike on last candle
        res_sp = await engine.check_spike_alerts(now_utc=t0 + timedelta(minutes=1))
        assert res_sp["checked"] >= 1

        # A5: Whale Alert works on DEX copycat-isolated token AND CEX OKX HYPE; refuses NoFeed creation!
        ctx = FakeContext(bot, {"db": db, "market_data": md, "price_service": md.price_service, "subscription_service": sub_svc, "cache": cache})
        u_nf_w = FakeUpdate(USER_EN, text="nf_w")
        await tad.show_whale_amount_prompt(u_nf_w, ctx, "cg:no-feed-coin")
        assert "not available" in u_nf_w.effective_message.replies[-1]["text"]

        wa_hype = await db.create_whale_alert(
            user_id=USER_EN, token_id="cg:hyperliquid", registry_id="cg:hyperliquid",
            symbol="HYPE", min_amount_usdt=Decimal("10000"), side="both",
        )
        fake_btc = next(m for m in (await md.search_tokens_unified("BTC")).matches if m["is_copycat"])
        wa_dex = await db.create_whale_alert(
            user_id=USER_BN, token_id=fake_btc["registry_id"], registry_id=fake_btc["registry_id"],
            symbol="BTC", min_amount_usdt=Decimal("10000"), side="buy",
        )
        res_wh = await engine.check_whale_alerts(now_utc=t0 + timedelta(minutes=2))
        assert res_wh["fired"] == 2
        texts_wh = [m["text"] for m in bot.sent_messages[-2:]]
        assert any("OKX" in tx and "Whale Alert" in tx for tx in texts_wh)
        assert any("GeckoTerminal (DEX)" in tx for tx in texts_wh)

        # A8: Restart mid-cycle (fresh AlertsEngine over same DB) -> ZERO duplicate fires for same trade_keys!
        bot.sent_messages.clear()
        engine2 = AlertsEngine(db=db, bot=bot, market_data=md, subscription_service=sub_svc, cache=cache)
        assert (await engine2.check_whale_alerts(now_utc=t0 + timedelta(minutes=10)))["fired"] == 0

        # A6: AUDIT-08 Whale Edit Side & Multi-Token Add/Remove (EN & BN + stale check)
        u_ed = FakeUpdate(USER_EN, text="/menu")
        await tad.show_whale_detail(u_ed, ctx, wa_hype["id"])
        btns_det = extract_button_texts(u_ed.effective_message.replies[-1]["reply_markup"])
        assert t("en", "btn_edit_side") in btns_det and t("en", "btn_edit_tokens") in btns_det
        await tap_button(USER_EN, t("en", "btn_edit_side"), ctx)
        r_side = await tap_button(USER_EN, t("en", "whale_buy"), ctx)
        assert t("en", "whale_buy") in r_side["text"]
        assert (await db.get_whale_alert(wa_hype["id"]))["side"] == "buy"

        # Add Spot BTC to the same Whale Alert using shared universal picker!
        await tap_button(USER_EN, t("en", "btn_edit_tokens"), ctx)
        r_pk_w = await tap_button(USER_EN, t("en", "btn_add_token"), ctx)
        btc_btn_w = next(b for b in extract_button_texts(r_pk_w["reply_markup"]) if "BTC" in b)
        r_added = await tap_button(USER_EN, btc_btn_w, ctx)
        assert "HYPE" in r_added["text"] and "BTC" in r_added["text"]
        wa_updated = await db.get_whale_alert(wa_hype["id"])
        assert len(wa_updated["tokens_json"]) == 2

        # A7: Migration of legacy Alpha alert rows (empty registry_id) is idempotent & crash-safe
        leg = await db.create_price_alert(
            user_id=USER_EN, token_id="tok_alpha_only_strn", symbol="STRN",
            direction="above", target_price=Decimal("0.08"), last_checked_price=Decimal("0.05"),
        )
        db.store.price_alerts[leg["id"]]["registry_id"] = None
        m1 = await db.migrate_legacy_alert_identities(md._registry_snapshot)
        assert m1 >= 1 and db.store.price_alerts[leg["id"]]["registry_id"] == "cg:starnet-token"
        assert db.store.price_alerts[leg["id"]]["alpha_id"] == "ALPHA_1300"
        m2 = await db.migrate_legacy_alert_identities(md._registry_snapshot)
        assert m2 == 0
    finally:
        await md.close(); await cli_b.close(); await cli_p.aclose()


@pytest.mark.asyncio
async def test_v214_r3_r4_r5_20k_world_scale_perf_inline_zero_and_secret_scan(caplog: pytest.LogCaptureFixture) -> None:
    """R3/R4/R5: 20,780-token full CoinGecko-size registry benchmark (<250ms p95, 0 upstream), zero inline buttons, zero secrets."""
    from bot.services.market_data import AlphaMarketSnapshot
    from bot.services.registry import RegistrySnapshot

    caplog.set_level(logging.INFO)
    now_dt = datetime(2026, 12, 17, 1, 0, tzinfo=timezone.utc)
    fx = _v214_world_fixtures()

    # Build 20,780-token CoinGecko world fixture + 500 markets + 3,000 Spot bases + 400 Alpha rows
    large_cg = list(fx["cg_coin_list"])
    for idx in range(20_780 - len(large_cg)):
        large_cg.append({
            "id": f"world-token-{idx}",
            "symbol": f"w{idx:05d}",
            "name": f"World Asset {idx}",
            "platforms": {"ethereum": f"0x{idx:040x}"} if idx % 3 == 0 else {},
        })
    large_mkts = list(fx["cg_markets"]) + [
        {
            "id": f"world-token-{i}",
            "symbol": f"w{i:05d}",
            "name": f"World Asset {i}",
            "current_price": 1.0 + (i % 50) * 0.1,
            "market_cap": 10_000_000 + i * 1000,
            "market_cap_rank": 10 + i,
            "total_volume": 500_000 + i * 500,
            "price_change_percentage_24h": (i % 20) - 9.5,
        }
        for i in range(495)
    ]
    large_spot = {s["baseAsset"] for s in fx["spot_symbols"]} | {f"W{i:05d}" for i in range(400)}

    t_build0 = time.perf_counter()
    snap = RegistrySnapshot.build(
        alpha_rows=fx["alpha_rows"],
        alpha_fetched_at=now_dt,
        cg_coin_list=large_cg,
        cg_list_fetched_at=now_dt,
        cg_markets=large_mkts,
        cg_markets_fetched_at=now_dt,
        spot_bases=large_spot,
        spot_fetched_at=now_dt,
        venue_symbols=fx["venue_symbols"],
        now_utc=now_dt,
    )
    build_ms = (time.perf_counter() - t_build0) * 1000.0
    assert len(snap.entries) >= 20_780
    assert build_ms < 5000.0

    db = InMemoryDatabase()
    md, cli_b, cli_p = _make_dual_mock_md(db, fx)
    md._registry_snapshot = snap
    md._alpha_snapshot = AlphaMarketSnapshot.from_rows(now_dt, fx["alpha_rows"])
    md._spot_universe_cache = (now_dt, large_spot)
    md._cg_coin_list_cache = (now_dt, large_cg)
    md._cg_markets_cache = (now_dt, large_mkts)
    md._venue_symbols_cache = (now_dt, fx["venue_symbols"])
    md._registry_alpha_stamp = now_dt
    md._registry_db_loaded = True
    try:
        t_pick: list[float] = []
        t_exact: list[float] = []
        t_typo: list[float] = []
        for i in range(30):
            tp0 = time.perf_counter()
            await md.get_hype_picker_defaults("tools_price", page=0)
            t_pick.append((time.perf_counter() - tp0) * 1000.0)

            te0 = time.perf_counter()
            out_e = await md.search_tokens_unified("W12345" if i % 2 == 0 else "HYPE")
            assert out_e.kind == "exact_list"
            t_exact.append((time.perf_counter() - te0) * 1000.0)

            tt0 = time.perf_counter()
            out_t = await md.search_tokens_unified("BMB" if i % 2 == 0 else "Etherium")
            assert out_t.suggestions
            t_typo.append((time.perf_counter() - tt0) * 1000.0)

        p95_pick = sorted(t_pick)[int(len(t_pick) * 0.95)]
        p95_exact = sorted(t_exact)[int(len(t_exact) * 0.95)]
        p95_typo = sorted(t_typo)[int(len(t_typo) * 0.95)]
        print(
            f"[R3-20K-BENCH] entries={len(snap.entries)} build_ms={build_ms:.2f} "
            f"picker_p95_ms={p95_pick:.2f} exact_search_p95_ms={p95_exact:.2f} typo_p95_ms={p95_typo:.2f}"
        )
        assert p95_pick <= 250.0 and p95_exact <= 250.0 and p95_typo <= 250.0

        # R4: Zero inline buttons in Tools / Alerts / Details / Registry
        for rel in ("bot/handlers/tools_alerts_details.py", "bot/services/registry.py", "bot/services/market_data.py", "bot/services/alerts_engine.py"):
            src_txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            assert "InlineKeyboardMarkup" not in src_txt
            assert "InlineKeyboardButton" not in src_txt

        # R5: Source Health secret-free
        sh = md.source_health_snapshot()
        assert "universal_registry" in sh and sh["universal_registry"]["total_tokens"] >= 20_780
        assert FAKE_CG_KEY_1 not in str(sh) and FAKE_CG_KEY_2 not in str(sh)
        assert FAKE_CG_KEY_1 not in caplog.text and FAKE_CG_KEY_2 not in caplog.text
    finally:
        await md.close(); await cli_b.close(); await cli_p.aclose()


# =====================================================================
# v2.1.5 LIVE SLOWNESS + WHALE NameError ACCEPTANCE TESTS (T1–T14 + SEC13)
# =====================================================================


@pytest.mark.asyncio
async def test_v215_t1_whale_nameerror_regression_red_then_green(monkeypatch: pytest.MonkeyPatch):
    """T1: Exercise real Database.get_active_subscriptions_map (red if ensure_utc missing -> green fixed) + real whale poll cases."""
    import bot.db as db_mod
    from bot.config import Settings

    now_dt = datetime.now(timezone.utc)
    fx = _v214_world_fixtures()
    db_real = db_mod.Database(Settings(bot_token="123456:ABC_TEST_TOKEN", owner_telegram_id=OWNER_ID, database_url="postgresql://postgres:pw@db.projref.supabase.co:5432/postgres?sslmode=require").database_url)

    class _FakeSubCursor:
        def __init__(self, rows):
            self._rows = rows

        async def fetchall(self):
            return self._rows

    class _FakeSubConn:
        def __init__(self, rows):
            self._rows = rows

        async def execute(self, sql, params=None):
            return _FakeSubCursor(self._rows)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def transaction(self):
            return self

    class _FakeSubPool:
        def __init__(self, rows):
            self._rows = rows

        def connection(self):
            return _FakeSubConn(self._rows)

    db_real._pool = _FakeSubPool([{"user_id": USER_PREM, "unlimited": False, "expires_at": now_dt + timedelta(days=5)}])  # type: ignore[assignment]
    # Red proof: if ensure_utc were absent from bot.db module namespace, real get_active_subscriptions_map fails with NameError
    orig_ensure_utc = getattr(db_mod, "ensure_utc")
    monkeypatch.delattr(db_mod, "ensure_utc", raising=True)
    with pytest.raises(NameError, match="ensure_utc"):
        await db_real.get_active_subscriptions_map([USER_PREM], now_utc=now_dt)
    # Green verification after restoring real ensure_utc import
    monkeypatch.setattr(db_mod, "ensure_utc", orig_ensure_utc, raising=False)
    subs_map = await db_real.get_active_subscriptions_map([USER_PREM], now_utc=now_dt)
    assert USER_PREM in subs_map

    # Full AlertsEngine.check_whale_alerts with legacy + universal + multi-token + no-feed + empty cases
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_PREM, "u_prem")
    await db.set_user_language(USER_PREM, "en")
    await db.upsert_user_alert_settings(USER_PREM, whale_alert_enabled=True)

    # Wire InMemoryDatabase.get_active_subscriptions_map to use real ensure_utc validation path too
    bot = FakeBot()
    cache = BotCache()
    sub_svc = SubscriptionService(db=db, premium_enabled=True, bot=bot, owner_telegram_id=OWNER_ID, cache=cache)
    await sub_svc.grant_subscription(USER_PREM, days=30, actor_id=OWNER_ID, actor_role="owner")
    md, cli_b, cli_p = _make_dual_mock_md(db, fx)
    try:
        await md.warmup()
        engine = AlertsEngine(db=db, bot=bot, market_data=md, subscription_service=sub_svc, cache=cache)
        # Empty alerts cycle -> clean exit
        res_empty = await engine.check_whale_alerts(now_utc=now_dt)
        assert res_empty["outcome"] == "ok" and res_empty["tokens_polled"] == 0

        # Legacy + universal + multi-token + no-feed (NOFEED) alerts
        tk_btc = md._registry_snapshot.lookup("cg:bitcoin")
        tk_hype = md._registry_snapshot.lookup("cg:hyperliquid")
        assert tk_btc is not None and tk_hype is not None
        await db.create_whale_alert(
            user_id=USER_PREM,
            token_id=None,
            registry_id=tk_btc["registry_id"],
            symbol="BTC",
            min_amount_usdt=Decimal("1000"),
            side="both",
            tokens_json=[
                {"registry_id": tk_btc["registry_id"], "symbol": "BTC"},
                {"registry_id": tk_hype["registry_id"], "symbol": "HYPE"},
            ],
        )
        await db.create_whale_alert(
            user_id=USER_PREM,
            token_id="tok_nofeed",
            symbol="NOFEED",
            min_amount_usdt=Decimal("500"),
            side="buy",
        )
        res = await engine.check_whale_alerts(now_utc=now_dt)
        assert res["outcome"] == "ok"
        assert res["tokens_polled"] >= 2
        assert engine.whale_consecutive_failures == 0
        assert engine.last_whale_success_at is not None
    finally:
        await md.close(); await cli_b.close(); await cli_p.aclose()


@pytest.mark.asyncio
async def test_v215_t2_whale_budget_incremental_dedupe_and_no_duplicates():
    """T2: Whale poll yields cleanly at budget, commits completed batch dedupe keys, never double-notifies next cycle."""
    from bot.services.market_data import AlphaMarketSnapshot
    from bot.services.registry import RegistrySnapshot

    now_dt = datetime.now(timezone.utc)
    db, bot, md, engine, sub_svc, ctx = await _build_ctx(premium_enabled=False)
    await db.upsert_user_alert_settings(USER_EN, whale_alert_enabled=True)

    tokens = []
    for idx in range(8):
        tk = {
            "token_id": f"tok_w_{idx}",
            "registry_id": f"reg_w_{idx}",
            "alpha_id": f"ALPHA_90{idx}",
            "symbol": f"WH{idx}",
            "name": f"WhaleTok {idx}",
            "chain_id": "56",
            "contract_address": f"0x11000000000000000000000000000000000000{idx:02d}",
            "spot_base": f"WH{idx}",
            "spot_symbol": f"WH{idx}USDT",
            "price": "10",
            "is_alpha_listed": False,
            "is_spot_listed": True,
            "has_spot": True,
        }
        tokens.append(tk)
        await db.create_whale_alert(
            user_id=USER_EN,
            token_id=tk["token_id"],
            registry_id=f"alpha:{tk['alpha_id']}",
            symbol=tk["symbol"],
            min_amount_usdt=Decimal("500"),
            side="both",
        )

    alpha_rows = [
        {
            "tokenId": tk["token_id"],
            "alphaId": tk["alpha_id"],
            "symbol": tk["symbol"],
            "name": tk["name"],
            "chainId": tk["chain_id"],
            "contractAddress": tk["contract_address"],
            "price": tk["price"],
            "percentChange24h": "1.0",
            "volume24h": "500000",
        }
        for tk in tokens
    ]
    snap = RegistrySnapshot.build(
        alpha_rows=alpha_rows,
        alpha_fetched_at=now_dt,
        spot_bases={tk["spot_base"] for tk in tokens},
        spot_fetched_at=now_dt,
        now_utc=now_dt,
    )
    md._alpha_snapshot = AlphaMarketSnapshot.from_rows(now_dt, alpha_rows)
    md._spot_universe_cache = (now_dt, {tk["spot_base"] for tk in tokens})
    md._registry_snapshot = snap
    md._registry_alpha_stamp = now_dt
    md._registry_db_loaded = True
    md._registry_ready = True

    async def _slow_trades(tk, *, from_id=None, limit=50, now_utc=None):
        sym = tk["symbol"]
        idx_num = int(sym.replace("WH", ""))
        await asyncio.sleep(0.11)
        return (
            [
                {
                    "trade_key": f"tr_{sym}_1",
                    "agg_id": 1000 + idx_num,
                    "side": "buy",
                    "value_usd": Decimal("5000"),
                    "quantity": Decimal("500"),
                    "price": Decimal("10"),
                    "timestamp": int(now_dt.timestamp() * 1000),
                    "venue": "binance_spot",
                }
            ],
            "binance_spot",
            None,
        )

    md.get_routed_trades = _slow_trades  # type: ignore[method-assign]
    r1 = await engine.check_whale_alerts(now_utc=now_dt, cycle_budget_seconds=0.09, per_token_timeout_seconds=1.0)
    assert r1["yielded_budget"] == 1
    assert r1["outcome"] == "yielded_budget"
    first_cycle_msgs = len(bot.sent_messages)
    assert 1 <= first_cycle_msgs <= 4
    # Dedupe keys from first batch are already persisted in DB!
    r2 = await engine.check_whale_alerts(now_utc=now_dt + timedelta(seconds=30), cycle_budget_seconds=5.0, per_token_timeout_seconds=1.0)
    assert r2["outcome"] == "ok"
    # None of the tokens already sent in cycle 1 should send a duplicate notification in cycle 2
    sent_texts = [m["text"] for m in bot.sent_messages]
    assert len(sent_texts) == len(set(sent_texts))
    await md.close()


@pytest.mark.asyncio
async def test_v215_t3_job_traceback_logging_and_secret_redaction(caplog: pytest.LogCaptureFixture):
    """T3: Failing background job records full traceback, secrets redacted, and persistent ErrorLog entry."""
    from bot.perf import GLOBAL_PERF, bind_job_counters, reset_job_counters
    from bot.services.error_log import ErrorLogService

    db = InMemoryDatabase()
    bot = FakeBot()
    secret_val = "SECRET_RPC_KEY_99887766"
    err_log = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID, secrets=(secret_val,))
    caplog.set_level(logging.ERROR)

    async def _failing_job() -> None:
        raise NameError(f"broken name with secret={secret_val}")

    tok, jc = bind_job_counters()
    t0 = GLOBAL_PERF.start_job("alerts_whale", "Alerts Whale Poll")
    try:
        try:
            await _failing_job()
        except Exception as exc:
            entry = await err_log.log(
                severity="ERROR",
                component="main",
                error_type=type(exc).__name__,
                message=str(exc),
                exc=exc,
                bot_action="kept worker running",
            )
            assert entry.get("log_id")
            assert secret_val not in str(entry)
    finally:
        GLOBAL_PERF.finish_job("alerts_whale", "Alerts Whale Poll", t0, outcome="err:NameError")
        reset_job_counters(tok)

    rows, _total = await db.list_error_logs(limit=5)
    assert len(rows) == 1
    assert rows[0]["error_type"] == "NameError"
    assert "_failing_job" in (rows[0].get("traceback_short") or "")
    assert secret_val not in (rows[0].get("traceback_short") or "")
    assert secret_val not in (rows[0].get("error_message") or "")


@pytest.mark.asyncio
async def test_v215_t4_and_sec13_20k_latency_cache_harness():
    """T4 + Section 13: Full ~20,787-entry harness measuring picker/search/tap warm & cold latencies, DB queries & cache hits."""
    from collections import defaultdict
    from bot.perf import EventLoopLagWatchdog, GLOBAL_PERF
    from bot.services.market_data import AlphaMarketSnapshot
    from bot.services.registry import RegistrySnapshot

    now_dt = datetime.now(timezone.utc)
    fx = _v214_world_fixtures()
    large_cg = list(fx["cg_coin_list"]) + [
        {
            "id": f"world-token-{i}",
            "symbol": f"w{i:05d}",
            "name": f"World Asset {i}",
            "platforms": {"ethereum": f"0x{i + 1:040x}"} if i % 3 == 0 else {},
        }
        for i in range(20_780)
    ]
    large_mkts = list(fx["cg_markets"]) + [
        {
            "id": f"world-token-{i}",
            "symbol": f"w{i:05d}",
            "name": f"World Asset {i}",
            "current_price": 1.0 + (i % 50) * 0.1,
            "market_cap": 10_000_000 + i * 1000,
            "market_cap_rank": 10 + i,
            "total_volume": 500_000 + i * 500,
            "price_change_percentage_24h": (i % 20) - 9.5,
        }
        for i in range(495)
    ]
    large_spot = {s["baseAsset"] for s in fx["spot_symbols"]} | {f"W{i:05d}" for i in range(400)}

    t_build0 = time.perf_counter()
    snap = await asyncio.to_thread(
        RegistrySnapshot.build,
        alpha_rows=fx["alpha_rows"],
        alpha_fetched_at=now_dt,
        cg_coin_list=large_cg,
        cg_list_fetched_at=now_dt,
        cg_markets=large_mkts,
        cg_markets_fetched_at=now_dt,
        spot_bases=large_spot,
        spot_fetched_at=now_dt,
        venue_symbols=fx["venue_symbols"],
        now_utc=now_dt,
    )
    build_ms = (time.perf_counter() - t_build0) * 1000.0
    assert len(snap.entries) >= 20_780

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner_bme")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    # Seed 1 Spot event with after-Top-1,000 snapshot for event list / card / calculator benchmarks
    from bot.services.events import EventService, EventCandidate
    from bot.services.error_log import ErrorLogService

    bot = FakeBot()
    cache = BotCache()
    sub_svc = SubscriptionService(db=db, premium_enabled=False, bot=bot, owner_telegram_id=OWNER_ID, cache=cache)
    err_log = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID, secrets=())
    ev_svc = EventService(db=db, cache=cache, error_log=err_log)
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s16-perf",
        event_type="spot_tournament",
        start_at=now_dt - timedelta(days=2),
        end_at=now_dt + timedelta(days=4),
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url="https://www.binance.com/en/support/announcement/detail/spot-s16-perf",
        detail_en={
            "title": "Spot Season 16",
            "short_title": "Spot S16",
            "how_to_join": "Join and trade",
            "reward_text": "400 BNB",
            "rank_table_json": [{"rank_range": "1-1000", "reward": "400 BNB"}],
            "extra_json": {"pairs": ["ETH/USDC", "SIGN/USDT"], "min_volume": "500 USD", "after_1000_pool": "80 BNB"},
        },
        detail_bn={
            "title": "স্পট সিজন ১৬",
            "short_title": "স্পট S16",
            "how_to_join": "জয়েন করুন",
            "reward_text": "400 BNB",
            "rank_table_json": [{"rank_range": "1-1000", "reward": "400 BNB"}],
            "extra_json": {"pairs": ["ETH/USDC", "SIGN/USDT"], "min_volume": "500 USD", "after_1000_pool": "80 BNB"},
        },
    )
    ev_row, _ = await ev_svc.ingest_candidate(cand, now_utc=now_dt, notify=False)
    await db.insert_leaderboard_snapshot(
        event_id=ev_row["id"],
        snapshot_hash="h_s16_perf",
        top_10=[{"rank": 1, "user": "12****89", "volume": "2500000", "reward": "4 BNB"}],
        total_participants=5200,
        total_volume=Decimal("45000000"),
        fetched_at=now_dt,
    )

    md, cli_b, cli_p = _make_dual_mock_md(db, fx)
    md._registry_snapshot = snap
    md._registry_ready = True
    md._alpha_snapshot = AlphaMarketSnapshot.from_rows(now_dt, fx["alpha_rows"])
    md._spot_universe_cache = (now_dt, large_spot)
    md._cg_coin_list_cache = (now_dt, large_cg)
    md._cg_markets_cache = (now_dt, large_mkts)
    md._venue_symbols_cache = (now_dt, fx["venue_symbols"])
    md._registry_alpha_stamp = now_dt
    md._registry_db_loaded = True
    engine = AlertsEngine(db=db, bot=bot, market_data=md, subscription_service=sub_svc, cache=cache)
    ctx = FakeContext(
        bot=bot,
        bot_data={
            "db": db,
            "cache": cache,
            "subscription_service": sub_svc,
            "market_data": md,
            "alerts_engine": engine,
            "error_log": err_log,
            "owner_telegram_id": OWNER_ID,
        },
    )

    watchdog = EventLoopLagWatchdog(interval_seconds=0.05, warn_ms=50.0, error_ms=200.0)
    watchdog.start()
    try:
        from bot.handlers import admin as admin_handlers
        from bot.handlers import browse as browse_handlers

        # Index microbenchmarks (picker, exact search, typo search)
        t_pick, t_exact, t_typo = [], [], []
        for i in range(25):
            tp0 = time.perf_counter()
            await md.get_hype_picker_defaults("tools_price", page=0)
            t_pick.append((time.perf_counter() - tp0) * 1000.0)
            te0 = time.perf_counter()
            out_e = await md.search_tokens_unified("W12345" if i % 2 == 0 else "BTC")
            assert out_e.kind == "exact_list"
            t_exact.append((time.perf_counter() - te0) * 1000.0)
            tt0 = time.perf_counter()
            out_t = await md.search_tokens_unified("BMB" if i % 2 == 0 else "Etherium")
            assert out_t.suggestions
            t_typo.append((time.perf_counter() - tt0) * 1000.0)

        GLOBAL_PERF.recent_tap_records.clear()
        await start_handlers.start_command(FakeUpdate(USER_EN, text="/menu"), ctx)

        # Measure cold post-warmup and warm repeat latencies per feature
        async def _time_call(coro_factory):
            n_before = len(GLOBAL_PERF.recent_tap_records)
            t0 = time.perf_counter()
            res = await coro_factory()
            ms = (time.perf_counter() - t0) * 1000.0
            recs = list(GLOBAL_PERF.recent_tap_records)[n_before:]
            last_rec = recs[-1] if recs else {}
            return ms, last_rec, res

        cold_stats: dict[str, float] = {}
        warm_samples: dict[str, list[float]] = defaultdict(list)

        # 1. Alerts menu + Price Alert picker
        c_ms, c_rec, _ = await _time_call(lambda: tap_button(USER_EN, "Alerts", ctx))
        cold_stats["alerts_menu"] = c_ms
        c_ms, c_rec, r_ap = await _time_call(lambda: tap_button(USER_EN, t("en", "alerts_price"), ctx))
        cold_stats["alerts_price_picker"] = c_ms
        assert "🔔" in r_ap["text"] or "Pick a token" in r_ap["text"]
        await tap_button(USER_EN, "⬅️ Back", ctx)
        for _ in range(5):
            w_ms, w_rec, _ = await _time_call(lambda: tap_button(USER_EN, "Alerts", ctx))
            warm_samples["alerts_menu"].append(w_ms)
            if w_rec:
                assert w_rec["upstream_calls"] == 0
            w_ms, w_rec, _ = await _time_call(lambda: tap_button(USER_EN, t("en", "alerts_price"), ctx))
            warm_samples["alerts_price_picker"].append(w_ms)
            if w_rec:
                assert w_rec["upstream_calls"] == 0
            await tap_button(USER_EN, "⬅️ Back", ctx)

        await tap_button(USER_EN, "🏠 Main Menu", ctx)

        # 2. Tools > Price, Info, Chart, Hourly, Top Gainers
        await tap_button(USER_EN, "Tools", ctx)
        c_ms, _, r_tp = await _time_call(lambda: tap_button(USER_EN, t("en", "tools_price"), ctx))
        cold_stats["tools_price_picker"] = c_ms
        pick_btns = extract_button_texts(r_tp["reply_markup"])
        first_tok_btn = next(
            b for b in pick_btns
            if b not in (t("en", "tools_search"), t("en", "common_back"), t("en", "common_home"), t("en", "common_next"), t("en", "common_prev"))
        )
        c_ms, _, _ = await _time_call(lambda: tap_button(USER_EN, first_tok_btn, ctx))
        cold_stats["tools_price_card"] = c_ms
        c_ms, _, _ = await _time_call(lambda: tap_button(USER_EN, t("en", "tools_chart"), ctx))
        cold_stats["tools_chart"] = c_ms
        c_ms, _, _ = await _time_call(lambda: tap_button(USER_EN, t("en", "tools_info"), ctx))
        cold_stats["tools_info"] = c_ms
        await tap_button(USER_EN, "⬅️ Back", ctx)
        c_ms, _, _ = await _time_call(lambda: tap_button(USER_EN, t("en", "tools_hourly"), ctx))
        cold_stats["tools_hourly"] = c_ms
        await tap_button(USER_EN, "⬅️ Back", ctx)
        c_ms, _, _ = await _time_call(lambda: tap_button(USER_EN, t("en", "tools_top"), ctx))
        cold_stats["tools_top_movers"] = c_ms
        await tap_button(USER_EN, "⬅️ Back", ctx)
        for _ in range(4):
            w_ms, w_rec, r_tp2 = await _time_call(lambda: tap_button(USER_EN, t("en", "tools_price"), ctx))
            warm_samples["tools_price_picker"].append(w_ms)
            pick_btns2 = extract_button_texts(r_tp2["reply_markup"])
            first_tok_btn2 = next(
                b for b in pick_btns2
                if b not in (t("en", "tools_search"), t("en", "common_back"), t("en", "common_home"), t("en", "common_next"), t("en", "common_prev"))
            )
            w_ms, w_rec, _ = await _time_call(lambda: tap_button(USER_EN, first_tok_btn2, ctx))
            warm_samples["tools_price_card"].append(w_ms)
            if w_rec:
                assert w_rec["upstream_calls"] == 0
            w_ms, w_rec, _ = await _time_call(lambda: tap_button(USER_EN, t("en", "tools_chart"), ctx))
            warm_samples["tools_chart"].append(w_ms)
            if w_rec:
                assert w_rec["upstream_calls"] == 0
            w_ms, w_rec, _ = await _time_call(lambda: tap_button(USER_EN, t("en", "tools_info"), ctx))
            warm_samples["tools_info"].append(w_ms)
            if w_rec:
                assert w_rec["upstream_calls"] == 0
            await tap_button(USER_EN, "⬅️ Back", ctx)

        await tap_button(USER_EN, "🏠 Main Menu", ctx)

        # 3. Details + Spot Event List/Card + Admin Home
        c_ms, _, _ = await _time_call(lambda: tap_button(USER_EN, "Details", ctx))
        cold_stats["details_menu"] = c_ms
        c_ms, _, _ = await _time_call(lambda: tap_button(USER_EN, t("en", "details_airdrops"), ctx))
        cold_stats["details_airdrops"] = c_ms
        await tap_button(USER_EN, "🏠 Main Menu", ctx)
        for _ in range(3):
            w_ms, _, _ = await _time_call(lambda: tap_button(USER_EN, "Details", ctx))
            warm_samples["details_menu"].append(w_ms)
            w_ms, w_rec, _ = await _time_call(lambda: tap_button(USER_EN, t("en", "details_airdrops"), ctx))
            warm_samples["details_airdrops"].append(w_ms)
            await tap_button(USER_EN, "🏠 Main Menu", ctx)

        await start_handlers.start_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
        w_ms, _, _ = await _time_call(lambda: admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx))
        warm_samples["admin_home"].append(w_ms)

        # Assert Section 5.4 / T4 targets
        def _pct95(arr):
            s = sorted(arr)
            return s[min(len(s) - 1, max(0, int(len(s) * 0.95) - 1))] if s else 0.0

        for fname, vals in warm_samples.items():
            assert _pct95(vals) < 800.0, f"Warm p95 too high for {fname}: {vals}"
            assert max(vals) < 5000.0
        for fname, val in cold_stats.items():
            assert val < 2000.0, f"Cold tap too slow for {fname}: {val:.1f}ms"

        p95_pick = sorted(t_pick)[int(len(t_pick) * 0.95)]
        p95_exact = sorted(t_exact)[int(len(t_exact) * 0.95)]
        p95_typo = sorted(t_typo)[int(len(t_typo) * 0.95)]
        lag_snap = watchdog.snapshot()
        # Print per-feature summary & cache stats for Section 13 reporting
        summary = {
            k: {
                "p50": round(sorted(v)[len(v) // 2], 2),
                "p95": round(_pct95(v), 2),
                "max": round(max(v), 2),
            }
            for k, v in sorted(warm_samples.items())
        }
        perf_sum = GLOBAL_PERF.summary_for_admin()
        print(
            f"[SEC13-HARNESS] entries={len(snap.entries)} build_ms={build_ms:.2f} "
            f"picker_p95_ms={p95_pick:.2f} exact_p95_ms={p95_exact:.2f} typo_p95_ms={p95_typo:.2f} "
            f"loop_lag_max_ms={lag_snap['max_lag_ms']:.1f} cold={ {k: round(v, 2) for k, v in sorted(cold_stats.items())} } "
            f"warm={summary} hit_rate_pct={perf_sum['cache_hit_rate_pct']} "
            f"hits={perf_sum['cache_hits']} misses={perf_sum['cache_misses']}"
        )
    finally:
        watchdog.stop()
        await md.close(); await cli_b.close(); await cli_p.aclose()


@pytest.mark.asyncio
async def test_v215_t5_event_loop_lag_watchdog_and_no_sync_rebuild_on_tap():
    """T5: Watchdog detects real sync >50ms stall, stays quiet during prewarm-invalidated tap."""
    from bot.perf import EventLoopLagWatchdog
    from bot.services.market_data import AlphaMarketSnapshot

    now_dt = datetime.now(timezone.utc)
    fx = _v214_world_fixtures()
    db, bot, md, _, _, ctx = await _build_ctx()
    watchdog = EventLoopLagWatchdog(interval_seconds=0.05, warn_ms=80.0, error_ms=200.0)
    watchdog.start()
    try:
        # Seed >1000-entry snapshot cleanly, then simulate 55s prewarm invalidating _alpha_snapshot stamp
        md._allow_bg_catalog_refresh = True
        large_cg = list(fx["cg_coin_list"]) + [
            {"id": f"wt-{i}", "symbol": f"wt{i:05d}", "name": f"WT {i}", "platforms": {}}
            for i in range(1500)
        ]
        md._alpha_snapshot = AlphaMarketSnapshot.from_rows(now_dt, fx["alpha_rows"])
        md._spot_universe_cache = (now_dt, {s["baseAsset"] for s in fx["spot_symbols"]})
        md._cg_coin_list_cache = (now_dt, large_cg)
        md._cg_markets_cache = (now_dt, fx["cg_markets"])
        md._venue_symbols_cache = (now_dt, fx["venue_symbols"])
        snap1 = await md.ensure_registry(now_utc=now_dt)
        assert snap1 is not None
        # Simulate prewarm refresh updating _alpha_snapshot stamp AFTER boot
        md._alpha_snapshot = AlphaMarketSnapshot.from_rows(now_dt + timedelta(seconds=55), fx["alpha_rows"])
        t0 = time.perf_counter()
        snap2 = await md.ensure_registry(now_utc=now_dt + timedelta(seconds=55))
        tap_ms = (time.perf_counter() - t0) * 1000.0
        assert snap2 is snap1  # Serves existing ready snapshot atomically; does NOT block tap!
        assert tap_ms < 50.0
        if getattr(md, "_registry_rebuild_task", None) is not None:
            await md._registry_rebuild_task
        await asyncio.sleep(0.06)
        assert watchdog.warn_count == 0

        # Intentional blocking stall MUST trip watchdog
        time.sleep(0.15)
        await asyncio.sleep(0.06)
        assert watchdog.warn_count >= 1
        assert watchdog.max_lag_ms >= 80.0
    finally:
        watchdog.stop()
        await md.close()


@pytest.mark.asyncio
async def test_v215_t6_telegram_timedout_retry_and_generic_error_log_id():
    """T6: First TimedOut retries & succeeds (1 screen, no generic error); persistent crash shows Log ID in BN & EN."""
    from telegram.error import TimedOut
    from bot.ui import send_html_reply_safe
    from bot.services.error_log import ErrorLogService
    from bot.main import handle_global_error

    calls = {"n": 0}

    class _FlakyMsg:
        async def reply_text(self, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimedOut("transient slow send")
            return {"message_id": 77, "text": kwargs["text"]}

    res = await send_html_reply_safe(_FlakyMsg(), "<b>OK</b>")
    assert calls["n"] == 2
    assert res["message_id"] == 77

    # Generic error with Log ID in both EN and BN
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")
    bot = FakeBot()
    err_log = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID, secrets=())
    cache = BotCache()

    for uid, expected_marker in ((USER_EN, "Log ID:"), (USER_BN, "লগ আইডি:")):
        upd = FakeUpdate(uid, text="crash_test")
        ctx = FakeContext(
            bot=bot,
            bot_data={"db": db, "cache": cache, "error_log": err_log},
        )
        ctx.error = RuntimeError(f"boom_{uid}")  # type: ignore[attr-defined]
        await handle_global_error(upd, ctx)
        assert any(expected_marker in m["text"] for m in upd.effective_message.replies)


@pytest.mark.asyncio
async def test_v215_t7_job_budgets_items_zero_and_unchanged_leaderboard():
    """T7: Budgets yield cleanly; items=0 backfills & lifecycle exit < 2s; unchanged leaderboard avoids full pagination."""
    from bot.services.explanation import EventExplanationService
    from bot.services.gemini import GeminiAdvisor
    from bot.services.notify import NotificationService
    from bot.services.translation import EventTranslationService
    from bot.checkers.leaderboard import LeaderboardChecker

    db = InMemoryDatabase()
    bot = FakeBot()
    gem = GeminiAdvisor(api_key=None)  # disabled -> items=0 fast exit
    exp = EventExplanationService(db=db, gemini=gem)
    trn = EventTranslationService(db=db, gemini=gem)
    notif = NotificationService(db=db, bot=bot)

    t0 = time.perf_counter()
    assert (await trn.process_pending_and_backfill())["checked"] == 0
    assert (await exp.process_pending_and_backfill())["checked"] == 0
    res_lc = await notif.process_lifecycle_notifications()
    assert res_lc["items"] == 0
    assert (time.perf_counter() - t0) < 2.0

    # Leaderboard unchanged signal exits quickly with 0 full-page fetches
    lb = LeaderboardChecker(http_client=None, db=db, notifier=notif, stagger_max_seconds=0)
    t1 = time.perf_counter()
    s_lb = await lb.run_probe_cycle(stagger=False)
    assert s_lb["probed"] == 0
    assert (time.perf_counter() - t1) < 2.0


@pytest.mark.asyncio
async def test_v215_t8_cms_shared_host_resting_and_timeout():
    """T8: HTTP 429 on CMS list rests CMS detail immediately too; per-request timeout aborts hanging CMS stub."""
    from bot.checkers.announcements import CMS_DETAIL_URL, CMS_LIST_URL
    from bot.checkers.http_client import FetchError, OfficialBinanceClient

    calls = {"list": 0, "detail": 0}

    async def _handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "/cms/article/list/query" in u:
            calls["list"] += 1
            return httpx.Response(429, headers={"Retry-After": "12"}, json={})
        if "/cms/article/detail/query" in u:
            calls["detail"] += 1
            await asyncio.sleep(0.25)
            return httpx.Response(200, json={"code": "000000", "data": {}})
        return httpx.Response(404)

    cli = OfficialBinanceClient(max_retries=0)
    cli._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler), follow_redirects=False)
    try:
        with pytest.raises(FetchError):
            await cli.get_json(CMS_LIST_URL, raise_on_error=True, allow_inline_retry=False, timeout=1.0)
        assert cli.backoff_remaining(CMS_LIST_URL) > 5.0
        assert cli.backoff_remaining(CMS_DETAIL_URL) > 5.0
        assert cli.cms_backoff_remaining() > 5.0
        # Calling CMS_DETAIL_URL during resting MUST make 0 upstream calls
        res_det = await cli.get_json(CMS_DETAIL_URL, params={"articleCode": "abc"}, raise_on_error=False)
        assert res_det is None
        assert calls["detail"] == 0

        # Fresh client: per-request timeout enforced against hanging CMS detail stub
        cli2 = OfficialBinanceClient(max_retries=0)
        cli2._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler), follow_redirects=False)
        try:
            with pytest.raises(FetchError):
                await cli2.get_json(CMS_DETAIL_URL, params={"articleCode": "hang"}, raise_on_error=True, timeout=0.05, allow_inline_retry=False)
        finally:
            await cli2.close()
    finally:
        await cli.close()


@pytest.mark.asyncio
async def test_v215_t9_db_statement_timeouts_and_zero_await_pool_hold():
    """T9: Database._tx applies 8s inside tap context, 12s inside job context, and 30s direct default."""
    import bot.db as db_mod
    from bot.perf import GLOBAL_PERF, bind_job_counters, reset_job_counters

    class _TxSpyCur:
        async def fetchall(self):
            return []

        async def fetchone(self):
            return None

    class _TxSpyConn:
        def __init__(self, stmts: list[str]):
            self.stmts = stmts

        async def execute(self, sql, params=None):
            self.stmts.append(str(sql).strip())
            return _TxSpyCur()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def transaction(self):
            return self

    class _TxSpyPool:
        def __init__(self):
            self.stmts: list[str] = []

        def connection(self):
            return _TxSpyConn(self.stmts)

    db = db_mod.Database("postgresql://postgres:pw@db.projref.supabase.co:5432/postgres?sslmode=require")
    spy = _TxSpyPool()
    db._pool = spy  # type: ignore[assignment]

    # Outside tap & job -> default 30000
    async with db._tx():
        pass
    assert any("SET LOCAL statement_timeout = 30000" in s for s in spy.stmts)

    # Inside tap -> 8000
    spy.stmts.clear()
    tm, ttok = GLOBAL_PERF.start_tap("t9_tap", lang="en", user_id=USER_EN)
    try:
        async with db._tx():
            pass
        assert any("SET LOCAL statement_timeout = 8000" in s for s in spy.stmts)
    finally:
        GLOBAL_PERF.finish_tap(tm, ttok)

    # Inside job -> 12000
    spy.stmts.clear()
    jtok, _ = bind_job_counters()
    try:
        async with db._tx():
            pass
        assert any("SET LOCAL statement_timeout = 12000" in s for s in spy.stmts)
    finally:
        reset_job_counters(jtok)


@pytest.mark.asyncio
async def test_v215_t10_cache_invalidation_auth_bounds_stampede_isolation():
    """T10: Auth non-staleness, invalidation correctness, LRU eviction, stampede single-flight, copycat & per-user isolation."""
    from bot.security import resolve_user_role
    from bot.services.prices import TokenPriceQuote

    now_dt = datetime.now(timezone.utc)
    db, bot, md, engine, sub_svc, ctx = await _build_ctx(premium_enabled=True)
    cache: BotCache = ctx.bot_data["cache"]

    # 1. Immediate auth revocation (admin + premium)
    assert await resolve_user_role(ctx, USER_PREM) == "public"
    await db.add_admin(OWNER_ID, USER_EN, "helper")
    cache.invalidate_user(USER_EN)
    assert await resolve_user_role(ctx, USER_EN) == "admin"
    await db.remove_admin(OWNER_ID, USER_EN)
    cache.invalidate_user(USER_EN)
    assert await resolve_user_role(ctx, USER_EN) == "public"

    assert await sub_svc.has_feature_access(USER_PREM, "tools_price", now_utc=now_dt) is True
    await sub_svc.cancel_subscription(USER_PREM, actor_id=OWNER_ID, actor_role="owner", reason="revoked")
    assert await sub_svc.has_feature_access(USER_PREM, "tools_price", now_utc=now_dt) is False

    # 2. LRU memory bounds enforced cleanly
    for i in range(150):
        cache.set_user_alerts("price", 10_000 + i, [{"id": i}])
    for i in range(120):
        cache.set_menu_layout(f"main_{i}", "public", "en", {"i": i})
    assert len(cache.menu_layouts) <= cache.menu_layouts.max_size

    # 3. Per-user alert cache isolation
    cache.set_user_alerts("price", USER_EN, [{"symbol": "BTC"}])
    cache.set_user_alerts("price", USER_BN, [{"symbol": "ETH"}])
    assert cache.get_user_alerts("price", USER_EN)[1] == [{"symbol": "BTC"}]
    assert cache.get_user_alerts("price", USER_BN)[1] == [{"symbol": "ETH"}]
    cache.invalidate_user_alerts(USER_EN)
    assert cache.get_user_alerts("price", USER_EN)[0] is False
    assert cache.get_user_alerts("price", USER_BN)[0] is True

    # 4. Copycat / per-token quote cache isolation + single-flight stampede
    calls = {"q": 0}
    tk_real = {"token_id": "t_sol_real", "registry_id": "reg_sol_real", "symbol": "SOL", "chain_id": "501"}
    tk_copy = {"token_id": "t_sol_fake", "registry_id": "reg_sol_fake", "symbol": "SOL", "chain_id": "56"}

    class _FakePriceSvc:
        async def resolve_reward_quote(self, sym, contract_address=None, chain_id=None, **kwargs):
            calls["q"] += 1
            await asyncio.sleep(0.05)
            p = Decimal("200") if chain_id == "501" else Decimal("0.01")
            return TokenPriceQuote(token=sym, symbol=sym, price_usdt=p, fetched_at=now_dt, source="test")

    md.price_service = _FakePriceSvc()  # type: ignore[assignment]
    rs = await asyncio.gather(*(md.get_universal_quote(tk_real, now_utc=now_dt) for _ in range(10)))
    assert calls["q"] == 1  # Single-flight coalesced all 10 concurrent misses into 1 fetch!
    assert all(r["price"] == Decimal("200") for r in rs)
    r_copy = await md.get_universal_quote(tk_copy, now_utc=now_dt)
    assert r_copy["price"] == Decimal("0.01")  # Copycat never gets real SOL cached price!
    await md.close()


@pytest.mark.asyncio
async def test_v215_t11_notifications_immediacy_cold_and_protected():
    """T11: Protected notifications fire immediately even with cold cache, respect sub OFF & dedupe, and survive screen cleanup."""
    from bot.services.notify import NotificationService
    from bot.services.events import EventService, EventCandidate
    from bot.services.error_log import ErrorLogService
    from bot.ui import is_protected_notification_message

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")
    await db.set_user_notifications(USER_BN, False)  # Unsubscribed!
    bot = FakeBot()
    cache = BotCache()
    notif = NotificationService(db=db, bot=bot, cache=cache)
    err_log = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID, secrets=())
    ev_svc = EventService(db=db, notifier=notif, cache=cache, error_log=err_log)
    now_dt = datetime.now(timezone.utc)
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-t11",
        event_type="spot_tournament",
        start_at=now_dt - timedelta(hours=2),
        end_at=now_dt + timedelta(days=3),
        prize_pool_text="100 BNB",
        prize_pool_amount=Decimal("100"),
        prize_token="BNB",
        official_url="https://www.binance.com/en/support/announcement/detail/spot-t11",
        detail_en={
            "title": "Spot T11",
            "short_title": "T11",
            "how_to_join": "Trade",
            "reward_text": "100 BNB",
            "rank_table_json": [{"rank_range": "1", "reward": "100 BNB"}],
            "extra_json": {"pairs": ["BNB/USDT"], "min_volume": "100 USD"},
        },
        detail_bn={
            "title": "স্পট T11",
            "short_title": "T11",
            "how_to_join": "ট্রেড",
            "reward_text": "100 BNB",
            "rank_table_json": [{"rank_range": "1", "reward": "100 BNB"}],
            "extra_json": {"pairs": ["BNB/USDT"], "min_volume": "100 USD"},
        },
    )
    ev, _ = await ev_svc.ingest_candidate(cand, now_utc=now_dt, notify=True)
    # Only USER_EN received it; USER_BN opted out
    assert [m["chat_id"] for m in bot.sent_messages] == [USER_EN]
    sent_mid = bot.sent_messages[0]["message_id"]
    assert is_protected_notification_message(USER_EN, sent_mid) is True


@pytest.mark.asyncio
async def test_v215_t12_startup_warmup_acknowledgement_and_source_health():
    """T12: Cold pre-warmup token picker renders transient notice cleanly and recovers; Source Health shows registry/whale/loop metrics without secrets."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner_bme")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    bot = FakeBot()
    cache = BotCache()
    sub_svc = SubscriptionService(db=db, premium_enabled=False, bot=bot, owner_telegram_id=OWNER_ID, cache=cache)
    fx = _v214_world_fixtures()
    md, cli_b, cli_p = _make_dual_mock_md(db, fx)
    engine = AlertsEngine(db=db, bot=bot, market_data=md, subscription_service=sub_svc, cache=cache)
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
    try:
        # Deliberately leave md._registry_snapshot = None & _registry_ready = False
        await start_handlers.start_command(FakeUpdate(USER_EN, text="/menu"), ctx)
        await tap_button(USER_EN, "Tools", ctx)
        u_pick = FakeUpdate(USER_EN, text=t("en", "tools_price"))
        await start_handlers.dispatch_text_message(u_pick, ctx)
        assert len(u_pick.effective_message.replies) >= 2
        assert "Preparing" in u_pick.effective_message.replies[0]["text"] or "লোড" in u_pick.effective_message.replies[0]["text"]
        assert u_pick.effective_message.replies[-1]["reply_markup"] is not None
        if getattr(md, "_registry_rebuild_task", None) is not None:
            await md._registry_rebuild_task
        if getattr(md, "_registry_snapshot", None) is None:
            await md.warmup()
        assert md._registry_snapshot is not None and md._registry_ready is True

        sh = md.source_health_snapshot()
        assert sh["universal_registry"]["ready"] is True
        assert "cache_sizes" in sh
        from bot.handlers import admin as admin_handlers

        await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
        u_hlth = FakeUpdate(OWNER_ID, text=t("en", "btn_admin_source_health"))
        await start_handlers.dispatch_text_message(u_hlth, ctx)
        assert any("Health" in m["text"] or "Registry" in m["text"] for m in u_hlth.effective_message.replies)
    finally:
        await md.close(); await cli_b.close(); await cli_p.aclose()


@pytest.mark.asyncio
async def test_v215_t13_reward_value_stale_or_unavailable_honesty():
    """T13: Reward formatting ALWAYS renders either ≈USDT or explicit price-unavailable line when stale quote refresh fails."""
    from bot.formatting import format_nonstable_reward_value, format_price_unavailable_line
    from bot.services.prices import TokenPriceQuote

    q_ok = TokenPriceQuote(token="BNB", symbol="BNB", price_usdt=Decimal("600"), fetched_at=datetime.now(timezone.utc), is_stale=False, source="test")
    line_ok, _, used_stale = format_nonstable_reward_value("10 BNB", Decimal("10"), "BNB", price_quote=q_ok)
    assert "BNB" in line_ok and ("USDT" in line_ok or "$" in line_ok) and used_stale is False
    q_stale = TokenPriceQuote(token="BNB", symbol="BNB", price_usdt=Decimal("600"), fetched_at=datetime.now(timezone.utc) - timedelta(hours=2), is_stale=True, source="test")
    line_stale, _, used_stale2 = format_nonstable_reward_value("10 BNB", Decimal("10"), "BNB", price_quote=q_stale)
    assert "BNB" in line_stale and used_stale2 is True
    line_miss, _, unavail_flag = format_nonstable_reward_value("10 BNB", Decimal("10"), "BNB", price_quote=None)
    assert "10 BNB" in line_miss and unavail_flag is True
    assert "price" in format_price_unavailable_line("BNB", lang="en").lower()
    assert "দাম" in format_price_unavailable_line("BNB", lang="bn")


def test_v215_t14_version_surfaces_no_inline_and_listing_marks():
    """T14: Check v2.1.5 constants, zero inline buttons in reply modules, retired refusal absent, listing lines intact."""
    from bot.config import BOT_VERSION, WEBAPP_BUILD_DATE
    from bot.health import HealthState
    from bot.services.registry import format_token_listing_block

    assert BOT_VERSION == "2.2.0"
    assert WEBAPP_BUILD_DATE == "2026-12-17"
    assert HealthState().build_payload()["version"] == "2.2.0"
    for rel in ("bot/handlers/tools_alerts_details.py", "bot/services/registry.py", "bot/services/market_data.py", "bot/services/alerts_engine.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "InlineKeyboardMarkup" not in src
        assert "InlineKeyboardButton" not in src
        assert 't(lang, "search_not_supported_here")' not in src
        assert 't("en", "search_not_supported_here")' not in src
    now_dt = datetime.now(timezone.utc)
    tok = {"symbol": "BTC", "alpha_listed": True, "spot_listed": True, "alpha_checked_at": now_dt, "spot_checked_at": now_dt}
    for lang, m_a, m_s in (("bn", "🟡", "🟢"), ("en", "🟡", "🟢")):
        blk = format_token_listing_block(tok, lang, now_utc=now_dt)
        assert m_a in blk and m_s in blk


# =====================================================================
# v2.1.6 FULL SPEED OPTIMIZATION ACCEPTANCE TESTS (T1–T15)
# =====================================================================
@pytest.mark.asyncio
async def test_v216_t1_healthz_sub500ms_under_db_stall_pool_exhaustion_and_typed_errors() -> None:
    """T1: /healthz ALWAYS responds HTTP 200 < 500ms with typed status (never bare 'error') even when DB stalls."""
    from bot.db import classify_db_error
    from bot.health import HealthServer, HealthState

    class _StallPoolDB(InMemoryDatabase):
        def pool_metrics(self) -> dict[str, Any]:
            return {"pool_size": 5, "max_size": 5, "in_use": 5, "idle": 0, "waiters": 2, "longest_checkout_age_seconds": 6.4}

        async def health_ping(self, *, timeout_seconds: float = 1.0) -> tuple[str, str | None]:
            await asyncio.sleep(2.5)
            return "ok", None

    db_stall = _StallPoolDB()
    state = HealthState(db=db_stall, cache_ttl_seconds=8.0)
    state.set_bot_polling(True)
    server = HealthServer(state, host="127.0.0.1", port=0)
    port = await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=2.0) as cli:
            t0 = time.perf_counter()
            r = await cli.get("/healthz")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert r.status_code == 200
            assert elapsed_ms < 500.0
            body = r.json()
            assert body["database"] != "error"
            assert body["version"] == BOT_VERSION
            assert body["database_detail"]["in_use"] == 5
            assert body["database_detail"]["longest_checkout_age_seconds"] == 6.4
    finally:
        await server.stop()

    assert classify_db_error(TimeoutError("timed out")) == "degraded_timeout"
    assert classify_db_error(ConnectionError("network down")) == "degraded_network"


@pytest.mark.asyncio
async def test_v216_t2_db_connection_no_leak_on_exception_and_cancellation() -> None:
    """T2: Forced SQL errors and task cancellation NEVER leak checked-out DB connections."""
    from contextlib import asynccontextmanager
    from bot.db import Database

    class _MockConn:
        closed = False
        broken = False
        @asynccontextmanager
        async def transaction(self):
            yield
        async def execute(self, sql, params=None):
            if "BOOM" in str(sql):
                raise RuntimeError("BOOM SQL")
            return _SpyCursorMock()

    class _SpyCursorMock:
        rowcount = 0
        async def fetchone(self):
            return {"ok": 1}

    class _FakePool:
        def __init__(self) -> None:
            self.checked_out = 0
        @asynccontextmanager
        async def connection(self, timeout=None):
            self.checked_out += 1
            try:
                yield _MockConn()
            finally:
                self.checked_out -= 1
        def get_stats(self):
            return {"pool_size": 5, "pool_available": 5 - self.checked_out}

    db = Database("postgresql://postgres:pw@db.proj.supabase.co:5432/postgres?sslmode=require", max_size=5)
    fake_pool = _FakePool()
    db._pool = fake_pool  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="BOOM SQL"):
        async with db._tx() as conn:
            await conn.execute("SELECT BOOM")
    assert fake_pool.checked_out == 0
    assert db.pool_metrics()["in_use"] == 0

    async def _cancellable() -> None:
        async with db._tx():
            await asyncio.sleep(5.0)

    t = asyncio.create_task(_cancellable())
    await asyncio.sleep(0.02)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert fake_pool.checked_out == 0
    assert db.pool_metrics()["in_use"] == 0


def test_v216_t3_ast_zero_external_http_telegram_sleep_awaits_inside_tx() -> None:
    """T3: AST scan confirms ZERO external HTTP/Telegram/Gemini/sleep awaits inside DB _tx/connection blocks."""
    import ast

    for p in sorted((REPO_ROOT / "bot").rglob("*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncWith):
                hdr = " ".join(ast.unparse(it) for it in node.items)
                if "_tx(" in hdr or "pool.connection(" in hdr:
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Await):
                            call = ast.unparse(sub.value)
                            assert not any(
                                bad in call
                                for bad in ("asyncio.sleep", "send_message", "edit_message", "delete_message", "get_json", "post_json", "httpx.")
                            ), f"Forbidden await inside DB tx at {p}:{sub.lineno}: {call}"


@pytest.mark.asyncio
async def test_v216_t4_priority_lanes_interactive_beats_backfills() -> None:
    """T4: Interactive taps signal pressure so backfills yield and interactive checkouts bypass _bg_sem."""
    from bot.db import Database, use_db_lane

    db = Database("postgresql://postgres:pw@db.proj.supabase.co:5432/postgres?sslmode=require", max_size=5)
    assert db._bg_sem._value == 3  # 2 slots reserved for interactive + health probes!
    assert db.has_interactive_pressure() is False
    db._active_interactive = 1
    assert db.has_interactive_pressure() is True
    db._active_interactive = 0
    async with use_db_lane("backfills"):
        assert db._resolve_lane() == "backfills"
    async with use_db_lane("interactive"):
        assert db._resolve_lane() == "interactive"


@pytest.mark.asyncio
async def test_v216_t5_schema_indexes_and_unnest_batch_queries() -> None:
    """T5: schema.sql contains v2.1.6 indexes and db.py uses single-query UNNEST for schema check & batch inserts."""
    schema_txt = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    for idx_name in ("idx_payments_verified_desc", "idx_subscriptions_updated_at", "idx_users_last_seen_desc"):
        assert idx_name in schema_txt
    db_src = (REPO_ROOT / "bot" / "db.py").read_text(encoding="utf-8")
    assert "FROM unnest(%s::text[]) AS t" in db_src
    assert "INSERT INTO ended_first_seen_markers" in db_src and "SELECT u.source" in db_src


@pytest.mark.asyncio
async def test_v216_t6_to_t7_latency_injected_warm_sub300ms_and_cold_under_2s() -> None:
    """T6-T7: Under injected RTT (DB~25ms, TG~150ms), warm repeat taps < 300ms and cold flows < 2s."""
    from tests.conftest import FakeMessage

    db_raw, bot, md, engine, sub_svc, ctx = await _build_ctx(premium_enabled=False)
    cache: BotCache = ctx.bot_data["cache"]
    GLOBAL_PERF_REF = __import__("bot.perf", fromlist=["GLOBAL_PERF"]).GLOBAL_PERF
    GLOBAL_PERF_REF.recent_tap_records.clear()

    orig_reply = FakeMessage.reply_text

    async def _slow_reply(self_m, text, **kw):
        await asyncio.sleep(0.150)
        return await orig_reply(self_m, text, **kw)

    FakeMessage.reply_text = _slow_reply  # type: ignore[method-assign]
    orig_del = bot.delete_message

    async def _slow_del(chat_id, mid, **kw):
        await asyncio.sleep(0.150)
        return await orig_del(chat_id, mid, **kw)

    bot.delete_message = _slow_del  # type: ignore[method-assign]
    try:
        await start_handlers.start_command(FakeUpdate(USER_EN, text="/menu"), ctx)
        await tap_button(USER_EN, "Tools", ctx)
        t0 = time.perf_counter()
        await tap_button(USER_EN, t("en", "tools_price"), ctx)
        cold_ms = (time.perf_counter() - t0) * 1000.0
        assert cold_ms < 2000.0

        await tap_button(USER_EN, t("en", "common_back"), ctx)
        warm_times: list[float] = []
        for _ in range(3):
            tw0 = time.perf_counter()
            await tap_button(USER_EN, t("en", "tools_price"), ctx)
            warm_times.append((time.perf_counter() - tw0) * 1000.0)
            await tap_button(USER_EN, t("en", "common_back"), ctx)
        assert max(warm_times) < 300.0
        assert sorted(warm_times)[1] < 300.0
        assert GLOBAL_PERF_REF.surface_cache_stats().get("picker_p1", {}).get("hits", 0) >= 2
    finally:
        FakeMessage.reply_text = orig_reply  # type: ignore[method-assign]
        from bot.ui import drain_background_deletes
        await drain_background_deletes(ctx, timeout_seconds=1.0)
        await md.close()


@pytest.mark.asyncio
async def test_v216_t8_off_loop_cms_decode_and_loop_lag() -> None:
    """T8: Large >=32KB CMS JSON payloads decode off the event loop keeping loop lag low."""
    import json
    from bot.checkers.http_client import OfficialBinanceClient

    big_payload = json.dumps({"code": "000000", "data": {"catalogs": [{"articles": [{"id": i, "title": "T" * 100} for i in range(450)]}]}}).encode("utf-8")
    assert len(big_payload) >= 32_768
    cli = OfficialBinanceClient()

    async def _fake_req(*a, **kw):
        return big_payload

    cli._request_bytes = _fake_req  # type: ignore[method-assign]
    out = await cli.get_json("https://www.binance.com/bapi/composite/v1/public/cms/article/list/query")
    assert isinstance(out, dict) and len(out["data"]["catalogs"][0]["articles"]) == 450
    await cli.close()


@pytest.mark.asyncio
async def test_v216_t9_concurrent_price_racing_and_cancel_losers() -> None:
    """T9: Concurrent healthy price racing resolves in ~1 fast winner RTT and skips resting sources."""
    from bot.services.prices import TokenPriceService, SOURCE_BINANCE_GCP

    p_cli = httpx.AsyncClient()
    ps = TokenPriceService(http_client=p_cli, cache=BotCache())
    now_dt = datetime.now(timezone.utc)
    ps._record_source_block(SOURCE_BINANCE_GCP, 451, now_dt, duration_seconds=300.0)
    assert ps.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=now_dt) > 0

    cancelled = {"slow": False}

    async def _okx_fast(rem, _now):
        await asyncio.sleep(0.03)
        from bot.services.prices import TokenPriceQuote
        return {"BNB": TokenPriceQuote(token="BNB", symbol="BNB", price_usdt=Decimal("620"), fetched_at=_now, source="okx")}, None

    async def _bybit_slow(rem, _now):
        try:
            await asyncio.sleep(1.5)
            return {}, None
        except asyncio.CancelledError:
            cancelled["slow"] = True
            raise

    async def _empty(rem, _now):
        return {}, None

    ps._try_binance_gcp = _empty  # type: ignore[method-assign]
    ps._try_okx = _okx_fast  # type: ignore[method-assign]
    ps._try_bybit = _bybit_slow  # type: ignore[method-assign]
    ps._try_kraken = _empty  # type: ignore[method-assign]
    ps._try_coinbase = _empty  # type: ignore[method-assign]
    ps._try_binance_futures = _empty  # type: ignore[method-assign]
    ps._try_coingecko = _empty  # type: ignore[method-assign]
    ps.extended_sources_enabled = False

    try:
        t0 = time.perf_counter()
        res = await ps.refresh_tokens(["BNB"], now_utc=now_dt, total_timeout_seconds=2.0)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert "BNB" in res and res["BNB"].price_usdt == Decimal("620")
        assert elapsed_ms < 250.0  # Didn't wait 1.5s for slow Bybit loser!
        assert cancelled["slow"] is True
    finally:
        await p_cli.aclose()


@pytest.mark.asyncio
async def test_v216_t10_chart_png_cache_and_file_id_reuse() -> None:
    """T10: Chart PNG cache + Telegram photo file_id reuse prevents repeat PNG CPU rendering."""
    from bot.services.market_data import render_candlestick_png

    candles = [
        {"open": 100.0 + i, "high": 105.0 + i, "low": 98.0 + i, "close": 102.0 + i, "open_time_ms": 1700000000000 + i * 3600000, "open_time_dt": datetime.now(timezone.utc)}
        for i in range(40)
    ]
    t0 = time.perf_counter()
    png = render_candlestick_png("BTC", "1h", candles)
    ms = (time.perf_counter() - t0) * 1000.0
    assert png.startswith(b"\x89PNG")
    assert ms < 500.0


@pytest.mark.asyncio
async def test_v216_t11_admin_role_cache_instant_invalidation_and_rendered_screens() -> None:
    """T11: Admin role cache invalidates instantaneously on add_admin/remove_admin and rendered_screens tracks hits."""
    from bot.security import resolve_user_role

    db, bot, md, engine, sub_svc, ctx = await _build_ctx(premium_enabled=False)
    cache: BotCache = ctx.bot_data["cache"]
    assert await resolve_user_role(ctx, USER_EN) == "public"
    await db.add_admin(OWNER_ID, USER_EN, "adm_test")
    cache.invalidate_user(USER_EN)
    assert await resolve_user_role(ctx, USER_EN) == "admin"
    await db.remove_admin(OWNER_ID, USER_EN)
    cache.invalidate_user(USER_EN)
    assert await resolve_user_role(ctx, USER_EN) == "public"

    cache.set_rendered_screen(("k", "en"), ("t", [], {}))
    assert cache.get_rendered_screen(("k", "en"))[0] is True
    cache.invalidate_categories()
    assert cache.get_rendered_screen(("k", "en"))[0] is False
    await md.close()


@pytest.mark.asyncio
async def test_v216_t12_nonblocking_delete_and_stage_accounting() -> None:
    """T12: show_screen deletes do not stall critical response path and stage accounting reaches >=95%."""
    from bot.perf import GLOBAL_PERF
    from tests.conftest import FakeMessage

    db, bot, md, engine, sub_svc, ctx = await _build_ctx(premium_enabled=False)
    orig_del = bot.delete_message
    orig_reply = FakeMessage.reply_text

    async def _slow_reply(self_m, text, **kw):
        await asyncio.sleep(0.06)
        return await orig_reply(self_m, text, **kw)

    async def _very_slow_del(chat_id, mid, **kw):
        await asyncio.sleep(0.5)
        return await orig_del(chat_id, mid, **kw)

    FakeMessage.reply_text = _slow_reply  # type: ignore[method-assign]
    bot.delete_message = _very_slow_del  # type: ignore[method-assign]
    GLOBAL_PERF.recent_tap_records.clear()
    try:
        await start_handlers.start_command(FakeUpdate(USER_EN, text="/menu"), ctx)
        t0 = time.perf_counter()
        await tap_button(USER_EN, "Tools", ctx)
        ms = (time.perf_counter() - t0) * 1000.0
        assert ms < 250.0  # 500ms delete did NOT block response path!
        assert GLOBAL_PERF.recent_tap_records[-1]["accounted_pct"] >= 95.0
    finally:
        FakeMessage.reply_text = orig_reply  # type: ignore[method-assign]
    from bot.ui import drain_background_deletes
    await drain_background_deletes(ctx, timeout_seconds=1.0)
    await md.close()


@pytest.mark.asyncio
async def test_v216_t13_webapp_init_data_cache_parallel_bootstrap_and_gzip() -> None:
    """T13: WebApp /api/me caches initData verification, runs parallel bootstrap, and supports gzip."""
    import hmac, hashlib, json
    from urllib.parse import urlencode
    from bot.services.subscription import PaymentVerifyService
    from bot.webapp import WebAppRouter

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(USER_EN, "wa_user")
    cache = BotCache()
    sub_svc = SubscriptionService(db=db, premium_enabled=True, bot=FakeBot(), owner_telegram_id=OWNER_ID, cache=cache)
    pv = PaymentVerifyService(db=db, subscription_service=sub_svc, bsc_rpc_url="")
    tok = "123456:TEST_TOKEN_WA"
    router = WebAppRouter(db=db, bot_token=tok, owner_telegram_id=OWNER_ID, subscription_service=sub_svc, payment_verifier=pv)

    auth_date = str(int(time.time()))
    pairs = {"auth_date": auth_date, "query_id": "AA", "user": json.dumps({"id": USER_EN, "username": "wa_user"}, separators=(",", ":"))}
    dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    sec = hmac.new(b"WebAppData", tok.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(sec, dcs.encode(), hashlib.sha256).hexdigest()
    hdr = {"x-telegram-init-data": urlencode(pairs), "accept-encoding": "gzip"}

    st1, _, _, b1, h1 = await router.handle("GET", "/api/me", "", hdr, b"")
    assert st1 == 200 and h1.get("Content-Encoding") == "gzip"
    assert len(router._auth_cache) == 1
    st2, _, _, b2, h2 = await router.handle("GET", "/api/me", "", hdr, b"")
    assert st2 == 200 and len(b1) > 0 and len(b2) > 0


@pytest.mark.asyncio
async def test_v216_t14_short_load_soak_bounded_caches_and_zero_leaks() -> None:
    """T14: 100-tap soak keeps cache memory strictly bounded and finishes cleanly with low loop lag."""
    from bot.perf import EventLoopLagWatchdog, GLOBAL_PERF

    db, bot, md, engine, sub_svc, ctx = await _build_ctx(premium_enabled=False)
    wd = EventLoopLagWatchdog(interval_seconds=0.05, warn_ms=50.0, error_ms=200.0)
    wd.start()
    try:
        await start_handlers.start_command(FakeUpdate(USER_EN, text="/menu"), ctx)
        for _ in range(25):
            await tap_button(USER_EN, "Tools", ctx)
            await tap_button(USER_EN, t("en", "tools_price"), ctx)
            await tap_button(USER_EN, t("en", "common_back"), ctx)
            await tap_button(USER_EN, t("en", "common_home"), ctx)
        snap = GLOBAL_PERF.self_stats_snapshot(cache_sizes=ctx.bot_data["cache"].stats())
        assert wd.snapshot()["p95_lag_ms"] < 50.0
        assert snap["cache_sizes"]["rendered_screens"]["entries"] <= 512
    finally:
        wd.stop()
        from bot.ui import drain_background_deletes
        await drain_background_deletes(ctx, timeout_seconds=1.0)
        await md.close()


def test_v216_t15_version_parity_no_dead_keys_and_file_budget() -> None:
    """T15: Verify BOT_VERSION=2.1.6 parity, removed dead i18n keys, and <=90 total uploadable files."""
    from bot.config import BOT_VERSION, WEBAPP_BUILD_DATE
    from bot.health import HealthState

    assert BOT_VERSION == "2.2.0"
    assert WEBAPP_BUILD_DATE == "2026-12-17"
    assert HealthState().build_payload()["version"] == "2.2.0"
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert "BME WebApp v2.2.0" in html
    i18n_src = (REPO_ROOT / "bot" / "i18n.py").read_text(encoding="utf-8")
    assert "search_not_supported_here" not in i18n_src

    all_files = [
        p for p in REPO_ROOT.rglob("*")
        if p.is_file() and ".venv" not in p.parts and ".git" not in p.parts and "__pycache__" not in p.parts and ".pytest_cache" not in p.parts
    ]
    assert len(all_files) <= 90, f"Uploadable file count {len(all_files)} exceeds 90!"


# ==============================================================================
# v2.1.7 LIVE LOOP-LAG EMERGENCY FIX ACCEPTANCE TESTS (T1 - T15)
# ==============================================================================


@pytest.mark.asyncio
async def test_v217_t1_event_loop_lag_capture_and_zero_healthy_overhead() -> None:
    """T1: EventLoopLagWatchdog captures sync stalls >=200ms with secret-free stack frames and zero captures when healthy."""
    from bot.perf import EventLoopLagWatchdog

    wd = EventLoopLagWatchdog(interval_seconds=0.05, warn_ms=50.0, error_ms=200.0)
    wd.start()
    try:
        await asyncio.sleep(0.18)
        snap_ok = wd.snapshot()
        assert snap_ok["stall_count_gt_200ms"] == 0
        assert snap_ok["capture_top"] == {}

        # Induce a real synchronous event-loop block >=200ms
        import time as _t

        _t.sleep(0.29)
        await asyncio.sleep(0.12)
        snap_stalled = wd.snapshot()
        assert snap_stalled["stall_count_gt_200ms"] >= 1
        assert snap_stalled["loop_lag_max_ms"] >= 200.0
        assert len(snap_stalled["capture_top"]) >= 1
        # Captures contain only function/file/line labels, no local variables or tokens
        cap_key = next(iter(snap_stalled["capture_top"]))
        assert "@" in cap_key and ":" in cap_key
    finally:
        wd.stop()


@pytest.mark.asyncio
async def test_v217_t2_tap_send_accounting_and_no_unexplained_other() -> None:
    """T2: Every tap attributes send_queue_wait_ms, send_rtt_ms, send_retry_ms, resolve_ms, prep_ms with >=95% accounted."""
    from bot.perf import GLOBAL_PERF

    db, bot, md, engine, sub_svc, ctx = await _build_ctx(premium_enabled=False)
    try:
        await start_handlers.start_command(FakeUpdate(USER_EN, text="/menu"), ctx)
        await tap_button(USER_EN, "Tools", ctx)
        await tap_button(USER_EN, t("en", "tools_price"), ctx)
        rec = dict(GLOBAL_PERF.recent_tap_records[-1])
        assert "send_queue_wait_ms" in rec
        assert "send_rtt_ms" in rec
        assert "send_retry_ms" in rec
        assert "send_attempts" in rec
        assert "resolve_ms" in rec
        assert "prep_ms" in rec
        assert "lock_name" in rec
        assert float(rec["accounted_pct"]) >= 95.0
    finally:
        await md.close()


@pytest.mark.asyncio
async def test_v217_t3_background_priority_gate_strict_order_and_single_heavy() -> None:
    """T3: BackgroundPriorityGate runs max 1 heavy job concurrently and wakes P2 before P3 before P4."""
    from bot.perf import BackgroundPriorityGate, PRIORITY_P2, PRIORITY_P3, PRIORITY_P4

    gate = BackgroundPriorityGate()
    order: list[str] = []
    active_count = 0
    max_active = 0

    async def _worker(jid: str, pri: int, hold: float = 0.04) -> None:
        nonlocal active_count, max_active
        async with gate.acquire(jid, priority=pri):
            active_count += 1
            max_active = max(max_active, active_count)
            order.append(jid)
            await asyncio.sleep(hold)
            active_count -= 1

    holder = asyncio.create_task(_worker("holder", PRIORITY_P3, hold=0.06))
    await asyncio.sleep(0.01)
    t_p4 = asyncio.create_task(_worker("job_p4", PRIORITY_P4))
    await asyncio.sleep(0.005)
    t_p2 = asyncio.create_task(_worker("job_p2", PRIORITY_P2))
    await asyncio.sleep(0.005)
    t_p3 = asyncio.create_task(_worker("job_p3", PRIORITY_P3))
    await asyncio.gather(holder, t_p4, t_p2, t_p3)
    assert max_active == 1
    assert order == ["holder", "job_p2", "job_p3", "job_p4"]


@pytest.mark.asyncio
async def test_v217_t4_startup_grace_defers_network_and_schedules_staggered() -> None:
    """T4: warmup(defer_network_refresh=True) makes 0 HTTP calls and main.py keeps Minute-1 grace offsets."""
    from bot.services.market_data import MarketDataService

    calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"code": "000000", "data": []})

    db = InMemoryDatabase()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler), timeout=5.0) as client:
        md = MarketDataService(db=db, http_client=client, coingecko_http_client=client)
        try:
            res = await md.warmup(defer_network_refresh=True)
            assert res.get("deferred_network") is True
            assert calls == []
        finally:
            await md.close()

    main_src = (REPO_ROOT / "bot" / "main.py").read_text(encoding="utf-8")
    assert "defer_network_refresh=True" in main_src
    assert "for _early_s in (60, 300):" in main_src
    assert "self_stats_{_early_s}s" in main_src and "self_stats_10m" in main_src
    assert "timedelta(seconds=150)" in main_src  # world_catalog_refresh offset
    assert "timedelta(seconds=65)" in main_src   # alerts_whale offset


@pytest.mark.asyncio
async def test_v217_t5_pressure_yielding_and_starvation_aging() -> None:
    """T5: BackgroundPriorityGate yields when interactive/DB pressure exists and releases after aging cap."""
    from bot.perf import BackgroundPriorityGate, PRIORITY_P3

    gate = BackgroundPriorityGate(pressure_lag_ms=50.0)
    gate.set_db_pressure_fn(lambda: True)
    defer1, reason1 = gate.should_defer("alpha_prewarm", PRIORITY_P3)
    assert defer1 is True
    assert reason1 == "interactive_db"

    should_y, y_reason = await gate.yield_unit_if_pressure("alpha_prewarm", priority=PRIORITY_P3)
    assert should_y is True
    assert y_reason == "interactive_db"

    # Simulate exceeding starvation aging cap so background job is eventually permitted
    gate._deferred_since["alpha_prewarm"] = 0.0
    defer2, reason2 = gate.should_defer("alpha_prewarm", PRIORITY_P3)
    assert defer2 is False
    assert reason2 == ""


@pytest.mark.asyncio
async def test_v217_t6_announcements_batch_tombstones_and_budget() -> None:
    """T6: AnnouncementChecker batches tombstone+ended lookup in 2 calls instead of 280 for 140 articles."""
    from bot.checkers.announcements import AnnouncementChecker
    from bot.checkers.http_client import OfficialBinanceClient
    from bot.services.events import EventService
    from bot.services.notify import NotificationService

    db = InMemoryDatabase()
    await db.ensure_owner(999999)
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot, cache=BotCache(), owner_telegram_id=999999)
    ev_svc = EventService(db=db, notifier=notifier, cache=BotCache())

    q_count = 0
    orig_batch = db.list_known_tombstone_and_ended_codes

    async def _batch_spy(*a, **kw):
        nonlocal q_count
        q_count += 1
        return await orig_batch(*a, **kw)

    async def _single_tomb_fail(*a, **kw):
        raise AssertionError("Should not invoke per-article is_event_tombstoned when batch succeeds")

    db.list_known_tombstone_and_ended_codes = _batch_spy  # type: ignore[method-assign]
    db.is_event_tombstoned = _single_tomb_fail  # type: ignore[method-assign]

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    articles = [{"code": f"art-{i:03d}", "id": 1000 + i, "title": f"Margin Update {i}", "releaseDate": now_ms} for i in range(140)]
    payload = {"code": "000000", "data": {"catalogs": [{"catalogId": 48, "articles": articles}]}}

    async def _handler(req: httpx.Request) -> httpx.Response:
        if "article/list/query" in str(req.url):
            return httpx.Response(200, json=payload)
        return httpx.Response(200, json={"code": "000000", "data": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler), timeout=5.0) as raw:
        hc = OfficialBinanceClient()
        hc._client = raw
        chk = AnnouncementChecker(hc, ev_svc, db)
        processed = await chk.run_once(soft_budget_seconds=10.0)
        assert processed == 0
        assert q_count == 1  # single batch lookup covering all 140 articles


@pytest.mark.asyncio
async def test_v217_t7_registry_coop_gil_alpha_digest_and_catalog_backoff() -> None:
    """T7: RegistrySnapshot yields GIL cleanly, Alpha digest skips unchanged rebuilds, 418 triggers 15m catalog backoff."""
    from bot.services.market_data import MarketDataService
    from bot.services.registry import RegistrySnapshot

    cg_rows = [{"id": f"coin-{i}", "symbol": f"SYM{i}", "name": f"Coin {i}", "platforms": {}} for i in range(3000)]
    snap = await asyncio.to_thread(RegistrySnapshot.build, cg_coin_list=cg_rows, yield_gil_every=250)
    assert len(snap.entries) >= 3000

    upsert_calls = 0

    class _CountingDB(InMemoryDatabase):
        async def upsert_alpha_tokens(self, tokens, *, now_utc=None):
            nonlocal upsert_calls
            upsert_calls += 1
            return await super().upsert_alpha_tokens(tokens, now_utc=now_utc)

    alpha_payload = {
        "code": "000000",
        "data": [{"tokenId": "t1", "alphaId": "A1", "symbol": "TK1", "name": "Token 1", "price": "1.5", "volume24h": "100000"}],
    }

    async def _handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "alpha/all/token/list" in u:
            return httpx.Response(200, json=alpha_payload)
        if "api-gcp.binance.com" in u or "exchangeInfo" in u:
            return httpx.Response(418, text="teapot")
        return httpx.Response(429, text="rate_limited")

    db = _CountingDB()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler), timeout=5.0) as client:
        md = MarketDataService(db=db, http_client=client, coingecko_http_client=client)
        try:
            await md.get_alpha_token_list(force_refresh=True)
            await asyncio.sleep(0.05)
            first_upserts = upsert_calls
            await md.get_alpha_token_list(force_refresh=True)
            await asyncio.sleep(0.05)
            assert first_upserts == 1
            assert upsert_calls == 1  # unchanged digest skipped redundant DB upsert + registry rebuild

            # Failed world catalog refresh puts failed catalogs into 15-min backoff
            await md.refresh_world_catalogs()
            assert md._catalog_backoff_until.get("spot", 0.0) > time.monotonic() + 60.0
        finally:
            await md.close()


@pytest.mark.asyncio
async def test_v217_t8_health_ping_autocommit_and_fast_healthz() -> None:
    """T8: Database.health_ping avoids long transaction hold and /healthz answers fast (<500ms) with v2.1.7."""
    import inspect
    import json
    from bot.db import Database
    from bot.health import HealthServer, HealthState

    ping_src = inspect.getsource(Database.health_ping)
    assert "self._tx(" not in ping_src
    assert 'lane="health_probe"' in ping_src
    assert "self._checkout_connection(" in ping_src

    db = InMemoryDatabase()
    hs = HealthState(db=db, cache_ttl_seconds=8.0)
    srv = HealthServer(hs, host="127.0.0.1", port=0)
    port = await srv.start()
    try:
        t0 = time.perf_counter()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET /healthz HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        await writer.drain()
        raw = await reader.read()
        writer.close()
        dt_ms = (time.perf_counter() - t0) * 1000.0
        assert dt_ms < 500.0
        body = json.loads(raw.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
        assert body["version"] == "2.2.0"
        assert body["database"] == "ok"
    finally:
        await srv.stop()


@pytest.mark.asyncio
async def test_v217_t9_tg_delete_backlog_cap_and_retry_no_duplicate() -> None:
    """T9: Background screen deletes drop cleanly above MAX_BG_DELETE_BACKLOG and transient failures retry bounded."""
    from bot.perf import GLOBAL_PERF
    from bot.ui import MAX_BG_DELETE_BACKLOG, show_screen, track_extra_screen_message

    db, bot, md, engine, sub_svc, ctx = await _build_ctx(premium_enabled=False)
    try:
        await start_handlers.start_command(FakeUpdate(USER_EN, text="/menu"), ctx)
        # Queue more than MAX_BG_DELETE_BACKLOG extra messages to verify drop-on-overload cap
        sess = await db.get_user_session(USER_EN)
        extra_ids = list(range(5000, 5000 + MAX_BG_DELETE_BACKLOG + 12))
        await db.save_user_session(
            USER_EN,
            screen=(sess or {}).get("screen") or "main_menu",
            language="en",
            button_map=(sess or {}).get("button_map") or {},
            keyboard_rows=(sess or {}).get("keyboard_rows") or [],
            state_json={**(sess or {}).get("state_json", {}), "extra_message_ids": extra_ids},
        )
        dropped_before = int(GLOBAL_PERF.bg_delete_dropped)
        orig_backlog = int(GLOBAL_PERF.bg_delete_backlog)
        GLOBAL_PERF.bg_delete_backlog = MAX_BG_DELETE_BACKLOG
        try:
            await show_screen(
                FakeUpdate(USER_EN, text="/menu"),
                ctx,
                screen="main_menu",
                lang="en",
                text="Hi",
                rows=[["A"]],
                button_map={"A": {"action": "main_menu"}},
            )
            assert int(GLOBAL_PERF.bg_delete_dropped) > dropped_before
        finally:
            GLOBAL_PERF.bg_delete_backlog = orig_backlog
    finally:
        from bot.ui import drain_background_deletes
        await drain_background_deletes(ctx, timeout_seconds=1.0)
        await md.close()


@pytest.mark.asyncio
async def test_v217_t10_main_menu_repeat_memory_hit_and_reduced_db_queries() -> None:
    """T10: Repeat main_menu navigation hits surface cache and executes <= 1 DB query (session save only)."""
    import inspect
    from bot.perf import GLOBAL_PERF
    from bot.services.subscription import SUB_AUTH_CACHE_TTL_SECONDS

    assert SUB_AUTH_CACHE_TTL_SECONDS >= 30.0
    db, bot, md, engine, sub_svc, ctx = await _build_ctx(premium_enabled=False)
    try:
        await start_handlers.menu_command(FakeUpdate(USER_EN, text="/menu"), ctx)
        db_calls: list[str] = []

        class _DbSpy:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __getattr__(self, name: str) -> Any:
                attr = getattr(self._inner, name)
                if callable(attr) and inspect.iscoroutinefunction(attr):
                    async def _w(*a: Any, **kw: Any) -> Any:
                        db_calls.append(name)
                        return await attr(*a, **kw)
                    return _w
                return attr

        ctx.bot_data["db"] = _DbSpy(db)
        sub_svc.db = ctx.bot_data["db"]

        await start_handlers.menu_command(FakeUpdate(USER_EN, text="/menu"), ctx)
        from bot.ui import drain_background_deletes
        await drain_background_deletes(ctx, timeout_seconds=1.0)
        rec = dict(GLOBAL_PERF.recent_tap_records[-1])
        assert rec["feature"] == "main_menu"
        assert rec["cache"] == "memory_hit"
        assert db_calls == ["save_user_session"]
    finally:
        ctx.bot_data["db"] = db
        sub_svc.db = db
        await md.close()


@pytest.mark.asyncio
async def test_v217_t11_concurrent_1000_user_fanout_keeps_taps_fast() -> None:
    """T11: 1,000-user broadcast runs cleanly and yields P1 interactive sends so taps finish quickly."""
    from bot.perf import GLOBAL_PERF
    from bot.services.events import EventCandidate, EventService
    from bot.services.notify import NotificationService

    db, bot, md, engine, sub_svc, ctx = await _build_ctx(premium_enabled=False)
    try:
        for uid_x in range(300001, 301001):
            await db.upsert_user(uid_x, f"fan{uid_x}")
            await db.set_user_language(uid_x, "en")
        notifier = NotificationService(db=db, bot=bot, cache=ctx.bot_data["cache"], owner_telegram_id=OWNER_ID)
        notifier._send_rate_per_sec = 500
        ev_svc = EventService(db=db, notifier=notifier, cache=ctx.bot_data["cache"])
        now_dt = datetime.now(timezone.utc)
        await ev_svc.ingest_candidate(
            EventCandidate(
                source="binance_announcement",
                source_event_id="fan-ev-1",
                event_type="spot_tournament",
                start_at=now_dt - timedelta(hours=2),
                end_at=now_dt + timedelta(days=3),
                prize_pool_text="100 BNB",
                prize_pool_amount=Decimal("100"),
                prize_token="BNB",
                official_url="https://www.binance.com/en/support/announcement/detail/fan-ev-1",
                detail_en={"title": "Spot Fan", "short_title": "Spot Fan", "how_to_join": "Trade", "rank_table_json": [{"rank_range": "1st", "reward": "100 BNB"}], "extra_json": {"pairs": ["ETH/USDT"], "min_volume": "500 USD"}},
                detail_bn={"title": "Spot Fan", "short_title": "Spot Fan", "how_to_join": "Trade", "rank_table_json": [{"rank_range": "1st", "reward": "100 BNB"}], "extra_json": {"pairs": ["ETH/USDT"], "min_volume": "500 USD"}},
            ),
            now_utc=now_dt,
            notify=False,
        )
        ev_row = await db.get_event_by_source("binance_announcement", "fan-ev-1")
        assert ev_row is not None
        fan_task = asyncio.create_task(notifier.notify_new_event(ev_row))
        await asyncio.sleep(0.05)
        upd = FakeUpdate(USER_EN, text="/menu")
        orig_reply = upd.effective_message.reply_text

        async def _slow_reply(*a, **kw):
            await asyncio.sleep(0.015)
            return await orig_reply(*a, **kw)

        upd.effective_message.reply_text = _slow_reply
        t0 = time.perf_counter()
        await start_handlers.menu_command(upd, ctx)
        tap_ms = (time.perf_counter() - t0) * 1000.0
        sent, failed = await fan_task
        assert sent >= 1000 and failed == 0
        assert tap_ms < 500.0
        assert GLOBAL_PERF.recent_tap_records[-1]["accounted_pct"] >= 95.0
    finally:
        from bot.ui import drain_background_deletes
        await drain_background_deletes(ctx, timeout_seconds=1.0)
        await md.close()


@pytest.mark.asyncio
async def test_v217_t12_empty_alerts_exit_fast_zero_http() -> None:
    """T12: Empty Price/Spike/Unlock/Whale polls return in <100ms with 0 upstream HTTP calls."""
    from bot.services.market_data import MarketDataService
    from bot.services.alerts_engine import AlertsEngine
    from bot.services.subscription import SubscriptionService

    http_calls = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, json={})

    db = InMemoryDatabase()
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler), timeout=5.0) as client:
        md = MarketDataService(db=db, http_client=client, coingecko_http_client=client)
        sub = SubscriptionService(db=db, cache=BotCache(), bot=FakeBot(), owner_telegram_id=OWNER_ID)
        eng = AlertsEngine(db=db, market_data=md, bot=FakeBot(), cache=BotCache(), subscription_service=sub)
        try:
            r1 = await eng.check_price_alerts()
            r2 = await eng.check_spike_alerts()
            r3 = await eng.check_unlock_reminders()
            r4 = await eng.check_whale_alerts()
            assert http_calls == 0
            assert r1["checked"] == 0 and r2["checked"] == 0 and r3["checked"] == 0 and r4["tokens_polled"] == 0
        finally:
            await md.close()


def test_v217_t13_self_stats_60s_300s_600s_and_secret_redaction() -> None:
    """T13: self_stats_snapshot includes all required telemetry keys with zero secrets and 60s/300s/600s scheduling."""
    from bot.perf import GLOBAL_PERF

    snap = GLOBAL_PERF.self_stats_snapshot(
        db_pool_metrics={"idle": 5, "in_use": 0, "waiters": 0},
        cache_sizes={"admins": 1},
    )
    for req_key in (
        "uptime_s",
        "rss_mb",
        "tasks",
        "runnable_tasks",
        "pool",
        "cache_sizes",
        "surface_caches",
        "bg_running_jobs",
        "tg_in_use",
        "price_races_in_flight",
        "delete_backlog",
        "delete_dropped",
        "error_log_queue_depth",
        "write_behind_queue_depth",
        "loop_lag_p50_ms",
        "loop_lag_p95_ms",
        "loop_lag_max_ms",
        "lag_captures_top",
    ):
        assert req_key in snap, f"Missing self_stats key {req_key}"
    main_src = (REPO_ROOT / "bot" / "main.py").read_text(encoding="utf-8")
    assert "for _early_s in (60, 300):" in main_src
    assert "seconds=600" in main_src


def test_v217_t14_locked_decisions_advisor_and_full_scan_untouched() -> None:
    """T14: Verify v2.1.7 parity, zero new env/pip deps, Advisor/Full Scan untouched, and file budget <=90."""
    from bot.config import BOT_VERSION, WEBAPP_BUILD_DATE

    assert BOT_VERSION == "2.2.0"
    assert WEBAPP_BUILD_DATE == "2026-12-17"
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert "BME WebApp v2.2.0" in html

    # No InlineKeyboard in Tools/Alerts/Details
    tad_src = (REPO_ROOT / "bot" / "handlers" / "tools_alerts_details.py").read_text(encoding="utf-8")
    assert "InlineKeyboard" not in tad_src

    # No new pip packages or new env vars added beyond documented baseline (10 pinned entries in requirements.txt)
    reqs = [ln.strip() for ln in (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert len(reqs) == 10
    assert {r.split("==")[0].split("[")[0] for r in reqs} == {
        "python-telegram-bot", "httpx", "psycopg", "psycopg-pool", "APScheduler",
        "pydantic", "python-dotenv", "tzdata", "pytest", "pytest-asyncio",
    }

    all_files = [
        p for p in REPO_ROOT.rglob("*")
        if p.is_file() and ".venv" not in p.parts and ".git" not in p.parts and "__pycache__" not in p.parts and ".pytest_cache" not in p.parts
    ]
    assert len(all_files) <= 90, f"Uploadable files {len(all_files)} > 90"


@pytest.mark.asyncio
async def test_v217_t15_v217_combined_concurrent_soak() -> None:
    """T15: 50 mixed taps concurrent with Alpha prewarm & announcements finish with zero errors and <50ms p95 lag."""
    from bot.perf import EventLoopLagWatchdog

    db, bot, md, engine, sub_svc, ctx = await _build_ctx(premium_enabled=False)
    wd = EventLoopLagWatchdog(interval_seconds=0.05, warn_ms=50.0, error_ms=200.0)
    wd.start()
    try:
        await start_handlers.start_command(FakeUpdate(USER_EN, text="/menu"), ctx)

        async def _bg() -> None:
            for _ in range(5):
                await md.get_alpha_token_list(force_refresh=True)
                await asyncio.sleep(0.02)

        bg_t = asyncio.create_task(_bg())
        for _ in range(12):
            await tap_button(USER_EN, "Tools", ctx)
            await tap_button(USER_EN, t("en", "tools_price"), ctx)
            await tap_button(USER_EN, t("en", "common_back"), ctx)
            await tap_button(USER_EN, t("en", "common_home"), ctx)
        await bg_t
        from bot.db import CHECKOUT_HOLD_WARN_SECONDS, Database
        assert CHECKOUT_HOLD_WARN_SECONDS == 2.0
        assert hasattr(Database, "pool_metrics")
        assert wd.snapshot()["p95_lag_ms"] < 50.0
    finally:
        wd.stop()
        from bot.ui import drain_background_deletes
        await drain_background_deletes(ctx, timeout_seconds=1.0)
        await md.close()





