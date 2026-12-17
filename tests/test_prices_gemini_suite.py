"""Consolidated Token Price USDT, Exchange Fallbacks, Deploy Fixes, Gemini Diagnostics, BN Translation, Join Guide, and Polite Log tests."""

from __future__ import annotations


# ===========================================================================
# Section 1: test_token_price_usdt.py
# ===========================================================================

import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.checkers.announcements import parse_announcement_to_candidate
from bot.checkers.http_client import OfficialBinanceClient
from bot.checkers.leaderboard import LeaderboardChecker
from bot.formatting import (
    format_per_1000_reward_text,
    format_usd_value,
    render_event_detail,
    render_event_join_guide_view,
    render_leaderboard_notification_short,
    strip_html_to_plain_text,
)
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from bot.services.prices import (
    TokenPriceQuote,
    TokenPriceService,
    is_stablecoin_token,
    token_to_usdt_symbol,
)
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
)
from tests.test_acceptance import NOW_REF, OWNER_ID, SEASON_16_ANNOUNCEMENT

SCI_NOTATION_RE = re.compile(r"\b\d+(?:\.\d+)?[eE][+-]\d+\b")


def test_symbol_mapping_stablecoins_unknown_and_decimal_usd_formatting() -> None:
    """Verify symbol mapping, stablecoin short-circuit, and pure Decimal USD rounding (no sci notation)."""
    assert token_to_usdt_symbol("BNB") == "BNBUSDT"
    assert token_to_usdt_symbol(" sent ") == "SENTUSDT"
    assert token_to_usdt_symbol("$ETH") == "ETHUSDT"
    assert token_to_usdt_symbol("USDT") is None
    assert token_to_usdt_symbol("USDC") is None
    assert token_to_usdt_symbol("FDUSD") is None
    assert token_to_usdt_symbol("bad token!") is None
    assert is_stablecoin_token("USDT") is True
    assert is_stablecoin_token("usdc") is True
    assert is_stablecoin_token("BNB") is False

    # Pure Decimal rounding (normal, cents, tiny sig figs, zero sci notation)
    assert format_usd_value(Decimal("28.4")) == "$28.40"
    assert format_usd_value(Decimal("9.03")) == "$9.03"
    assert format_usd_value(Decimal("5.2")) == "$5.20"
    assert format_usd_value(Decimal("1234.5")) == "$1,234.50"
    assert format_usd_value(Decimal("0.0274")) == "$0.027"
    assert format_usd_value(Decimal("0.0501")) == "$0.05"
    assert format_usd_value(Decimal("0.002673")) == "$0.00267"
    assert format_usd_value(Decimal("0.00004567")) == "$0.0000457"
    for val in (Decimal("0.00004567"), Decimal("0.002673"), Decimal("28.4"), Decimal("149.4207")):
        assert not SCI_NOTATION_RE.search(format_usd_value(val))

    # Spec example: 0.3145 BNB @ $90.30 -> ~0.3145 BNB ≈ $28.40 (cap 0.1 BNB ≈ $9.03)
    ts = datetime(2026, 12, 13, 0, 59, tzinfo=timezone.utc)
    bnb_q = TokenPriceQuote("BNB", "BNBUSDT", Decimal("90.30"), ts)
    full_txt = format_per_1000_reward_text(
        Decimal("0.3145"), "BNB", cap_per_user=Decimal("0.1"), price_quote=bnb_q, include_cap_usd=True
    )
    assert full_txt == "~0.3145 BNB ≈ $28.40 (cap 0.1 BNB ≈ $9.03)"

    notif_txt = format_per_1000_reward_text(
        Decimal("0.3145"), "BNB", cap_per_user=Decimal("0.1"), price_quote=bnb_q, include_cap_usd=False
    )
    assert notif_txt == "~0.3145 BNB ≈ $28.40 (cap 0.1)"

    # Stablecoin reward: $ only, no duplicate token
    stable_txt = format_per_1000_reward_text(Decimal("5.20"), "USDT")
    assert stable_txt == "~$5.20"
    stable_cap = format_per_1000_reward_text(Decimal("5.20"), "USDC", cap_per_user=Decimal("500"))
    assert stable_cap == "~$5.20 (cap $500)"

    # Missing / unknown price: token amount ONLY, zero fake $
    no_price_txt = format_per_1000_reward_text(
        Decimal("0.3145"), "STRN", cap_per_user=Decimal("10"), price_quote=None
    )
    assert no_price_txt == "~0.3145 STRN (cap 10)"
    assert "$" not in no_price_txt


@pytest.mark.asyncio
async def test_price_cache_5min_shared_batch_unknown_and_stale_failure_behavior() -> None:
    """5-min shared cache, 1 batch HTTP call, HTTP 400 unlisted fallback, <1h stale retained, >=1h hidden, 1 error log/incident."""
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    cache = BotCache()
    calls: list[str] = []
    mode = {"fail": False}

    def _mock_binance(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if mode["fail"]:
            return httpx.Response(503, text="Service Unavailable")
        q_syms = request.url.params.get("symbols")
        q_sym = request.url.params.get("symbol")
        prices = {"BNBUSDT": "453.42000000", "SENTUSDT": "0.02673000"}
        if q_syms:
            arr = json.loads(q_syms)
            if any(s not in prices for s in arr):
                return httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})
            return httpx.Response(200, json=[{"symbol": s, "price": prices[s]} for s in arr])
        if q_sym in prices:
            return httpx.Response(200, json={"symbol": q_sym, "price": prices[q_sym]})
        return httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})

    http = OfficialBinanceClient(max_retries=0)
    http._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_mock_binance), follow_redirects=False
    )
    try:
        svc = TokenPriceService(
            http,
            okx_url=None,
            bybit_url=None,
            kraken_url=None,
            coinbase_base_url=None,
            futures_url=None,
            coingecko_url=None,
            ttl_seconds=300,
            max_stale_seconds=3600,
            error_log=err_log,
            cache=cache,
        )
        t0 = datetime(2026, 12, 13, 1, 0, tzinfo=timezone.utc)

        # 1. Stablecoin needs ZERO HTTP calls
        usdt_q = svc.get_cached_quote("USDT", now_utc=t0)
        assert usdt_q is not None and usdt_q.is_stable is True and usdt_q.price_usdt == Decimal("1")
        assert len(calls) == 0

        # 2. Batch fetch BNB + SENT -> exactly 1 HTTP call
        res = await svc.refresh_tokens(["BNB", "SENT", "USDT"], now_utc=t0)
        assert len(calls) == 1
        assert res["BNB"].price_usdt == Decimal("453.42000000")
        assert res["SENT"].price_usdt == Decimal("0.02673000")

        # 3. Within 5 minutes (t0 + 2m) -> 0 HTTP calls (shared cache hit)
        await svc.refresh_tokens(["BNB", "SENT"], now_utc=t0 + timedelta(minutes=2))
        assert len(calls) == 1

        # 4. Mixed unlisted symbol STRN -> HTTP 400 fallback, STRN negative-cached 1h
        await svc.refresh_tokens(["BNB", "STRN"], force=True, now_utc=t0 + timedelta(minutes=3))
        assert svc.get_cached_quote("STRN", now_utc=t0 + timedelta(minutes=4)) is None
        calls_before_repeat = len(calls)
        # Subsequent refresh skips known-unlisted STRN -> 0 extra HTTP calls!
        await svc.refresh_tokens(["STRN"], now_utc=t0 + timedelta(minutes=4))
        assert len(calls) == calls_before_repeat

        # 5. Failure after 5m TTL (at t0 + 20m): keeps last good price (<1h) marked stale + logs ONCE per incident
        mode["fail"] = True
        calls_before_fail = len(calls)
        await svc.refresh_tokens(["BNB", "SENT"], now_utc=t0 + timedelta(minutes=20))
        assert len(calls) == calls_before_fail + 1
        stale_bnb = svc.get_cached_quote("BNB", now_utc=t0 + timedelta(minutes=20))
        assert stale_bnb is not None
        assert stale_bnb.is_stale is True
        assert stale_bnb.price_usdt == Decimal("453.42000000")
        assert stale_bnb.fetched_at == t0 + timedelta(minutes=3)
        price_errs = [e for e in db.store.error_logs if e["error_type"] == "TokenPriceFetchError"]
        assert len(price_errs) == 1

        # Second failure in same incident -> still ONLY 1 error log row (deduped!)
        await svc.refresh_tokens(["BNB", "SENT"], now_utc=t0 + timedelta(minutes=26))
        price_errs_2 = [e for e in db.store.error_logs if e["error_type"] == "TokenPriceFetchError"]
        assert len(price_errs_2) == 1

        # 6. After >=1h (t0 + 65m): stale quote expires -> returns None so $ value is hidden!
        assert svc.get_cached_quote("BNB", now_utc=t0 + timedelta(minutes=65)) is None
    finally:
        await http.close()


@pytest.mark.asyncio
async def test_bn_en_detail_card_notification_explanation_admin_and_zero_http_on_user_tap() -> None:
    """Verify exact BN/EN card, notification, explanation view, admin summary, and zero HTTP on user taps."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(9501, "en_user")
    await db.set_user_language(9501, "en")
    await db.upsert_user(9502, "bn_user")
    await db.set_user_language(9502, "bn")

    http_calls: list[str] = []

    def _forbidden_tap_http(request: httpx.Request) -> httpx.Response:
        http_calls.append(str(request.url))
        return httpx.Response(200, json={"symbol": "BNBUSDT", "price": "90.30"})

    http = OfficialBinanceClient(max_retries=0)
    http._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_forbidden_tap_http), follow_redirects=False
    )
    try:
        # Allow deterministic historical ts (00:59 UTC == 06:59 Dhaka) to stay fresh in this display-format test
        price_svc = TokenPriceService(http, ttl_seconds=7 * 86400, max_stale_seconds=7 * 86400)
        # 2026-12-13 00:59 UTC == 06:59 Dhaka / সকাল ৬:৫৯ Dhaka
        ts = datetime(2026, 12, 13, 0, 59, tzinfo=timezone.utc)
        price_svc.set_quote("BNB", Decimal("90.30"), fetched_at=ts)

        bot = FakeBot()
        notifier = NotificationService(db=db, bot=bot, price_service=price_svc)
        svc = EventService(db=db, notifier=notifier)
        cand = parse_announcement_to_candidate(
            "spot-s16-price",
            "Binance Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
            SEASON_16_ANNOUNCEMENT,
        )
        assert cand is not None
        ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
        assert ev is not None

        # Add join guide mentioning per 1,000
        for lc, gtxt in (
            ("en", "1. Click Join Now.\n2. Eligible traders after Top 1,000 share proportional per 1,000 volume."),
            ("bn", "১. Join Now ক্লিক করুন।\n২. Top 1,000-এর পরের ট্রেডাররা প্রতি 1,000 ভলিউম অনুযায়ী ভাগ পাবেন।"),
        ):
            det = await db.get_event_detail(ev["id"], lc)
            extra = dict(det.get("extra_json") or {})
            extra["join_guide_text"] = gtxt
            await db.upsert_event_detail(ev["id"], lc, {**det, "extra_json": extra})

        lb = LeaderboardChecker(http_client=None, db=db, notifier=notifier, price_service=price_svc)
        await lb.process_snapshot(
            ev,
            top_10=[{"rank": 1, "user_masked": "wh***1", "volume": "$5,000,000", "reward": "4 BNB"}],
            total_participants=1474,
            after_1000_count=474,
            after_1000_total_volume=Decimal("254394.72"),
            binance_updated_at=ts,
            received_at=ts,
        )
        snap = await db.get_latest_leaderboard(ev["id"])

        ctx = FakeContext(
            bot,
            {"db": db, "event_service": svc, "notifier": notifier, "price_service": price_svc},
        )

        # 1. User taps detail card (EN & BN) -> ZERO HTTP price calls!
        u_en = FakeUpdate(9501, text="open")
        await browse_handlers.show_event_detail(u_en, ctx, str(ev["id"]), now_utc=ts)
        u_bn = FakeUpdate(9502, text="open")
        await browse_handlers.show_event_detail(u_bn, ctx, str(ev["id"]), now_utc=ts)
        assert len(http_calls) == 0

        en_lines = [strip_html_to_plain_text(x) for x in u_en.effective_message.replies[0]["text"].split("\n")]
        bn_lines = [strip_html_to_plain_text(x) for x in u_bn.effective_message.replies[0]["text"].split("\n")]
        assert en_lines == [
            "🏆 Spot Season 16",
            "💰 Prize: 400 BNB ≈ $36,120.00",
            "🟢 Running · Ends in 4d 9h 1m",
            "Ends: 17 Dec 16:00 Dhaka",
            "",
            "📊 Pairs: ETH/USDC · SIGN/USDT",
            "🎯 Minimum volume: 500 USD",
            "",
            "👥 After Top 1,000: 474 users",
            "📈 Total volume: $254,395",
            "🎁 Per 1,000 volume: ~0.3145 BNB ≈ $28.40",
            "🔒 Cap: 0.1 BNB ≈ $9.03",
            "",
            "🕐 Data as of 06:59",
            "📢 Official Binance Link",
        ]
        assert bn_lines == [
            "🏆 Spot Season 16",
            "💰 Prize: 400 BNB ≈ $36,120.00",
            "🟢 চলছে · শেষ হতে বাকি ৪ দিন ৯ ঘণ্টা ১ মিনিট",
            "শেষ: ১৭ ডিসেম্বর বিকাল ৪:০০ Dhaka",
            "",
            "📊 Pair: ETH/USDC · SIGN/USDT",
            "🎯 সর্বনিম্ন volume: 500 USD",
            "",
            "👥 Top 1,000-এর পরে: ৪৭৪ জন",
            "📈 মোট volume: $254,395",
            "🎁 প্রতি 1,000 volume-এ: ~0.3145 BNB ≈ $28.40",
            "🔒 Cap: 0.1 BNB ≈ $9.03",
            "",
            "🕐 সকাল ৬:৫৯-এর হিসাব",
            "📢 অফিসিয়াল Binance লিংক",
        ]
        # Accuracy disclaimer MUST NOT be repeated on the Spot detail card
        assert "actual reward value at distribution" not in u_en.effective_message.replies[0]["text"]

        # 2. Leaderboard Style A notification (EN & BN): cap on own line with ≈ $, NO price-time note!
        en_notif = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 9501)
        bn_notif = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 9502)
        en_n_lines = [strip_html_to_plain_text(x) for x in en_notif.split("\n")]
        bn_n_lines = [strip_html_to_plain_text(x) for x in bn_notif.split("\n")]
        assert en_n_lines[0] == "🏆 Season 16 Leaderboard Updated"
        assert en_n_lines[1].startswith("🟢 Ends in ") and " · Ends 17 Dec 16:00" in en_n_lines[1]
        assert en_n_lines[2:8] == [
            "",
            "👥 After Top 1,000: 474 users",
            "📈 Total volume: $254,395",
            "🎁 Per 1,000 volume: ~0.3145 BNB ≈ $28.40",
            "🔒 Cap: 0.1 BNB ≈ $9.03",
            "",
        ]
        assert en_n_lines[8].startswith("🕐 Data as of ") and "06:59" in en_n_lines[8]
        assert en_n_lines[-1] == "📢 Official Link"
        assert bn_n_lines[0] == "🏆 Season 16 লিডারবোর্ড আপডেট"
        assert bn_n_lines[1].startswith("🟢 শেষ হতে বাকি ") and " · শেষ ১৭ ডিসেম্বর বিকাল ৪:০০" in bn_n_lines[1]
        assert bn_n_lines[2:8] == [
            "",
            "👥 Top 1,000-এর পরে: ৪৭৪ জন",
            "📈 মোট volume: $254,395",
            "🎁 প্রতি 1,000 volume-এ: ~0.3145 BNB ≈ $28.40",
            "🔒 Cap: 0.1 BNB ≈ $9.03",
            "",
        ]
        assert bn_n_lines[8].startswith("🕐 ") and "সকাল ৬:৫৯-এর হিসাব" in bn_n_lines[8]
        assert bn_n_lines[-1] == "📢 অফিসিয়াল লিংক"
        assert "Price:" not in en_notif
        assert "দাম:" not in bn_notif

        # 3. Explanation view (EN & BN): shows live per-1,000 value + single market-price accuracy note!
        u_g_en = FakeUpdate(9501, text="guide")
        await browse_handlers.show_event_join_guide(u_g_en, ctx, str(ev["id"]))
        g_en_txt = u_g_en.effective_message.replies[0]["text"]
        assert "~0.3145 BNB ≈ $28.40 (cap 0.1 BNB ≈ $9.03)" in g_en_txt
        assert "current Binance Spot market price" in g_en_txt
        assert "distribution may differ" in g_en_txt

        u_g_bn = FakeUpdate(9502, text="guide")
        await browse_handlers.show_event_join_guide(u_g_bn, ctx, str(ev["id"]))
        g_bn_txt = u_g_bn.effective_message.replies[0]["text"]
        assert "~0.3145 BNB ≈ $28.40 (cap 0.1 BNB ≈ $9.03)" in g_bn_txt
        assert "বর্তমান Binance Spot মার্কেট প্রাইস অনুযায়ী" in g_bn_txt

        # 4. Admin manual After-Top-1,000 summary shows live USDT value + cap USD!
        u_adm = FakeUpdate(OWNER_ID, text="474 | $254,394.72 | 1474")
        await admin_handlers.handle_admin_text_input(
            u_adm,
            ctx,
            session={"screen": "adm_after1000_input", "state_json": {"event_id": str(ev["id"])}},
        )
        adm_reply = u_adm.effective_message.replies[0]["text"]
        assert "~0.3145 BNB ≈ $28.40 (cap 0.1 BNB ≈ $9.03)" in adm_reply
        assert len(http_calls) == 0
    finally:
        await http.close()


@pytest.mark.asyncio
async def test_price_only_movement_does_not_trigger_user_notifications() -> None:
    """Changing token price while leaderboard hash is unchanged MUST NOT send any user notification;
    when leaderboard hash later changes, notification uses the latest cached price.
    """
    db = InMemoryDatabase()
    await db.upsert_user(9601, "en_user")
    await db.set_user_language(9601, "en")

    state = {"price": "450.00", "after_vol": Decimal("520.00"), "upd_ms": 1797127199000}

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/api/v3/ticker/price" in url:
            return httpx.Response(200, json={"symbol": "BNBUSDT", "price": state["price"]})
        if "/growth-paas/resource/summary/list" in url:
            body = json.loads(request.content.decode("utf-8"))
            page_idx = int(body.get("pageIndex", 1))
            page_size = int(body.get("pageSize", 100))
            rows = []
            for r in range(1, 1021):
                vol = Decimal("10000") if r <= 1000 else state["after_vol"]
                rows.append(
                    {
                        "rank": r,
                        "resourceId": 100048970,
                        "nickName": f"u***{r}",
                        "volume": str(vol),
                    }
                )
            start = (page_idx - 1) * page_size
            return httpx.Response(
                200,
                json={
                    "code": "000000",
                    "success": True,
                    "data": {
                        "eligibleUserCount": 1020,
                        "updatedTime": state["upd_ms"],
                        "resourceSummaryList": {
                            "total": 1020,
                            "data": rows[start : start + page_size],
                        },
                    },
                },
            )
        return httpx.Response(404)

    http = OfficialBinanceClient(max_retries=0)
    http._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_mock_transport), follow_redirects=False
    )
    try:
        price_svc = TokenPriceService(http, ttl_seconds=300, max_stale_seconds=86400)
        bot = FakeBot()
        notifier = NotificationService(db=db, bot=bot, price_service=price_svc)
        svc = EventService(db=db, notifier=notifier)
        cand = parse_announcement_to_candidate(
            "spot-s16-pchange",
            "Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
            SEASON_16_ANNOUNCEMENT,
        )
        assert cand is not None
        ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
        await db.update_event_fields(ev["id"], {"status": "running"})
        await svc.admin_save_event_id(OWNER_ID, ev["id"], 100048970, verified=True)

        lb = LeaderboardChecker(
            http,
            db,
            notifier,
            price_service=price_svc,
            page_delay_range=(0.0, 0.0),
            stagger_max_seconds=0,
        )

        # Cycle 1 at t0: initial leaderboard fetch + BNB @ $450 -> 1 notification
        t0 = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=12)
        await lb.run_probe_cycle(stagger=False, now_utc=t0)
        assert len(bot.sent_messages) == 1
        assert price_svc.get_cached_quote("BNB", now_utc=t0).price_usdt == Decimal("450.00")

        # Cycle 2 at t0 + 6m: BNB jumps to $520, leaderboard UNCHANGED -> ZERO new notifications!
        state["price"] = "520.00"
        t1 = t0 + timedelta(minutes=6)
        await lb.run_probe_cycle(stagger=False, now_utc=t1)
        assert price_svc.get_cached_quote("BNB", now_utc=t1).price_usdt == Decimal("520.00")
        assert len(bot.sent_messages) == 1  # NO notification on price-only change!

        # Cycle 3 at t0 + 12m: leaderboard changes -> 1 new notification using latest $520 price!
        state["after_vol"] = Decimal("1000.00")
        state["upd_ms"] = 1797127799000
        t2 = t0 + timedelta(minutes=12)
        await lb.run_probe_cycle(stagger=False, now_utc=t2)
        assert len(bot.sent_messages) == 2
        # 20 users * $1,000 = $20,000 vol -> 80 / 20000 * 1000 = 4 BNB -> 4 * $520 = $2,080.00
        assert "≈ $2,080.00" in bot.sent_messages[-1]["text"]
    finally:
        await http.close()


@pytest.mark.asyncio
async def test_stablecoin_spot_event_renders_usd_only_without_price_call() -> None:
    """Stablecoin Spot reward (USDC) renders 'Per 1,000 volume: ~$5.20' only, no price-time note."""
    db = InMemoryDatabase()
    svc = EventService(db=db, notifier=None)
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-stable-usdc",
        event_type="spot_tournament",
        start_at=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc),
        end_at=datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc),
        prize_pool_text="100,000 USDC",
        prize_pool_amount=Decimal("100000"),
        prize_token="USDC",
        official_url="https://www.binance.com/en/support/announcement/detail/spot-stable-usdc",
        detail_en={
            "title": "Spot Trading Tournament Season 20",
            "short_title": "Spot Season 20",
            "how_to_join": "Click Join Now",
            "rank_table_json": [
                {"rank_range": "1st", "reward": "48,000 USDC"},
                {
                    "rank_range": "All Remaining Eligible Participants",
                    "reward": "Proportional share of 52,000 USDC, capped at 500 USDC per user",
                },
            ],
            "extra_json": {"pairs": ["ETH/USDC"], "min_volume": "500 USD"},
        },
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    lb = LeaderboardChecker(http_client=None, db=db, notifier=None)
    ts = datetime(2026, 12, 13, 0, 59, tzinfo=timezone.utc)
    # 52,000 USDC / 10,000,000 vol * 1,000 = $5.20
    await lb.process_snapshot(
        ev,
        top_10=[{"rank": 1, "user_masked": "a***1", "volume": "$1,000,000", "reward": "48,000 USDC"}],
        total_participants=2000,
        after_1000_count=1000,
        after_1000_total_volume=Decimal("10000000"),
        binance_updated_at=ts,
    )
    snap = await db.get_latest_leaderboard(ev["id"])
    det_en = await db.get_event_detail(ev["id"], "en")
    price_svc = TokenPriceService(http_client=None)
    q = price_svc.get_cached_quote("USDC", now_utc=ts)

    en_card = render_event_detail(ev, det_en, "en", snapshot=snap, price_quote=q)
    assert "🎁 Per 1,000 volume: <b>~$5.20</b>" in en_card
    assert "🔒 Cap: $500" in en_card
    assert "USDC ≈" not in en_card
    assert "Price:" not in en_card

    notif = render_leaderboard_notification_short(ev, det_en, "en", snapshot=snap, price_quote=q)
    assert "🎁 Per 1,000 volume: <b>~$5.20</b>" in notif
    assert "🔒 Cap: $500" in notif
    assert "USDC ≈" not in notif


# ===========================================================================
# Section 2: test_v141_deploy_fixes.py
# ===========================================================================

import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from bot.checkers.announcements import parse_announcement_to_candidate
from bot.checkers.http_client import OfficialBinanceClient
from bot.config import BOT_VERSION, DEFAULT_GEMINI_MODEL, Settings
from bot.db import check_error_log_constraint_components
from bot.health import HealthState
from bot.security import (
    is_official_binance_fetch_host,
    is_official_binance_host,
    is_safe_official_binance_url,
)
from bot.services.error_log import (
    VALID_COMPONENTS,
    ErrorLogService,
    format_error_logs_txt_report,
)
from bot.services.events import EventService
from bot.services.explanation import EventExplanationService
from bot.services.gemini import GeminiAdvisor
from bot.services.prices import (
    SOURCE_BINANCE_FUTURES,
    SOURCE_BINANCE_GCP,
    SPOT_TICKER_FALLBACK_URL,
    SPOT_TICKER_PRIMARY_URL,
    TokenPriceService,
)
from tests.conftest import InMemoryDatabase
from tests.test_acceptance import NOW_REF, SEASON_16_ANNOUNCEMENT

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.asyncio
async def test_gemini_default_model_35_flash_lite_request_shape_and_model_not_found_cooldown() -> None:
    """Default model is gemini-3.5-flash-lite; model_not_found triggers 1h cooldown and stops backfill loops."""
    assert BOT_VERSION == "2.2.0"
    assert DEFAULT_GEMINI_MODEL == "gemini-3.5-flash-lite"
    assert HealthState().build_payload()["version"] == "2.2.0"

    cfg = Settings(
        bot_token="123456789:ABCDEF1234567890ABCDEF1234567890",
        owner_telegram_id=123456,
        database_url="postgresql://postgres.projref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
    )
    assert cfg.gemini_model == "gemini-3.5-flash-lite"

    # 1. Verify exact v1beta request shape with gemini-3.5-flash-lite
    captured_req: dict[str, Any] = {}

    def _ok_35_handler(request: httpx.Request) -> httpx.Response:
        captured_req["url"] = str(request.url)
        captured_req["headers"] = dict(request.headers)
        captured_req["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "en": {
                                                "what_is_it": "Binance Spot Trading Tournament Season 16.",
                                                "steps": [
                                                    "Click Join Now on the Binance event page.",
                                                    "Trade at least 500 USD on ETH/USDC or SIGN/USDT.",
                                                ],
                                                "how_reward_works": "Share 400 BNB prize pool.",
                                                "watch_out": "Volume before registration does not count.",
                                            },
                                            "bn": {
                                                "what_is_it": "বাইন্যান্স স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬।",
                                                "steps": [
                                                    "Binance ইভেন্ট পেজে গিয়ে Join Now ক্লিক করুন।",
                                                    "ETH/USDC বা SIGN/USDT-এ কমপক্ষে 500 USD ট্রেড করুন।",
                                                ],
                                                "how_reward_works": "400 BNB প্রাইজ পুল ভাগ করে দেওয়া হবে।",
                                                "watch_out": "রেজিস্ট্রেশনের আগের ট্রেড ভলিউম গণনা হবে না।",
                                            },
                                            "title_bn": "স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬",
                                            "short_title_bn": "Spot Season 16",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    svc = EventService(db=db)
    cand = parse_announcement_to_candidate(
        "s16-35lite",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    det_en = await db.get_event_detail(ev["id"], "en")

    client_ok = httpx.AsyncClient(transport=httpx.MockTransport(_ok_35_handler))
    try:
        gemini_ok = GeminiAdvisor(api_key="test-key-secret-1234", error_log=err_log, http_client=client_ok)
        assert gemini_ok.model == "gemini-3.5-flash-lite"
        bundle = await gemini_ok.generate_join_guide_bundle(ev, det_en, source_hash="h1")
        assert bundle is not None
        assert captured_req["url"] == (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            "gemini-3.5-flash-lite:generateContent"
        )
        assert captured_req["headers"].get("x-goog-api-key") == "test-key-secret-1234"
        assert "thinkingConfig" not in captured_req["body"]["generationConfig"]
        assert captured_req["body"]["generationConfig"]["responseMimeType"] == "application/json"
    finally:
        await client_ok.aclose()

    # 2. Live Google model_not_found -> 1h cooldown stops backfill loop across multiple events + 1 error log
    calls_404 = 0

    def _404_model_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls_404
        calls_404 += 1
        return httpx.Response(
            404,
            json={
                "error": {
                    "code": 404,
                    "status": "NOT_FOUND",
                    "message": (
                        "models/gemini-2.5-flash is no longer available to new users. "
                        "Please update your code to use models/gemini-3.5-flash-lite"
                    ),
                }
            },
        )

    db2 = InMemoryDatabase()
    err_log2 = ErrorLogService(db=db2)
    svc2 = EventService(db=db2)
    for idx in (1, 2, 3):
        c = parse_announcement_to_candidate(
            f"s16-loop-{idx}",
            f"Binance Spot Trading Tournament Season {16 + idx}",
            SEASON_16_ANNOUNCEMENT,
        )
        await svc2.ingest_candidate(c, now_utc=NOW_REF, notify=False)

    client_404 = httpx.AsyncClient(transport=httpx.MockTransport(_404_model_handler))
    try:
        gemini_404 = GeminiAdvisor(
            api_key="test-key-secret-9999",
            model="gemini-2.5-flash",
            error_log=err_log2,
            model_unavailable_cooldown_seconds=3600.0,
            http_client=client_404,
        )
        expl = EventExplanationService(db=db2, gemini=gemini_404, error_log=err_log2)

        # Backfill across 3 events -> MUST stop after 1st 404 (1 HTTP call, NOT 3!)
        st1 = await expl.process_pending_and_backfill(limit=5, now_utc=NOW_REF)
        assert calls_404 == 1
        assert st1["checked"] == 1
        assert st1["pending"] == 1
        assert gemini_404.model_unavailable_remaining() > 3500.0
        assert gemini_404.status_summary()["model_unavailable"] is True

        # Second backfill cycle during 1h cooldown -> 0 HTTP calls!
        st2 = await expl.process_pending_and_backfill(
            limit=5, now_utc=NOW_REF + timedelta(minutes=10)
        )
        assert calls_404 == 1
        assert st2["skipped_backoff"] == 1

        # Only ONE ErrorLog incident written (not flooded!)
        g_errs = [e for e in db2.store.error_logs if e["error_type"] == "GeminiModelNotFound"]
        assert len(g_errs) == 1
    finally:
        await client_404.aclose()


@pytest.mark.asyncio
async def test_error_logs_component_constraint_audit_migration_and_fallback_mapping() -> None:
    """Verify migration SQL + schema.sql include all code components, startup check detects missing ones,
    and ErrorLogService maps unknown/DB-rejected components to 'main' preserving [component=...] in message.
    """
    schema_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    mig_path = REPO_ROOT / "db" / "migrations" / "20261213_add_gemini_error_log_component.sql"
    assert mig_path.exists()
    mig_sql = mig_path.read_text(encoding="utf-8")
    assert "DROP CONSTRAINT IF EXISTS error_logs_component_check" in mig_sql
    assert "'gemini'" in mig_sql
    assert "'gemini'" in schema_sql

    # Audit EVERY literal component="..." in bot/ against VALID_COMPONENTS, schema.sql, and migration SQL
    used_components: set[str] = set()
    for py_file in (REPO_ROOT / "bot").rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        for m in re.finditer(r'component\s*=\s*"([a-z0-9_]+)"', src):
            used_components.add(m.group(1))
    assert "gemini" in used_components
    for comp in used_components:
        assert comp in VALID_COMPONENTS, f"Component {comp!r} missing from VALID_COMPONENTS"
        assert f"'{comp}'" in schema_sql, f"Component {comp!r} missing from db/schema.sql"
        assert f"'{comp}'" in mig_sql, f"Component {comp!r} missing from migration SQL"

    # Startup constraint parser catches missing 'gemini' on old DB and passes on migrated DB
    old_def = (
        "CHECK ((component = ANY (ARRAY['announcements'::text, 'alpha'::text, 'web3'::text, "
        "'leaderboard'::text, 'onchain'::text, 'notify'::text, 'telegram'::text, 'db'::text, "
        "'admin'::text, 'wizard'::text, 'cache'::text, 'health'::text, 'main'::text])))"
    )
    assert check_error_log_constraint_components(old_def, VALID_COMPONENTS) == ["booster", "gemini", "advisor"]
    new_def = old_def.replace("'main'::text", "'booster'::text, 'gemini'::text, 'advisor'::text, 'main'::text")
    assert check_error_log_constraint_components(new_def, VALID_COMPONENTS) == []

    # Fallback path 1: unknown component maps to 'main' with [component=...] preserved
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    row = await err_log.log(
        severity="ERROR",
        component="future_module",
        error_type="TestErr",
        message="Something failed",
    )
    assert row is not None
    assert row["component"] == "main"
    assert "[component=future_module] Something failed" in row["error_message"]

    # Fallback path 2: simulate older Supabase rejecting component='gemini' with CheckViolation
    class _OldConstraintDb(InMemoryDatabase):
        def __init__(self) -> None:
            super().__init__()
            self.rejected_calls = 0

        async def upsert_error_log(self, **kwargs: Any) -> tuple[dict[str, Any], bool]:
            if kwargs.get("component") == "gemini":
                self.rejected_calls += 1
                raise RuntimeError(
                    'new row for relation "error_logs" violates check constraint "error_logs_component_check"'
                )
            return await super().upsert_error_log(**kwargs)

    old_db = _OldConstraintDb()
    err_old = ErrorLogService(db=old_db)
    r1 = await err_old.log(
        severity="ERROR",
        component="gemini",
        error_type="GeminiModelNotFound",
        message="model=gemini-2.5-flash not found",
    )
    assert r1 is not None
    assert old_db.rejected_calls == 1
    assert len(old_db.store.error_logs) == 1
    assert old_db.store.error_logs[0]["component"] == "main"
    assert "[component=gemini] model=gemini-2.5-flash not found" in old_db.store.error_logs[0]["error_message"]

    # 2nd Gemini error remembers 'gemini' is unsupported -> skips failing DB call, writes directly to 'main'
    await err_old.log(
        severity="WARNING",
        component="gemini",
        error_type="GeminiQuotaRateLimit",
        message="HTTP 429 quota",
    )
    assert old_db.rejected_calls == 1  # No extra failed DB write!
    assert len(old_db.store.error_logs) == 2

    # Verify those fallback entries appear in the Admin downloadable .txt report!
    _, content_bytes, _, _ = format_error_logs_txt_report(old_db.store.error_logs, summary={})
    txt = content_bytes.decode("utf-8")
    assert "[component=gemini] model=gemini-2.5-flash not found" in txt
    assert "[component=gemini] HTTP 429 quota" in txt


@pytest.mark.asyncio
async def test_price_ticker_mirror_primary_fallback_and_418_403_long_backoff() -> None:
    """Primary uses data-api.binance.vision, falls back to api.binance.com on 418/403,
    and backs off 30-60 min when blocked (0 probes every 5 min, <1h stale kept, >=1h hidden).
    """
    # Host allowlist separation: mirror allowed for read-only fetches, NOT for user event links
    assert is_official_binance_fetch_host("data-api.binance.vision") is True
    assert is_official_binance_fetch_host("api.binance.com") is True
    assert is_official_binance_fetch_host("evil.binance.vision") is False
    assert is_official_binance_host("data-api.binance.vision") is False
    assert is_safe_official_binance_url("https://data-api.binance.vision/api/v3/ticker/price") is False

    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    calls: list[str] = []
    modes = {"primary": 200, "fallback": 200}

    def _mock_mirrors(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        host = request.url.host
        code = modes["primary"] if host == "api-gcp.binance.com" else modes["fallback"]
        if code != 200:
            return httpx.Response(code, text=f"Blocked {code}")
        q_syms = request.url.params.get("symbols")
        prices = {"BNBUSDT": "453.86000000", "SENTUSDT": "0.02664000"}
        if q_syms:
            arr = json.loads(q_syms)
            return httpx.Response(200, json=[{"symbol": s, "price": prices[s]} for s in arr])
        sym = request.url.params.get("symbol", "")
        return httpx.Response(200, json={"symbol": sym, "price": prices[sym]})

    http = OfficialBinanceClient(max_retries=0)
    http._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_mock_mirrors), follow_redirects=False
    )
    try:
        svc = TokenPriceService(
            http,
            okx_url=None,
            bybit_url=None,
            kraken_url=None,
            coinbase_base_url=None,
            coingecko_url=None,
            ttl_seconds=300,
            max_stale_seconds=3600,
            block_backoff_seconds=3600.0,
            error_log=err_log,
        )
        t0 = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)

        # 1. Primary (api-gcp.binance.com) succeeds in 1 call (never touches fapi)
        res = await svc.refresh_tokens(["BNB", "SENT"], now_utc=t0)
        assert len(calls) == 1
        assert calls[0].startswith(SPOT_TICKER_PRIMARY_URL)
        assert res["BNB"].price_usdt == Decimal("453.86000000")

        # 2. Primary returns HTTP 418 at t0 + 6m -> rests primary 60m and falls back to fapi.binance.com
        modes["primary"] = 418
        modes["fallback"] = 200
        t1 = t0 + timedelta(minutes=6)
        res2 = await svc.refresh_tokens(["BNB", "SENT"], now_utc=t1)
        assert calls[1].startswith(SPOT_TICKER_PRIMARY_URL)
        assert calls[2].startswith(SPOT_TICKER_FALLBACK_URL)
        assert svc.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=t1) == pytest.approx(3600.0)
        assert res2["BNB"].price_usdt == Decimal("453.86000000")

        # 3. At t0 + 12m: primary still resting -> goes straight to fallback; fallback returns 418!
        modes["fallback"] = 418
        t2 = t0 + timedelta(minutes=12)
        calls_before_t2 = len(calls)
        await svc.refresh_tokens(["BNB", "SENT"], now_utc=t2)
        assert len(calls) == calls_before_t2 + 1
        assert calls[-1].startswith(SPOT_TICKER_FALLBACK_URL)
        assert svc.source_block_remaining(SOURCE_BINANCE_FUTURES, now_utc=t2) == pytest.approx(3600.0)

        # 4. Repeated 5-min cycles while BOTH resting (+17m, +22m, +27m) -> ZERO HTTP calls!
        calls_after_block = len(calls)
        for mins in (17, 22, 27):
            t_mid = t0 + timedelta(minutes=mins)
            r_mid = await svc.refresh_tokens(["BNB", "SENT"], now_utc=t_mid)
            assert len(calls) == calls_after_block  # Never probes into block every 5 min!
            # Last good price (<1h from t1) still served as stale with its original timestamp
            assert r_mid["BNB"].is_stale is True
            assert r_mid["BNB"].fetched_at == t1

        # Only 1 incident logged
        p_errs = [e for e in db.store.error_logs if e["error_type"] == "TokenPriceFetchError"]
        assert len(p_errs) == 1

        # 5. Once >=1h past t1 (t0 + 67m) while blocked -> stale quote expires, $ value hidden (None)
        modes["primary"] = 403
        modes["fallback"] = 403
        http._backoff_until.clear()
        t_expired = t0 + timedelta(minutes=67)
        await svc.refresh_tokens(["BNB", "SENT"], now_utc=t_expired)
        assert svc.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=t_expired) == pytest.approx(3600.0)
        assert svc.get_cached_quote("BNB", now_utc=t_expired) is None
    finally:
        await http.close()


# ===========================================================================
# Section 3: test_v142_price_and_log_id.py
# ===========================================================================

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
    assert BOT_VERSION == "2.2.0"
    assert HealthState().build_payload()["version"] == "2.2.0"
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


# ===========================================================================
# Section 4: test_v144_exchange_price_fallbacks.py
# ===========================================================================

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
    assert BOT_VERSION == "2.2.0"
    assert HealthState().build_payload()["version"] == "2.2.0"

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


# ===========================================================================
# Section 5: test_gemini_diagnostics.py
# ===========================================================================

import json
from typing import Any

import httpx
import pytest

from bot.checkers.announcements import parse_announcement_to_candidate
from bot.config import BOT_VERSION
from bot.handlers import admin as admin_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService, format_error_logs_txt_report
from bot.services.events import EventService
from bot.services.gemini import AI_LABEL_BN, AI_LABEL_EN, GeminiAdvisor
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase
from tests.test_acceptance import NOW_REF, OWNER_ID, SEASON_16_ANNOUNCEMENT

FAKE_GEMINI_KEY = "AIzaSyLiveDiagSecretGeminiKey987654321"


async def _seed_spot_event(db: InMemoryDatabase) -> dict[str, Any]:
    svc = EventService(db=db)
    cand = parse_announcement_to_candidate(
        "s16-gemini-diag",
        "Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert ev is not None
    return ev


@pytest.mark.asyncio
async def test_gemini_missing_key_shows_not_configured_bn_en_and_logs_without_crash() -> None:
    """Missing GEMINI_API_KEY: distinct BN/EN 'not configured' message, Error Log entry, health configured=no."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    ev = await _seed_spot_event(db)

    bot = FakeBot()
    err_svc = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID)
    gemini = GeminiAdvisor(api_key="", model="gemini-2.5-flash", error_log=err_svc, db=db)
    assert gemini.enabled is False

    health = HealthState(db=db)
    health.set_bot_polling(True)
    health.set_gemini(gemini)
    payload = health.build_payload()
    assert payload["version"] == BOT_VERSION == "2.2.0"
    assert payload["gemini"]["configured"] is False
    assert payload["gemini"]["model"] == "gemini-2.5-flash"

    ctx = FakeContext(
        bot,
        {"db": db, "error_log": err_svc, "gemini": gemini, "owner_id": OWNER_ID},
    )

    # EN admin reply
    upd_en = FakeUpdate(OWNER_ID, text="🤖 AI Bengali Draft")
    await admin_handlers._admin_ai_bn_draft(upd_en, ctx, ev["id"])
    assert any("not configured" in r["text"].lower() for r in upd_en.effective_message.replies)

    # BN admin reply
    await db.set_user_language(OWNER_ID, "bn")
    upd_bn = FakeUpdate(OWNER_ID, text="🤖 AI বাংলা ড্রাফট")
    await admin_handlers._admin_ai_bn_draft(upd_bn, ctx, ev["id"])
    assert any("কনফিগার করা নেই" in r["text"] for r in upd_bn.effective_message.replies)

    # Logged in ErrorLogService under component="gemini" and deduplicated!
    gem_logs = [e for e in db.store.error_logs if e["component"] == "gemini"]
    assert len(gem_logs) == 1
    assert gem_logs[0]["error_type"] == "GeminiNotConfigured"
    assert gem_logs[0]["occurrence_count"] == 2
    await gemini.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,expected_category,expected_en_substr,expected_bn_substr,expected_err_type",
    [
        (
            "http_400_key",
            "auth_invalid",
            "API key invalid or permission denied (HTTP 400)",
            "API কী অবৈধ বা অনুমতি নেই (HTTP 400)",
            "GeminiAuthError",
        ),
        (
            "http_403",
            "auth_invalid",
            "API key invalid or permission denied (HTTP 403)",
            "API কী অবৈধ বা অনুমতি নেই (HTTP 403)",
            "GeminiAuthError",
        ),
        (
            "http_404_model",
            "model_not_found",
            "not found or not available for your API key/tier (HTTP 404)",
            "পাওয়া যায়নি বা আপনার API কী/টিয়ারে সমর্থিত নয় (HTTP 404)",
            "GeminiModelNotFound",
        ),
        (
            "http_429_quota",
            "quota_rate_limit",
            "quota exhausted or rate-limited (HTTP 429)",
            "কোটা শেষ বা রেট লিমিট হয়েছে (HTTP 429)",
            "GeminiQuotaRateLimit",
        ),
        (
            "timeout",
            "timeout_network",
            "timed out or network failed",
            "টাইমআউট বা নেটওয়ার্ক ত্রুটি",
            "ReadTimeout",
        ),
        (
            "schema_fail",
            "schema_validation",
            "failed JSON/schema validation",
            "JSON/স্কিমা যাচাইয়ে ব্যর্থ",
            "GeminiInvalidOutputJSON",
        ),
        (
            "numbers_unverified",
            "numbers_unverified",
            "numbers did not match",
            "সংখ্যার সাথে না মেলায়",
            "GeminiNumbersUnverified",
        ),
    ],
)
async def test_gemini_each_failure_mode_logs_redacted_error_and_shows_distinct_bn_en_reason(
    mode: str,
    expected_category: str,
    expected_en_substr: str,
    expected_bn_substr: str,
    expected_err_type: str,
) -> None:
    """Every Gemini failure mode (400/403/404/429/timeout/schema/unverified) logs component='gemini', redacts key, and informs admin."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    ev = await _seed_spot_event(db)

    bot = FakeBot()
    err_svc = ErrorLogService(
        db=db,
        bot=bot,
        owner_telegram_id=OWNER_ID,
        secrets=[FAKE_GEMINI_KEY],
    )

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        if mode == "http_400_key":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": 400,
                        "status": "INVALID_ARGUMENT",
                        "message": f"API key not valid for {FAKE_GEMINI_KEY}. Please pass a valid API key.",
                    }
                },
            )
        if mode == "http_403":
            return httpx.Response(
                403,
                json={
                    "error": {
                        "code": 403,
                        "status": "PERMISSION_DENIED",
                        "message": f"Permission denied for key {FAKE_GEMINI_KEY}",
                    }
                },
            )
        if mode == "http_404_model":
            return httpx.Response(
                404,
                json={
                    "error": {
                        "code": 404,
                        "status": "NOT_FOUND",
                        "message": "models/gemini-2.5-flash is not found for API version v1beta",
                    }
                },
            )
        if mode == "http_429_quota":
            return httpx.Response(
                429,
                json={
                    "error": {
                        "code": 429,
                        "status": "RESOURCE_EXHAUSTED",
                        "message": "You exceeded your current quota",
                    }
                },
            )
        if mode == "timeout":
            raise httpx.ReadTimeout(f"Timed out calling Gemini with {FAKE_GEMINI_KEY}")
        if mode == "schema_fail":
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "finishReason": "MAX_TOKENS",
                            "content": {"parts": [{"text": '{"title_bn": "truncated'}]},
                        }
                    ]
                },
            )
        # numbers_unverified: all returned fields alter numbers (400 -> 999, 16 -> 77)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "title_bn": "স্পট টুর্নামেন্ট সিজন 77: 999 BNB",
                                            "short_title_bn": "সিজন 77",
                                            "how_to_join_bn": "9999 USD ট্রেড করুন",
                                        }
                                    )
                                }
                            ]
                        },
                    }
                ]
            },
        )

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler))
    gemini = GeminiAdvisor(
        api_key=FAKE_GEMINI_KEY,
        model="gemini-2.5-flash",
        redactor=err_svc.redactor,
        db=db,
        error_log=err_svc,
        max_retries=0,
        http_client=mock_http,
    )
    ctx = FakeContext(
        bot,
        {"db": db, "error_log": err_svc, "gemini": gemini, "owner_id": OWNER_ID},
    )

    try:
        # 1. EN admin tap
        upd_en = FakeUpdate(OWNER_ID, text="🤖 AI Bengali Draft")
        await admin_handlers._admin_ai_bn_draft(upd_en, ctx, ev["id"])
        en_reply = upd_en.effective_message.replies[-1]["text"]
        assert expected_en_substr in en_reply
        assert FAKE_GEMINI_KEY not in en_reply

        # 2. BN admin tap (also verifies dedup of repeated identical failure!)
        await db.set_user_language(OWNER_ID, "bn")
        upd_bn = FakeUpdate(OWNER_ID, text="🤖 AI বাংলা ড্রাফট")
        await admin_handlers._admin_ai_bn_draft(upd_bn, ctx, ev["id"])
        bn_reply = upd_bn.effective_message.replies[-1]["text"]
        assert expected_bn_substr in bn_reply
        assert FAKE_GEMINI_KEY not in bn_reply

        # 3. Verify Error Log entry in DB: component='gemini', deduped, key redacted!
        # (model_not_found activates 1h cooldown after first 404 -> single incident row, count == 1)
        gem_logs = [e for e in db.store.error_logs if e["component"] == "gemini"]
        assert len(gem_logs) == 1
        entry = gem_logs[0]
        assert entry["error_type"] == expected_err_type
        expected_occ = 1 if mode == "http_404_model" else 2
        assert entry["occurrence_count"] == expected_occ
        assert f"category={expected_category}" in entry["error_message"]
        assert "feature=bn_draft" in entry["error_message"]
        assert "model=gemini-2.5-flash" in entry["error_message"]
        assert FAKE_GEMINI_KEY not in entry["error_message"]

        # 4. Verify downloadable .txt contains the Gemini header & redacted entry
        all_entries, total = await db.list_error_logs(filter_key="all", limit=50, offset=0)
        summary = await db.get_error_logs_summary()
        _, raw_bytes, _, _ = format_error_logs_txt_report(
            all_entries,
            summary=summary,
            total_in_db=total,
            redactor=err_svc.redactor,
            gemini_status=gemini.status_summary(),
        )
        txt = raw_bytes.decode("utf-8")
        assert f"Bot version: {BOT_VERSION}" in txt
        assert "Gemini: configured=yes (model=gemini-2.5-flash)" in txt
        assert "Component: gemini" in txt
        assert f"Error type: {expected_err_type}" in txt
        assert FAKE_GEMINI_KEY not in txt
    finally:
        await mock_http.aclose()


@pytest.mark.asyncio
async def test_gemini_success_request_shape_labelled_and_shown_in_error_logs_summary() -> None:
    """Mocked success verifies Gemini 2.5 request shape, AI label, and Error Logs header Gemini status."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    ev = await _seed_spot_event(db)

    captured: dict[str, Any] = {}

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "title_bn": "স্পট ট্রেডিং টুর্নামেন্ট সিজন 16: 400 BNB রিওয়ার্ড পুল",
                                            "short_title_bn": "স্পট টুর্নামেন্ট S16",
                                            "how_to_join_bn": "১. ল্যান্ডিং পেজে Join Now চাপুন।\n২. যোগ্য পেয়ারে ট্রেড করুন।",
                                        }
                                    )
                                }
                            ]
                        },
                    }
                ]
            },
        )

    bot = FakeBot()
    err_svc = ErrorLogService(
        db=db, bot=bot, owner_telegram_id=OWNER_ID, secrets=[FAKE_GEMINI_KEY]
    )
    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(_ok_handler))
    gemini = GeminiAdvisor(
        api_key=FAKE_GEMINI_KEY,
        model="gemini-2.5-flash",
        redactor=err_svc.redactor,
        db=db,
        error_log=err_svc,
        http_client=mock_http,
    )
    ctx = FakeContext(
        bot,
        {"db": db, "error_log": err_svc, "gemini": gemini, "owner_id": OWNER_ID},
    )

    try:
        upd = FakeUpdate(OWNER_ID, text="🤖 AI Bengali Draft")
        await admin_handlers._admin_ai_bn_draft(upd, ctx, ev["id"])
        reply = upd.effective_message.replies[-1]["text"]

        # Verify request shape against current Gemini 2.5 v1beta API docs
        assert (
            captured["url"]
            == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
        )
        assert captured["headers"].get("x-goog-api-key") == FAKE_GEMINI_KEY
        gen_cfg = captured["body"]["generationConfig"]
        assert gen_cfg["responseMimeType"] == "application/json"
        assert gen_cfg["thinkingConfig"] == {"thinkingBudget": 0}
        assert gen_cfg["maxOutputTokens"] == 1500

        # Verify labelled AI suggestion returned cleanly
        assert AI_LABEL_EN in reply
        assert AI_LABEL_BN in reply
        assert "400 BNB" in reply
        assert gemini.last_success_at is not None

        # Verify Error Logs summary screen displays Gemini configured=yes + ok timestamp (never the key!)
        upd_logs = FakeUpdate(OWNER_ID, text="🧾 Error Logs")
        await admin_handlers._show_error_logs_list(upd_logs, ctx)
        logs_txt = upd_logs.effective_message.replies[-1]["text"]
        assert "<b>Gemini:</b> configured=<code>yes</code> (<code>gemini-2.5-flash</code>)" in logs_txt
        assert FAKE_GEMINI_KEY not in logs_txt
    finally:
        await mock_http.aclose()


# ===========================================================================
# Section 6: test_gemini_full_bn_translation.py
# ===========================================================================

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest
from telegram import ReplyKeyboardMarkup

from bot.cache import BotCache
from bot.config import BOT_VERSION
from bot.formatting import render_event_detail
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.explanation import EventExplanationService
from bot.services.gemini import (
    GeminiAdvisor,
    validate_bn_translation_field,
)
from bot.services.notify import NotificationService
from bot.services.translation import EventTranslationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)

OWNER_ID = 947001
USER_EN = 947010
USER_BN = 947011
NOW = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)


def _gemini_ok_response(obj: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": json.dumps(obj, ensure_ascii=False)}]
                    }
                }
            ]
        },
    )


def _spot_candidate(slug: str = "spot-s16-bn-auto") -> EventCandidate:
    return EventCandidate(
        source="binance_announcement",
        source_event_id=slug,
        event_type="spot_tournament",
        start_at=NOW - timedelta(days=1),
        end_at=NOW + timedelta(days=5),
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url=f"https://www.binance.com/en/support/announcement/detail/{slug}",
        detail_en={
            "title": "Spot Trading Tournament Season 16: Share 400 BNB",
            "short_title": "Spot Season 16",
            "how_to_join": "1. Click Join Now on the landing page.\n2. Trade at least 500 USD on ETH/USDC or SIGN/USDT.",
            "reward_text": "400 BNB in token vouchers distributed by 2026-12-31.",
            "rank_table_json": [{"rank_range": "1st-1000th", "reward": "400 BNB"}],
            "extra_json": {
                "season": "Season 16",
                "pairs": ["ETH/USDC", "SIGN/USDT"],
                "min_volume": "500 USD",
            },
        },
    )


def _defi_candidate(slug: str = "defi-plume-bn-auto") -> EventCandidate:
    return EventCandidate(
        source="binance_announcement",
        source_event_id=slug,
        event_type="defi",
        start_at=NOW - timedelta(days=1),
        end_at=NOW + timedelta(days=30),
        prize_pool_text="$50,000 BNB",
        prize_pool_amount=Decimal("50000"),
        prize_token="BNB",
        official_url=f"https://www.binance.com/en/support/announcement/detail/{slug}",
        detail_en={
            "title": "Binance Wallet RWA Earn: Plume nFXCF Vault ($50,000 BNB)",
            "short_title": "Plume nFXCF Vault",
            "how_to_join": "1. Open Binance Wallet > Discover > DeFi.\n2. Subscribe at least 100 USDC to mint nFXCF.",
            "reward_text": "$50,000 BNB pool shared equally among 100+ USDC subscribers.",
            "rank_table_json": [],
            "extra_json": {
                "vault_name": "Plume FALX Structured Credit Facility",
                "protocol": "Plume",
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "apy": "~8.5% APY estimated",
                "lock_period": "Hold through 2027-01-29",
                "redemption_rules": "Regular monthly redemption takes 45-90 days; instant fee 0.15%.",
                "receipt_token_symbol": "nFXCF",
            },
        },
    )


def _booster_candidate(slug: str = "booster-project-bn-auto") -> EventCandidate:
    return EventCandidate(
        source="binance_announcement",
        source_event_id=slug,
        event_type="booster",
        start_at=NOW - timedelta(days=1),
        end_at=NOW + timedelta(days=14),
        prize_pool_text="1,000,000 BOOST",
        prize_pool_amount=Decimal("1000000"),
        prize_token="BOOST",
        official_url=f"https://www.binance.com/en/support/announcement/detail/{slug}",
        detail_en={
            "title": "BoostFi Pre-TGE Booster Campaign: 1,000,000 BOOST",
            "short_title": "BoostFi Booster",
            "how_to_join": "1. Open Wallet > Discover > Booster.\n2. Claim manually after lock-up ends.",
            "reward_text": "1,000,000 BOOST (2% of total supply).",
            "rank_table_json": [],
            "extra_json": {
                "project": "BoostFi",
                "token": "BOOST",
                "stages": "Week 1 of 4",
                "alpha_threshold": "61 Alpha Points (checked, not spent)",
                "quests": [
                    {"action": "Swap at least 10 USDC on BNB Chain", "verification": "on-chain"},
                    {"action": "Follow official BoostFi account", "verification": "social check"},
                ],
                "vesting": "Locked until TGE; weekly unlock schedule",
                "unlock_date": "Decided by BoostFi project team",
                "tge_date": "2027-01-15",
            },
        },
    )


def _fake_bn_translate_payload(fields: dict[str, str]) -> dict[str, str]:
    """Deterministic accurate mock Bengali translator that preserves all numbers/dates/pairs/tokens/URLs."""
    mapping = {
        "Spot Trading Tournament Season 16: Share 400 BNB": "স্পট ট্রেডিং টুর্নামেন্ট সিজন 16: 400 BNB ভাগ করুন",
        "Spot Season 16": "স্পট সিজন 16",
        "1. Click Join Now on the landing page.\n2. Trade at least 500 USD on ETH/USDC or SIGN/USDT.": "1. ল্যান্ডিং পেজে Join Now ক্লিক করুন।\n2. ETH/USDC বা SIGN/USDT-এ কমপক্ষে 500 USD ট্রেড করুন।",
        "400 BNB in token vouchers distributed by 2026-12-31.": "2026-12-31 তারিখের মধ্যে 400 BNB টোকেন ভাউচার বিতরণ করা হবে।",
        "500 USD": "500 USD (সর্বনিম্ন)",
        "Binance Wallet RWA Earn: Plume nFXCF Vault ($50,000 BNB)": "বাইন্যান্স ওয়ালেট RWA আর্ন: Plume nFXCF ভল্ট ($50,000 BNB)",
        "Plume nFXCF Vault": "Plume nFXCF ভল্ট",
        "1. Open Binance Wallet > Discover > DeFi.\n2. Subscribe at least 100 USDC to mint nFXCF.": "1. Binance Wallet > Discover > DeFi খুলুন।\n2. nFXCF মিন্ট করতে কমপক্ষে 100 USDC সাবস্ক্রাইব করুন।",
        "$50,000 BNB pool shared equally among 100+ USDC subscribers.": "100+ USDC সাবস্ক্রাইবারদের মধ্যে $50,000 BNB পুল সমানভাবে ভাগ হবে।",
        "Plume FALX Structured Credit Facility": "Plume FALX স্ট্রাকচার্ড ক্রেডিট ফ্যাসিলিটি",
        "100 USDC": "100 USDC (সর্বনিম্ন)",
        "~8.5% APY estimated": "~8.5% APY আনুমানিক",
        "Hold through 2027-01-29": "2027-01-29 পর্যন্ত হোল্ড করুন",
        "Regular monthly redemption takes 45-90 days; instant fee 0.15%.": "নিয়মিত মাসিক রিডেম্পশনে 45-90 দিন লাগে; তাৎক্ষণিক ফি 0.15%।",
        "BoostFi Pre-TGE Booster Campaign: 1,000,000 BOOST": "BoostFi প্রি-TGE বুস্টার ক্যাম্পেইন: 1,000,000 BOOST",
        "BoostFi Booster": "BoostFi বুস্টার",
        "1. Open Wallet > Discover > Booster.\n2. Claim manually after lock-up ends.": "1. Wallet > Discover > Booster খুলুন।\n2. লক-আপ শেষে ম্যানুয়ালি ক্লেইম করুন।",
        "1,000,000 BOOST (2% of total supply).": "1,000,000 BOOST (মোট সাপ্লাইয়ের 2%)।",
        "Week 1 of 4": "4 সপ্তাহের মধ্যে সপ্তাহ 1",
        "61 Alpha Points (checked, not spent)": "61 Alpha Points (যাচাই করা হবে, খরচ হবে না)",
        "Swap at least 10 USDC on BNB Chain": "BNB চেইনে কমপক্ষে 10 USDC সোয়াপ করুন",
        "on-chain": "অন-চেইন যাচাই",
        "Follow official BoostFi account": "অফিশিয়াল BoostFi অ্যাকাউন্ট ফলো করুন",
        "social check": "সোশ্যাল যাচাই",
        "Locked until TGE; weekly unlock schedule": "TGE পর্যন্ত লক থাকবে; সাপ্তাহিক আনলক সময়সূচী",
        "Decided by BoostFi project team": "BoostFi প্রজেক্ট টিম সিদ্ধান্ত নেবে",
        "2027-01-15": "2027-01-15 (নির্ধারিত তারিখ)",
    }
    return {k: mapping.get(v, f"বাংলা: {v}") for k, v in fields.items()}


def test_validation_preserves_numbers_dates_pairs_tokens_urls_and_rejects_alterations() -> None:
    """Strict field validator catches altered numbers, dates, pairs, tokens, URLs, truncation & promises."""
    assert BOT_VERSION == "2.2.0"
    assert HealthState().build_payload()["version"] == "2.2.0"

    en = (
        "Trade 500 USD on ETH/USDC by 2026-12-17 10:00 for 400 BNB (15% bonus). "
        "See https://www.binance.com/en/support/announcement/detail/s16"
    )
    good_bn = (
        "400 BNB (15% বোনাস) পেতে 2026-12-17 10:00-এর মধ্যে ETH/USDC-এ 500 USD ট্রেড করুন। "
        "দেখুন https://www.binance.com/en/support/announcement/detail/s16"
    )
    ok, errs = validate_bn_translation_field(en, good_bn, required_tokens={"BNB", "ETH", "USDC", "USD"})
    assert ok is True and errs == []

    # Altered number (500 -> 600)
    bad_num = good_bn.replace("500", "600")
    ok_n, errs_n = validate_bn_translation_field(en, bad_num, required_tokens={"BNB"})
    assert ok_n is False and any("number_mismatch" in e for e in errs_n)

    # Altered pair (ETH/USDC -> BTC/USDC)
    bad_pair = good_bn.replace("ETH/USDC", "BTC/USDC")
    ok_p, errs_p = validate_bn_translation_field(en, bad_pair, required_tokens={"BNB"})
    assert ok_p is False and any("pair_mismatch" in e for e in errs_p)

    # Altered date (2026-12-17 -> 2026-12-18)
    bad_date = good_bn.replace("2026-12-17", "2026-12-18")
    ok_d, errs_d = validate_bn_translation_field(en, bad_date, required_tokens={"BNB"})
    assert ok_d is False and any("missing_date" in e for e in errs_d)

    # Dropped token symbol (BNB removed)
    bad_tok = good_bn.replace("400 BNB", "400 টোকেন")
    ok_t, errs_t = validate_bn_translation_field(en, bad_tok, required_tokens={"BNB"})
    assert ok_t is False and any("missing_token(BNB)" in e for e in errs_t)

    # Altered URL
    bad_url = good_bn.replace("/detail/s16", "/detail/evil")
    ok_u, errs_u = validate_bn_translation_field(en, bad_url, required_tokens={"BNB"})
    assert ok_u is False and any("url_mismatch" in e for e in errs_u)

    # Profit promise injected
    bad_prom = good_bn + " নিশ্চিত লাভ!"
    ok_pr, errs_pr = validate_bn_translation_field(en, bad_prom, required_tokens={"BNB"})
    assert ok_pr is False and any("forbidden_profit_promise" in e for e in errs_pr)


@pytest.mark.asyncio
async def test_new_events_auto_translate_spot_defi_booster_no_admin_tap_and_join_guide_coexists() -> None:
    """New Spot, DeFi, and Booster events auto-queue & save full BN with ZERO admin tap;
    BN user sees BN card, EN user sees EN card, identical structure, Join Guide BN+EN still works,
    and ZERO duplicate user notifications are sent after translation finishes."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

    gemini_calls: list[dict[str, Any]] = []

    def _mock_gemini(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_text = body["contents"][0]["parts"][0]["text"]
        parsed = json.loads(user_text)
        gemini_calls.append(parsed)
        if "fields" in parsed:
            return _gemini_ok_response({"translations": _fake_bn_translate_payload(parsed["fields"])})
        # Join guide bundle call
        etype = parsed.get("event_type", "")
        if etype == "spot_tournament":
            return _gemini_ok_response(
                {
                    "title_bn": "স্পট ট্রেডিং টুর্নামেন্ট সিজন 16: 400 BNB ভাগ করুন",
                    "short_title_bn": "স্পট সিজন 16",
                    "en": {
                        "what_is_it": "Spot Season 16 trading event for 400 BNB.",
                        "steps": ["Click Join Now before trading.", "Trade 500 USD on ETH/USDC or SIGN/USDT."],
                        "how_reward_works": "Share 400 BNB vouchers.",
                        "warnings": ["Volume before Join Now does not count."],
                    },
                    "bn": {
                        "what_is_it": "400 BNB-এর Spot সিজন 16 ইভেন্ট।",
                        "steps": ["ট্রেডের আগে Join Now ক্লিক করুন।", "ETH/USDC বা SIGN/USDT-এ 500 USD ট্রেড করুন।"],
                        "how_reward_works": "400 BNB ভাউচার ভাগ হবে।",
                        "warnings": ["Join Now-এর আগের volume গণনা হবে না।"],
                    },
                }
            )
        return _gemini_ok_response(
            {
                "title_bn": None,
                "short_title_bn": None,
                "en": {
                    "what_is_it": "Official Binance Web3 event.",
                    "steps": ["Open Binance Wallet and complete the stated requirement."],
                    "how_reward_works": "Eligible users share the stated reward pool.",
                    "warnings": ["Check official page for full rules."],
                },
                "bn": {
                    "what_is_it": "অফিশিয়াল Binance Web3 ইভেন্ট।",
                    "steps": ["Binance Wallet খুলে নির্ধারিত শর্ত পূরণ করুন।"],
                    "how_reward_works": "যোগ্য ব্যবহারকারীরা নির্ধারিত reward পুল ভাগ পাবেন।",
                    "warnings": ["সম্পূর্ণ নিয়মের জন্য official page-এ দেখুন।"],
                },
            }
        )

    gemini = GeminiAdvisor(
        api_key="test-fake-gemini-key-1234567890",
        db=db,
        error_log=ErrorLogService(db=db),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_mock_gemini)),
    )
    bot = FakeBot()
    cache = BotCache()
    notifier = NotificationService(db=db, bot=bot, cache=cache)
    exp_svc = EventExplanationService(db=db, gemini=gemini, cache=cache)
    trans_svc = EventTranslationService(db=db, gemini=gemini, cache=cache)
    ev_svc = EventService(
        db=db,
        notifier=notifier,
        cache=cache,
        explanation_service=exp_svc,
        translation_service=trans_svc,
    )
    try:
        ev_spot, a1 = await ev_svc.ingest_candidate(_spot_candidate(), now_utc=NOW, notify=True)
        ev_defi, a2 = await ev_svc.ingest_candidate(_defi_candidate(), now_utc=NOW, notify=True)
        ev_boost, a3 = await ev_svc.ingest_candidate(_booster_candidate(), now_utc=NOW, notify=True)
        assert (a1, a2, a3) == ("created", "created", "created")

        # 3 new events * 3 opted-in users (owner, USER_EN, USER_BN) = 9 initial notifications
        notif_count_before = len(bot.sent_messages)
        assert notif_count_before == 9

        # Flush auto-queued background translation + join guide tasks (ZERO admin taps!)
        await trans_svc.flush_queued_tasks()
        await exp_svc.flush_queued_tasks()

        # ZERO extra notifications sent after translation/explanation completed!
        assert len(bot.sent_messages) == notif_count_before

        # 1. Spot: BN user sees BN card, EN user sees EN card, identical line count & grouping
        s_en = await db.get_event_detail(ev_spot["id"], "en")
        s_bn = await db.get_event_detail(ev_spot["id"], "bn")
        spot_card_en = render_event_detail(ev_spot, s_en, "en")
        spot_card_bn = render_event_detail(ev_spot, s_bn, "bn")
        assert len(spot_card_en.splitlines()) == len(spot_card_bn.splitlines())
        assert s_bn["title"] == "স্পট ট্রেডিং টুর্নামেন্ট সিজন 16: 400 BNB ভাগ করুন"
        assert "ETH/USDC বা SIGN/USDT-এ কমপক্ষে 500 USD ট্রেড করুন।" in s_bn["how_to_join"]
        assert "2026-12-31 তারিখের মধ্যে 400 BNB টোকেন ভাউচার বিতরণ করা হবে।" in s_bn["reward_text"]
        assert "🎯 সর্বনিম্ন volume: 500 USD" in spot_card_bn
        assert s_bn["extra_json"]["bn_translation_meta"]["status"] == "ready"
        assert s_bn["extra_json"]["bn_translation_pending"] is False
        # Join guide also generated in BOTH EN and BN!
        assert (s_en["extra_json"].get("join_guide_text") or "").strip()
        assert (s_bn["extra_json"].get("join_guide_text") or "").strip()

        # 2. DeFi: ALL non-Spot fields translated into Bengali for BN user, EN untouched for EN user
        # (minimal card shows short title + vault + APY; full lock/redemption/how_to_join live in Join Guide!)
        from bot.formatting import render_event_join_guide_view

        d_en = await db.get_event_detail(ev_defi["id"], "en")
        d_bn = await db.get_event_detail(ev_defi["id"], "bn")
        defi_card_en = render_event_detail(ev_defi, d_en, "en")
        defi_card_bn = render_event_detail(ev_defi, d_bn, "bn")
        defi_guide_en = render_event_join_guide_view(ev_defi, d_en, "en")
        defi_guide_bn = render_event_join_guide_view(ev_defi, d_bn, "bn")
        assert "Plume FALX স্ট্রাকচার্ড ক্রেডিট ফ্যাসিলিটি" in defi_card_bn
        assert "~8.5% APY আনুমানিক" in defi_card_bn
        assert "2027-01-29 পর্যন্ত হোল্ড করুন" in defi_guide_bn
        assert "নিয়মিত মাসিক রিডেম্পশনে 45-90 দিন লাগে; তাৎক্ষণিক ফি 0.15%।" in defi_guide_bn
        assert "nFXCF মিন্ট করতে কমপক্ষে 100 USDC সাবস্ক্রাইব করুন।" in (d_bn.get("how_to_join") or "")
        assert "Regular monthly redemption takes 45-90 days" in defi_guide_en
        assert "Regular monthly redemption" not in defi_guide_bn

        # 3. Booster: quests (action + verification), vesting, alpha_threshold, unlock_date all in BN!
        b_en = await db.get_event_detail(ev_boost["id"], "en")
        b_bn = await db.get_event_detail(ev_boost["id"], "bn")
        boost_card_en = render_event_detail(ev_boost, b_en, "en")
        boost_card_bn = render_event_detail(ev_boost, b_bn, "bn")
        assert "61 Alpha Points (যাচাই করা হবে, খরচ হবে না)" in boost_card_bn
        assert "BNB চেইনে কমপক্ষে 10 USDC সোয়াপ করুন" in boost_card_bn
        assert "অন-চেইন যাচাই" in boost_card_bn
        assert "TGE পর্যন্ত লক থাকবে; সাপ্তাহিক আনলক সময়সূচী" in boost_card_bn
        assert "BoostFi প্রজেক্ট টিম সিদ্ধান্ত নেবে" in boost_card_bn
        assert "Swap at least 10 USDC on BNB Chain" in boost_card_en
        assert "Swap at least 10 USDC" not in boost_card_bn
        assert gemini.calls_today >= 3
    finally:
        await gemini.close()


@pytest.mark.asyncio
async def test_validation_rejection_retries_once_saves_nothing_and_logs_gemini_error() -> None:
    """Altered numbers in Gemini output fail validation, retry ONCE, save NOTHING, and log reason."""
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    attempts = {"count": 0}

    def _bad_numbers_gemini(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        body = json.loads(request.content.decode("utf-8"))
        parsed = json.loads(body["contents"][0]["parts"][0]["text"])
        bad = {k: f"ভুল সংখ্যা 999999 {v}" for k, v in parsed["fields"].items()}
        return _gemini_ok_response({"translations": bad})

    gemini = GeminiAdvisor(
        api_key="test-fake-gemini-key-1234567890",
        db=db,
        error_log=err_log,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_bad_numbers_gemini)),
    )
    trans_svc = EventTranslationService(db=db, gemini=gemini, error_log=err_log)
    ev_svc = EventService(db=db, translation_service=trans_svc)
    try:
        ev, _ = await ev_svc.ingest_candidate(_defi_candidate("defi-bad-num"), now_utc=NOW, notify=False)
        await trans_svc.flush_queued_tasks()

        # Retried ONCE (attempt 1 + retry attempt 2 = 2 calls total)
        assert attempts["count"] == 2
        det_bn = await db.get_event_detail(ev["id"], "bn")
        # Nothing bad was saved!
        assert "999999" not in det_bn["title"]
        assert "999999" not in det_bn["how_to_join"]
        assert det_bn["extra_json"]["bn_translation_pending"] is True
        meta = det_bn["extra_json"]["bn_translation_meta"]
        assert meta["status"] == "failed"
        assert meta["needs_review_bn"] is True

        # Logged under component="gemini" with exact rejection reason
        rej_logs = [
            e
            for e in db.store.error_logs
            if e["component"] == "gemini" and e["error_type"] == "GeminiTranslationRejected"
        ]
        assert len(rej_logs) == 2
        assert "number_mismatch" in rej_logs[0]["error_message"]
    finally:
        await gemini.close()


@pytest.mark.asyncio
async def test_en_edit_retranslates_unlocked_while_admin_locked_bn_is_preserved_and_cache_works() -> None:
    """EN edit triggers BN re-translation for unlocked fields, NEVER overwrites admin-locked BN,
    and identical source hash is cached with 0 extra Gemini calls."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    calls: list[dict[str, str]] = []

    def _mock_gemini(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        parsed = json.loads(body["contents"][0]["parts"][0]["text"])
        calls.append(dict(parsed["fields"]))
        return _gemini_ok_response({"translations": _fake_bn_translate_payload(parsed["fields"])})

    gemini = GeminiAdvisor(
        api_key="test-fake-gemini-key-1234567890",
        db=db,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_mock_gemini)),
    )
    trans_svc = EventTranslationService(db=db, gemini=gemini)
    ev_svc = EventService(db=db, translation_service=trans_svc)
    try:
        ev, _ = await ev_svc.ingest_candidate(_defi_candidate("defi-lock-cache"), now_utc=NOW, notify=False)
        await trans_svc.flush_queued_tasks()
        assert len(calls) == 1
        assert gemini.calls_today == 1

        # Re-running with SAME source hash hits cache -> ZERO extra Gemini calls!
        res_cached = await trans_svc.translate_for_event(ev["id"], now_utc=NOW)
        assert res_cached["status"] == "cached"
        assert len(calls) == 1
        assert gemini.calls_today == 1

        # Admin locks BN title manually
        ok_lock, _ = await ev_svc.admin_edit_field(
            OWNER_ID, ev["id"], "title", "bn", "অ্যাডমিনের কাস্টম বাংলা শিরোনাম ($50,000 BNB)"
        )
        assert ok_lock is True

        # Admin edits EN redemption_rules -> auto-queues BN re-translation!
        ok_en, _ = await ev_svc.admin_edit_field(
            OWNER_ID,
            ev["id"],
            "redemption_rules",
            "en",
            "Updated redemption takes 30 days with 0.15% instant fee.",
        )
        assert ok_en is True
        await trans_svc.flush_queued_tasks()

        det_bn = await db.get_event_detail(ev["id"], "bn")
        # Locked BN title was NEVER overwritten!
        assert det_bn["title"] == "অ্যাডমিনের কাস্টম বাংলা শিরোনাম ($50,000 BNB)"
        # Updated unlocked EN field WAS translated into BN (and unchanged fields came from field cache)!
        assert "বাংলা: Updated redemption takes 30 days with 0.15% instant fee." == det_bn["extra_json"]["redemption_rules"]
        # Only the 1 changed field had to be sent to Gemini (field-level cache saved all other fields!)
        assert list(calls[-1].keys()) == ["extra.redemption_rules"]
    finally:
        await gemini.close()


@pytest.mark.asyncio
async def test_backfill_rate_limited_no_duplicate_notify_quota_failure_and_admin_ui() -> None:
    """Covers:
    - Backfill queues existing missing-BN events respecting limit=2 with zero duplicate notifications.
    - Gemini 429 Retry-After / failure: event still publishes in EN, retry queued, Admin Stats shows
      missing-BN count & Gemini calls today, Admin Event Actions shows status + Re-translate BN (Reply Keyboard only).
    """
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

    mode = {"quota_429": True}

    def _mock_gemini(request: httpx.Request) -> httpx.Response:
        if mode["quota_429"]:
            return httpx.Response(
                429,
                headers={"Retry-After": "180"},
                json={"error": {"status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}},
            )
        body = json.loads(request.content.decode("utf-8"))
        parsed = json.loads(body["contents"][0]["parts"][0]["text"])
        return _gemini_ok_response({"translations": _fake_bn_translate_payload(parsed["fields"])})

    err_log = ErrorLogService(db=db)
    gemini = GeminiAdvisor(
        api_key="test-fake-gemini-key-1234567890",
        db=db,
        error_log=err_log,
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_mock_gemini)),
    )
    bot = FakeBot()
    cache = BotCache()
    notifier = NotificationService(db=db, bot=bot, cache=cache)
    trans_svc = EventTranslationService(db=db, gemini=gemini, cache=cache, error_log=err_log)
    # Seed 3 events BEFORE translation (simulating existing DB events missing BN)
    ev_svc = EventService(db=db, notifier=notifier, cache=cache, translation_service=trans_svc)
    try:
        ev1, _ = await ev_svc.ingest_candidate(_spot_candidate("spot-bf-1"), now_utc=NOW, notify=True)
        ev2, _ = await ev_svc.ingest_candidate(_defi_candidate("defi-bf-2"), now_utc=NOW, notify=False)
        ev3, _ = await ev_svc.ingest_candidate(_booster_candidate("boost-bf-3"), now_utc=NOW, notify=False)
        await trans_svc.flush_queued_tasks()

        # 1. Event 1 STILL published in EN despite 429 quota failure!
        assert ev1["status"] == "running" and ev1["needs_review"] is False
        assert gemini.rate_limit_backoff_remaining() >= 170.0  # Respected Retry-After: 180!
        assert any(
            e["component"] == "gemini" and e["error_type"] == "GeminiQuotaRateLimit"
            for e in db.store.error_logs
        )
        notifs_after_publish = len(bot.sent_messages)
        assert notifs_after_publish == 2  # owner + USER_BN for ev1

        # 2. Admin Stats shows Events missing BN = 3 & Gemini calls today!
        ctx = FakeContext(
            bot,
            {
                "db": db,
                "cache": cache,
                "gemini": gemini,
                "translation_service": trans_svc,
                "event_service": ev_svc,
                "error_log": err_log,
            },
        )
        u_stats = FakeUpdate(OWNER_ID)
        await admin_handlers._show_admin_stats(u_stats, ctx)
        stats_txt = u_stats.effective_message.replies[-1]["text"]
        assert "Events missing BN: <b>3</b>" in stats_txt
        assert f"Gemini calls today: <b>{gemini.calls_today}</b>" in stats_txt

        # 3. Admin Event Actions shows pending status + Reply-Keyboard-only Re-translate BN button (NO inline!)
        u_ev = FakeUpdate(OWNER_ID)
        await admin_handlers._show_admin_event_actions(u_ev, ctx, ev2["id"])
        ev_reply = u_ev.effective_message.replies[-1]
        assert isinstance(ev_reply["reply_markup"], ReplyKeyboardMarkup)
        assert "BN Translation: <code>pending ⏳</code>" in ev_reply["text"]
        assert "🌐 Re-translate BN" in extract_button_texts(ev_reply["reply_markup"])

        # 4. Quota recovers -> backfill respects rate limit (limit=2) with ZERO duplicate notifications!
        mode["quota_429"] = False
        gemini._rate_limit_backoff_until = 0.0
        bf1 = await trans_svc.process_pending_and_backfill(
            limit=2, now_utc=datetime.now(timezone.utc) + timedelta(hours=1)
        )
        assert bf1["translated"] == 2
        assert len(bot.sent_messages) == notifs_after_publish  # ZERO duplicate notifications!

        counts_mid = await trans_svc.count_missing_bn()
        assert counts_mid["missing_bn"] == 1

        # 5. Admin taps Reply Keyboard "🌐 Re-translate BN" on the remaining event -> translates & shows ready!
        u_ev3 = FakeUpdate(OWNER_ID)
        await admin_handlers._show_admin_event_actions(u_ev3, ctx, ev3["id"])
        r_retrans = await tap_button(OWNER_ID, "🌐 Re-translate BN", ctx)
        assert "Bengali translation updated" in r_retrans["text"]
        assert "BN Translation: <code>ready ✅</code>" in r_retrans["text"]
        assert isinstance(r_retrans["reply_markup"], ReplyKeyboardMarkup)

        counts_end = await trans_svc.count_missing_bn()
        assert counts_end["missing_bn"] == 0
        assert len(bot.sent_messages) == notifs_after_publish
    finally:
        await gemini.close()


# ===========================================================================
# Section 7: test_gemini_join_guide.py
# ===========================================================================

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.checkers.announcements import parse_announcement_to_candidate
from bot.formatting import render_event_detail, render_event_join_guide_view
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.handlers import start as start_handlers
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.explanation import EventExplanationService
from bot.services.gemini import (
    GeminiAdvisor,
    _JoinGuideBundleSchema,
    validate_join_guide_bundle,
)
from bot.services.notify import NotificationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)
from tests.test_acceptance import NOW_REF, SEASON_16_ANNOUNCEMENT, STRN_ANNOUNCEMENT

_6_OWNER_ID = 940001
_6_USER_EN = 940010
_6_USER_BN = 940011
_6_FAKE_GEMINI_KEY = "AIzaSyTestJoinGuideFakeKey1234567890"


def _6__gemini_ok_response(payload_dict: dict[str, Any]) -> httpx.Response:
    body = {
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {
                    "parts": [{"text": json.dumps(payload_dict, ensure_ascii=False)}]
                },
            }
        ]
    }
    return httpx.Response(200, json=body)


def _make_mock_gemini(
    responder: Any,
    *,
    db: Any = None,
    error_log: Any = None,
    daily_quota_limit: int = 200,
) -> tuple[GeminiAdvisor, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        req_json = json.loads(request.content.decode("utf-8"))
        calls.append({"url": str(request.url), "body": req_json})
        return responder(req_json, len(calls))

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    adv = GeminiAdvisor(
        api_key=_6_FAKE_GEMINI_KEY,
        model="gemini-2.5-flash",
        db=db,
        error_log=error_log,
        http_client=client,
        max_retries=0,
        daily_quota_limit=daily_quota_limit,
    )
    return adv, calls


def _valid_spot_s16_payload() -> dict[str, Any]:
    return {
        "title_bn": "বাইন্যান্স স্পট ট্রেডিং টুর্নামেন্ট সিজন 16 (400 BNB)",
        "short_title_bn": "স্পট টুর্নামেন্ট S16",
        "en": {
            "what_is_it": "A Binance Spot trading contest where eligible traders share 400 BNB.",
            "steps": [
                "Open the Binance Spot Tournament landing page and tap Join Now first.",
                "Trade ETH/USDC or SIGN/USDT on Binance Spot (volume = total buy + sell).",
                "Reach at least 500 USD equivalent trading volume during the event.",
            ],
            "how_reward_works": "Top 1,000 ranks receive fixed tier vouchers; remaining eligible users share 80 BNB proportionally (capped at 0.1 BNB each).",
            "warnings": [
                "Trades made before tapping Join Now do not count.",
                "Zero-fee pairs are excluded; check official page for eligibility.",
            ],
        },
        "bn": {
            "what_is_it": "এটি বাইন্যান্স স্পট ট্রেডিং প্রতিযোগিতা যেখানে যোগ্য ট্রেডাররা 400 BNB ভাগ করে নেবেন।",
            "steps": [
                "প্রথমে বাইন্যান্স স্পট পেজে গিয়ে Join Now বাটনে ট্যাপ করুন।",
                "ETH/USDC বা SIGN/USDT পেয়ারে স্পট ট্রেড করুন (volume = মোট কেনা+বেচার পরিমাণ)।",
                "ইভেন্ট চলাকালীন কমপক্ষে 500 USD সমমূল্যের ট্রেড সম্পন্ন করুন।",
            ],
            "how_reward_works": "শীর্ষ 1,000 জন নির্ধারিত ভাউচার পাবেন; বাকিরা তাদের ভলিউম অনুযায়ী 80 BNB ভাগ পাবেন (প্রতি জনে সর্বোচ্চ 0.1 BNB)।",
            "warnings": [
                "Join Now চাপার আগের কোনো ট্রেড গণনা হবে না।",
                "জিরো-ফি পেয়ার বাদ যাবে; বিস্তারিত official page-এ দেখুন।",
            ],
        },
    }


def _category_fixtures() -> list[tuple[str, EventCandidate, dict[str, Any]]]:
    spot_cand = parse_announcement_to_candidate(
        "spot-cat-s16",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    assert spot_cand is not None

    alpha_trade_cand = parse_announcement_to_candidate(
        "alpha-cat-strn",
        "Binance Alpha STRN Trading Competition",
        STRN_ANNOUNCEMENT,
    )
    assert alpha_trade_cand is not None

    alpha_points_cand = EventCandidate(
        source="binance_alpha",
        source_event_id="ap-cat-cys",
        event_type="alpha_points",
        start_at=NOW_REF - timedelta(hours=1),
        end_at=NOW_REF + timedelta(hours=12),
        prize_pool_text="60 CYS",
        prize_pool_amount=Decimal("60"),
        prize_token="CYS",
        official_url="https://www.binance.com/en/support/announcement/detail/ap-cat-cys",
        detail_en={
            "title": "CYS Alpha Points Airdrop",
            "short_title": "CYS Airdrop",
            "how_to_join": "Check Alpha Points and confirm claim within 24 hours.",
            "extra_json": {
                "token": "CYS",
                "event_kind": "Airdrop",
                "threshold": 245,
                "cost_points": 15,
                "allocation": "60 CYS",
                "confirm_window": "24 hours",
            },
        },
    )
    alpha_points_payload = {
        "title_bn": "CYS আলফা পয়েন্টস এয়ারড্রপ",
        "short_title_bn": "CYS এয়ারড্রপ",
        "en": {
            "what_is_it": "Claim 60 CYS using your Binance Alpha Points.",
            "steps": [
                "Earn Alpha Points from balance and Alpha token purchases (daily 23:59:59 UTC snapshot).",
                "Check if you meet the 245 Alpha Points threshold on the Alpha Events page.",
                "Confirm your claim within 24 hours (spends 15 points).",
            ],
            "how_reward_works": "Each confirmed claim receives a fixed 60 CYS allocation.",
            "warnings": ["Points expire 15 days after being earned; unclaimed rewards expire after 24 hours."],
        },
        "bn": {
            "what_is_it": "আপনার বাইন্যান্স আলফা পয়েন্ট দিয়ে 60 CYS ক্লেইম করার ইভেন্ট।",
            "steps": [
                "ব্যালেন্স ও আলফা টোকেন কেনা থেকে আলফা পয়েন্ট জমা করুন (প্রতিদিন 23:59:59 UTC স্ন্যাপশট)।",
                "আলফা ইভেন্ট পেজে আপনার 245 পয়েন্ট হয়েছে কিনা দেখুন।",
                "24 ঘণ্টার মধ্যে ক্লেইম কনফার্ম করুন (15 পয়েন্ট খরচ হবে)।",
            ],
            "how_reward_works": "প্রতিটি কনফার্ম ক্লেইমে নির্দিষ্ট 60 CYS পাওয়া যাবে।",
            "warnings": ["পয়েন্ট অর্জনের 15 দিন পর মেয়াদ শেষ হয় এবং 24 ঘণ্টার মধ্যে কনফার্ম করতে হবে।"],
        },
    }

    defi_cand = EventCandidate(
        source="binance_web3_defi",
        source_event_id="defi-cat-nfxcf",
        event_type="defi",
        start_at=NOW_REF - timedelta(days=1),
        end_at=NOW_REF + timedelta(days=30),
        prize_pool_text="50,000 BNB",
        prize_pool_amount=Decimal("50000"),
        prize_token="BNB",
        official_url="https://web3.binance.com/en/earn/defi-cat-nfxcf",
        detail_en={
            "title": "Plume nFXCF RWA Earn Vault",
            "short_title": "Plume nFXCF",
            "how_to_join": "Deposit at least 100 USDC via Binance Wallet > Discover > DeFi.",
            "extra_json": {
                "vault_name": "Plume nFXCF",
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "apy": "~11% APY",
                "lock_period": "60 days",
                "redemption_rules": "Monthly redemption takes 45-90 days.",
            },
        },
    )
    defi_payload = {
        "title_bn": "Plume nFXCF RWA আর্ন ভল্ট",
        "short_title_bn": "Plume nFXCF",
        "en": {
            "what_is_it": "Deposit USDC into the Plume nFXCF vault via Binance Wallet to earn APY and share 50,000 BNB.",
            "steps": [
                "Open Binance Wallet > Discover > DeFi and select Plume nFXCF.",
                "Deposit at least 100 USDC to receive nFXCF receipt tokens.",
                "Hold the receipt token for the 60 days period.",
            ],
            "how_reward_works": "Earn variable ~11% APY plus a share of the 50,000 BNB reward pool.",
            "warnings": [
                "Redemption is monthly and may take 45-90 days.",
                "Principal is NOT protected; market and smart-contract risks apply.",
            ],
        },
        "bn": {
            "what_is_it": "বাইন্যান্স ওয়ালেটের Plume nFXCF ভল্টে USDC জমা রেখে APY ও 50,000 BNB পুলের অংশ পাওয়ার ইভেন্ট।",
            "steps": [
                "Binance Wallet > Discover > DeFi-তে গিয়ে Plume nFXCF খুলুন।",
                "কমপক্ষে 100 USDC জমা দিন এবং nFXCF রিসিপ্ট টোকেন নিন।",
                "60 দিন রিসিপ্ট টোকেন ধরে রাখুন।",
            ],
            "how_reward_works": "পরিবর্তনশীল ~11% APY এবং 50,000 BNB রিওয়ার্ড পুলের অংশ পাবেন।",
            "warnings": [
                "টাকা তুলতে মাসে একবার রিডেম্পশন হয় এবং 45-90 দিন লাগতে পারে।",
                "মূলধন সুরক্ষিত নয়; ক্ষতির ঝুঁকি আছে।",
            ],
        },
    }

    booster_cand = EventCandidate(
        source="binance_web3_booster",
        source_event_id="booster-cat-demo",
        event_type="booster",
        start_at=NOW_REF - timedelta(days=1),
        end_at=NOW_REF + timedelta(days=14),
        prize_pool_text="2,000,000 TKN",
        prize_pool_amount=Decimal("2000000"),
        prize_token="TKN",
        official_url="https://web3.binance.com/en/booster/demo",
        detail_en={
            "title": "Demo Pre-TGE Booster Campaign",
            "short_title": "Demo Booster",
            "how_to_join": "Complete quests in Binance Wallet > Discover > Booster and claim manually after unlock.",
            "extra_json": {
                "project": "Demo",
                "token": "TKN",
                "alpha_threshold": "61 Alpha Points (checked, not spent)",
                "quests": [{"action": "Swap 50 USDT on BNB Chain", "verification": "on-chain"}],
                "vesting": "Locked until project unlock after TGE.",
            },
        },
    )
    booster_payload = {
        "title_bn": "Demo প্রি-TGE বুস্টার ক্যাম্পেইন",
        "short_title_bn": "Demo বুস্টার",
        "en": {
            "what_is_it": "A Pre-TGE Binance Wallet quest campaign sharing 2,000,000 TKN.",
            "steps": [
                "Open Binance Wallet > Discover > Booster and check your 61 Alpha Points (checked, not spent).",
                "Complete the quest: Swap 50 USDT on BNB Chain.",
                "After project unlock/TGE, claim TKN manually in Binance Wallet (small BNB gas needed).",
            ],
            "how_reward_works": "Eligible quest completers share 2,000,000 TKN under the project vesting schedule.",
            "warnings": ["Rewards stay locked until the project unlocks them after TGE."],
        },
        "bn": {
            "what_is_it": "বাইন্যান্স ওয়ালেটের প্রি-TGE কোয়েস্ট ক্যাম্পেইন যেখানে 2,000,000 TKN ভাগ হবে।",
            "steps": [
                "Binance Wallet > Discover > Booster খুলে 61 আলফা পয়েন্ট যাচাই করুন (পয়েন্ট কাটা হবে না)।",
                "BNB চেইনে 50 USDT সোয়াপ কোয়েস্ট সম্পন্ন করুন।",
                "TGE ও আনলকের পর বাইন্যান্স ওয়ালেটে নিজে ক্লেইম করুন (অল্প BNB গ্যাস লাগবে)।",
            ],
            "how_reward_works": "কোয়েস্ট সম্পন্নকারীরা ভেস্টিং অনুযায়ী 2,000,000 TKN-এর অংশ পাবেন।",
            "warnings": ["প্রজেক্ট আনলক না করা পর্যন্ত রিওয়ার্ড লক থাকবে।"],
        },
    }

    alpha_trade_payload = {
        "title_bn": "বাইন্যান্স আলফা STRN ট্রেডিং কম্পিটিশন",
        "short_title_bn": "আলফা STRN প্রতিযোগিতা",
        "en": {
            "what_is_it": "Buy STRN on Binance Wallet or Binance Alpha to share 1,000,000 STRN per round.",
            "steps": [
                "Open Binance Wallet (Keyless) or Binance Alpha and tap Join first.",
                "Buy STRN only during Round 1 or Round 2 (selling does not count).",
                "Claim your 500 STRN reward within 14 days once claimable.",
            ],
            "how_reward_works": "Top 2,000 buyers per round share 1,000,000 STRN equally (500 STRN each).",
            "warnings": [
                "Only purchases count; third-party dApps and bridging are excluded.",
                "Binance does not publish the Top 2,000 cutoff volume.",
            ],
        },
        "bn": {
            "what_is_it": "বাইন্যান্স ওয়ালেট বা আলফায় STRN কিনে প্রতি রাউন্ডে 1,000,000 STRN ভাগ করে নেওয়ার প্রতিযোগিতা।",
            "steps": [
                "Binance Wallet (Keyless) বা Binance Alpha খুলে প্রথমে Join চাপুন।",
                "শুধু STRN কিনুন (বিক্রি গণনা হবে না)।",
                "ক্লেইম চালু হলে 14 দিনের মধ্যে 500 STRN ক্লেইম করুন।",
            ],
            "how_reward_works": "প্রতি রাউন্ডে শীর্ষ 2,000 ক্রেতা সমানভাবে 500 STRN করে পাবেন।",
            "warnings": [
                "শুধু ক্রয় গণনা হবে; থার্ড-পার্টি dApp ও ব্রিজিং বাদ।",
                "বাইন্যান্স শীর্ষ 2,000 কাটঅফ ভলিউম প্রকাশ করে না।",
            ],
        },
    }

    return [
        ("spot_tournament", spot_cand, _valid_spot_s16_payload()),
        ("alpha_trading", alpha_trade_cand, alpha_trade_payload),
        ("alpha_points", alpha_points_cand, alpha_points_payload),
        ("defi", defi_cand, defi_payload),
        ("booster", booster_cand, booster_payload),
    ]


@pytest.mark.asyncio
async def test_new_event_auto_generates_bn_en_explanation_all_5_categories_and_spot_stays_short() -> None:
    """New events auto-generate BN+EN explanations (1 call/event), BN sees BN, EN sees EN,
    Spot short card stays short while Join Guide button view shows compact BN/EN guide, ZERO dup notify."""
    db = InMemoryDatabase()
    await db.upsert_user(_6_USER_EN, "u_en")
    await db.set_user_language(_6_USER_EN, "en")
    await db.upsert_user(_6_USER_BN, "u_bn")
    await db.set_user_language(_6_USER_BN, "bn")
    bot = FakeBot()
    cache = BotCache()
    notifier = NotificationService(db=db, bot=bot, cache=cache)

    fixtures = _category_fixtures()
    payload_by_idx = {idx + 1: p for idx, (_, _, p) in enumerate(fixtures)}
    gemini, calls = _make_mock_gemini(
        lambda _req, n: _6__gemini_ok_response(payload_by_idx[n]),
        db=db,
    )
    exp_svc = EventExplanationService(db=db, gemini=gemini, cache=cache)
    svc = EventService(db=db, notifier=notifier, cache=cache, explanation_service=exp_svc)

    created_events: dict[str, dict[str, Any]] = {}
    for etype, cand, _payload in fixtures:
        ev, action = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=True)
        assert action == "created" and ev is not None
        created_events[etype] = ev

    # Flush queued background tasks -> 1 batched call per event (5 total), ZERO extra user notifications!
    await exp_svc.flush_queued_tasks()
    assert len(calls) == 5
    # Only the 5 initial new-event notifications (2 users * 5 = 10), ZERO duplicate explanation notifications!
    assert len(bot.sent_messages) == 10

    # Verify Spot short card stays STRICTLY short (no bloated join-guide inline!),
    # while "📘 How to Join & Earn" / "📘 কীভাবে অংশ নেবেন ও আয় করবেন" view shows compact BN/EN guide!
    spot_ev = created_events["spot_tournament"]
    spot_en = await db.get_event_detail(spot_ev["id"], "en")
    spot_bn = await db.get_event_detail(spot_ev["id"], "bn")
    spot_card_en = render_event_detail(spot_ev, spot_en, "en")
    assert "🪜 How to join:" not in spot_card_en  # Spot card stays short!
    assert "ETH/USDC · SIGN/USDT" in spot_card_en

    ctx = FakeContext(bot, {"db": db, "cache": cache})
    u_en = FakeUpdate(_6_USER_EN)
    await browse_handlers.show_event_detail(u_en, ctx, spot_ev["id"])
    assert "📘 How to Join & Earn" in extract_button_texts(u_en.effective_message.replies[-1]["reply_markup"])
    r_guide_en = await tap_button(_6_USER_EN, "📘 How to Join & Earn", ctx)
    assert "How to Join &amp; Earn" in r_guide_en["text"]
    assert "ETH/USDC or SIGN/USDT" in r_guide_en["text"]
    assert "500 USD" in r_guide_en["text"]
    assert "Deadline:" in r_guide_en["text"]
    assert "Official Binance Link" in r_guide_en["text"]

    u_bn = FakeUpdate(_6_USER_BN)
    await browse_handlers.show_event_detail(u_bn, ctx, spot_ev["id"])
    assert "📘 কীভাবে অংশ নেবেন ও আয় করবেন" in extract_button_texts(u_bn.effective_message.replies[-1]["reply_markup"])
    r_guide_bn = await tap_button(_6_USER_BN, "📘 কীভাবে অংশ নেবেন ও আয় করবেন", ctx)
    assert "volume = মোট কেনা+বেচার পরিমাণ" in r_guide_bn["text"]
    assert "500 USD" in r_guide_bn["text"]
    assert "শেষ সময়:" in r_guide_bn["text"]
    assert "অফিসিয়াল Binance লিংক" in r_guide_bn["text"]

    # Non-Spot categories ALSO have compact BN/EN guides stored and rendered cleanly
    for etype in ("alpha_trading", "alpha_points", "defi", "booster"):
        ev_c = created_events[etype]
        d_en = await db.get_event_detail(ev_c["id"], "en")
        d_bn = await db.get_event_detail(ev_c["id"], "bn")
        assert d_en["extra_json"]["join_guide_meta"]["status"] == "ready"
        assert d_bn["extra_json"]["join_guide_meta"]["status"] == "ready"
        g_en = render_event_join_guide_view(ev_c, d_en, "en")
        g_bn = render_event_join_guide_view(ev_c, d_bn, "bn")
        assert len(g_en) <= 1800 and len(g_bn) <= 1800
        assert "📘" in g_en and "📘" in g_bn


@pytest.mark.asyncio
async def test_validation_rejects_altered_number_invented_step_and_guaranteed_profit() -> None:
    """Altered numbers, invented pairs, invented referral/futures steps, and 'guaranteed profit'
    in EN or BN are strictly rejected and logged to Error Logs."""
    cand = parse_announcement_to_candidate(
        "spot-val-s16",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    ev = {
        "id": "00000000-0000-0000-0000-000000000111",
        "event_type": "spot_tournament",
        "status": "running",
        "start_at": cand.start_at,
        "end_at": cand.end_at,
        "prize_pool_text": cand.prize_pool_text,
    }
    det_en = cand.detail_en

    # 1. Valid passes
    ok_base, reasons_base = validate_join_guide_bundle(
        _JoinGuideBundleSchema.model_validate(_valid_spot_s16_payload()), ev, det_en
    )
    assert ok_base and reasons_base == []

    # 2. Altered number (500 -> 999) rejected
    bad_num = _valid_spot_s16_payload()
    bad_num["en"]["steps"][2] = "Reach at least 999 USD trading volume."
    ok_num, r_num = validate_join_guide_bundle(_JoinGuideBundleSchema.model_validate(bad_num), ev, det_en)
    assert not ok_num and any("unverified_numbers" in r for r in r_num)

    # 3. Altered Bengali numeral (৫০০ -> ৯৯৯) rejected
    bad_bn_num = _valid_spot_s16_payload()
    bad_bn_num["bn"]["steps"][2] = "কমপক্ষে ৯৯৯ USD ট্রেড করুন।"
    ok_bn_num, r_bn_num = validate_join_guide_bundle(_JoinGuideBundleSchema.model_validate(bad_bn_num), ev, det_en)
    assert not ok_bn_num and any("unverified_numbers" in r for r in r_bn_num)

    # 4. Invented step (refer a friend) rejected
    bad_step = _valid_spot_s16_payload()
    bad_step["en"]["steps"].append("Refer a friend to double your reward.")
    ok_step, r_step = validate_join_guide_bundle(_JoinGuideBundleSchema.model_validate(bad_step), ev, det_en)
    assert not ok_step and any("invented_referral" in r for r in r_step)

    # 5. Forbidden promise ("guaranteed profit" / "নিশ্চিত লাভ") rejected
    bad_prom_en = _valid_spot_s16_payload()
    bad_prom_en["en"]["how_reward_works"] = "Join now for guaranteed profit from the 400 BNB pool."
    ok_pe, r_pe = validate_join_guide_bundle(_JoinGuideBundleSchema.model_validate(bad_prom_en), ev, det_en)
    assert not ok_pe and any("forbidden_promise" in r for r in r_pe)

    bad_prom_bn = _valid_spot_s16_payload()
    bad_prom_bn["bn"]["how_reward_works"] = "400 BNB পুল থেকে নিশ্চিত লাভ পাবেন।"
    ok_pb, r_pb = validate_join_guide_bundle(_JoinGuideBundleSchema.model_validate(bad_prom_bn), ev, det_en)
    assert not ok_pb and any("forbidden_promise" in r for r in r_pb)

    # 6. End-to-end through GeminiAdvisor -> returns None and logs GeminiExplanationRejected to Error Logs
    db = InMemoryDatabase()
    err_svc = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=_6_OWNER_ID, secrets=())
    gemini, _ = _make_mock_gemini(lambda _req, _n: _6__gemini_ok_response(bad_prom_en), db=db, error_log=err_svc)
    res = await gemini.generate_join_guide_bundle(ev, det_en)
    assert res is None
    assert any(e["error_type"] == "GeminiExplanationRejected" and e["component"] == "gemini" for e in db.store.error_logs)


@pytest.mark.asyncio
async def test_en_change_regenerates_unlocked_while_admin_locked_explanation_is_preserved() -> None:
    """When EN details change, unlocked guides regenerate automatically while admin-locked BN guide is preserved."""
    db = InMemoryDatabase()
    await db.ensure_owner(_6_OWNER_ID)
    await db.upsert_user(_6_OWNER_ID, "owner")
    await db.set_user_language(_6_OWNER_ID, "en")
    cache = BotCache()

    version = {"n": 1}

    def _responder(_req: dict[str, Any], _call_idx: int) -> httpx.Response:
        p = _valid_spot_s16_payload()
        if version["n"] == 2:
            p["en"]["what_is_it"] = "Updated v2: Binance Spot contest sharing 400 BNB."
            p["bn"]["what_is_it"] = "আপডেট v2: 400 BNB স্পট প্রতিযোগিতা।"
        return _6__gemini_ok_response(p)

    gemini, calls = _make_mock_gemini(_responder, db=db)
    exp_svc = EventExplanationService(db=db, gemini=gemini, cache=cache)
    svc = EventService(db=db, cache=cache, explanation_service=exp_svc)

    cand = parse_announcement_to_candidate(
        "spot-lock-s16",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    await exp_svc.flush_queued_tasks()
    assert len(calls) == 1

    # Source hash cache: calling generate_for_event again without EN changes makes ZERO Gemini calls!
    cached_res = await exp_svc.generate_for_event(ev["id"])
    assert cached_res["status"] == "cached"
    assert len(calls) == 1

    # Admin edits BN join guide -> locked ("bn.join_guide")!
    ok, _ = await svc.admin_edit_field(
        _6_OWNER_ID, ev["id"], "join_guide", "bn", "অ্যাডমিনের নিজস্ব সহজ বাংলা গাইড (লক করা)।"
    )
    assert ok
    ev_locked = await db.get_event(ev["id"])
    assert "bn.join_guide" in ev_locked["locked_fields"]

    # EN detail changes -> auto-regenerates EN ONLY, preserves admin-locked BN!
    version["n"] = 2
    ok_en_edit, _ = await svc.admin_edit_field(
        _6_OWNER_ID, ev["id"], "how_to_join", "en", "1. Tap Join Now\n2. Trade ETH/USDC or SIGN/USDT (500 USD min)."
    )
    assert ok_en_edit
    await exp_svc.flush_queued_tasks()
    assert len(calls) == 2

    det_en_after = await db.get_event_detail(ev["id"], "en")
    det_bn_after = await db.get_event_detail(ev["id"], "bn")
    assert "Updated v2" in det_en_after["extra_json"]["join_guide_text"]
    assert det_bn_after["extra_json"]["join_guide_text"] == "অ্যাডমিনের নিজস্ব সহজ বাংলা গাইড (লক করা)।"

    # Admin Join Guide view + Regenerate UI works cleanly
    ctx = FakeContext(
        FakeBot(),
        {
            "db": db,
            "cache": cache,
            "event_service": svc,
            "explanation_service": exp_svc,
            "gemini": gemini,
        },
    )
    u_view = FakeUpdate(_6_OWNER_ID)
    await admin_handlers._show_admin_join_guide_view(u_view, ctx, ev["id"])
    view_txt = u_view.effective_message.replies[-1]["text"]
    assert "🔒" in view_txt and "Updated v2" in view_txt
    view_btns = extract_button_texts(u_view.effective_message.replies[-1]["reply_markup"])
    assert "✏️ Edit BN Guide" in view_btns
    assert "✏️ Edit EN Guide" in view_btns
    assert "🔄 Regenerate Guide" in view_btns


@pytest.mark.asyncio
async def test_backfill_existing_events_and_failure_pending_retry_without_crash_or_dup_notify() -> None:
    """Existing events backfill automatically; Gemini 429 failure leaves event published, sets pending
    + retry backoff + logs error + increments pending counts, and recovers cleanly on retry."""
    db = InMemoryDatabase()
    await db.ensure_owner(_6_OWNER_ID)
    await db.upsert_user(_6_OWNER_ID, "owner")
    await db.set_user_language(_6_OWNER_ID, "en")
    await db.upsert_user(_6_USER_EN, "u_en")
    await db.set_user_language(_6_USER_EN, "en")

    bot = FakeBot()
    cache = BotCache()
    err_svc = ErrorLogService(db=db, bot=bot, owner_telegram_id=_6_OWNER_ID, secrets=())
    notifier = NotificationService(db=db, bot=bot, cache=cache, error_log=err_svc)

    # 1. Seed existing event BEFORE Gemini/explanation service was enabled (simulates backfill)
    svc_plain = EventService(db=db, notifier=notifier, cache=cache)
    cand = parse_announcement_to_candidate(
        "spot-backfill-s16",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, action = await svc_plain.ingest_candidate(cand, now_utc=NOW_REF, notify=True)
    assert action == "created"
    initial_sent_count = len(bot.sent_messages)
    assert initial_sent_count == 2  # Initial new-event broadcast to OWNER_ID + USER_EN

    # 2. First backfill fails with HTTP 429 -> event stays live, explanation marked pending with next_retry_at
    mode = {"fail_429": True}

    def _responder(_req: dict[str, Any], _n: int) -> httpx.Response:
        if mode["fail_429"]:
            return httpx.Response(
                429, json={"error": {"status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}}
            )
        return _6__gemini_ok_response(_valid_spot_s16_payload())

    gemini, calls = _make_mock_gemini(_responder, db=db, error_log=err_svc)
    exp_svc = EventExplanationService(db=db, gemini=gemini, cache=cache, error_log=err_svc)

    stats_fail = await exp_svc.process_pending_and_backfill(limit=5, now_utc=NOW_REF)
    assert stats_fail["pending"] == 1
    assert gemini.rate_limit_backoff_remaining() > 0
    assert any(e["component"] == "gemini" and e["error_type"] == "GeminiQuotaRateLimit" for e in db.store.error_logs)

    pending_counts = await exp_svc.count_pending_explanations()
    assert pending_counts["pending_bn"] == 1 and pending_counts["pending_en"] == 1

    # Immediate backfill during 429 backoff makes 0 Gemini calls!
    calls_before = len(calls)
    stats_skip = await exp_svc.process_pending_and_backfill(limit=5, now_utc=NOW_REF + timedelta(seconds=10))
    assert stats_skip["skipped_backoff"] == 1
    assert len(calls) == calls_before

    # 3. After backoff expires and Gemini recovers -> backfill succeeds, pending drops to 0, ZERO dup user notify!
    mode["fail_429"] = False
    gemini._rate_limit_backoff_until = 0.0
    stats_ok = await exp_svc.process_pending_and_backfill(limit=5, now_utc=NOW_REF + timedelta(minutes=10))
    assert stats_ok["generated"] == 1
    assert (await exp_svc.count_pending_explanations())["pending_events"] == 0
    assert len(bot.sent_messages) == initial_sent_count  # ZERO duplicate user notifications!

    # Admin Stats shows Join guides pending: BN=0 | EN=0
    ctx = FakeContext(bot, {"db": db, "cache": cache, "explanation_service": exp_svc})
    u_stats = FakeUpdate(_6_OWNER_ID)
    await admin_handlers._show_admin_stats(u_stats, ctx)
    assert "Join guides pending: BN=<b>0</b> | EN=<b>0</b>" in u_stats.effective_message.replies[-1]["text"]


# ===========================================================================
# Section 8: test_polite_gemini_log_txt.py
# ===========================================================================

import asyncio
import json
import pathlib
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.checkers.announcements import AnnouncementChecker, parse_announcement_to_candidate
from bot.checkers.http_client import FetchError, OfficialBinanceClient, parse_retry_after
from bot.checkers.leaderboard import (
    GROWTH_PAAS_SUMMARY_URL,
    LeaderboardChecker,
    fetch_growth_paas_leaderboard,
)
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.services.error_log import (
    ErrorLogService,
    ErrorSecretRedactor,
    format_error_logs_txt_report,
)
from bot.services.events import EventService
from bot.services.gemini import (
    AI_LABEL_BN,
    AI_LABEL_EN,
    GeminiAdvisor,
)
from bot.services.notify import NotificationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)
from tests.test_acceptance import NOW_REF, OWNER_ID, SEASON_16_ANNOUNCEMENT
from tests.test_leaderboard_suite import _make_growth_paas_rows
from tests.test_spot_suite import SEASON_15_SENT_ANNOUNCEMENT

BOT_ROOT = pathlib.Path(__file__).resolve().parent.parent / "bot"


# ======================================================================
# PART 1 — Polite Leaderboard Fetching & No-Evasion Static Audit
# ======================================================================
@pytest.mark.asyncio
async def test_polite_fetch_concurrency_cap_page_delay_retry_after_and_backoff() -> None:
    """Verify max concurrency <=2, jittered page delay, Retry-After header, and 429/403/202 backoff."""
    rid = 100048550
    all_rows = _make_growth_paas_rows(450, rid)
    in_flight = 0
    max_in_flight = 0
    recorded_sleeps: list[float] = []

    async def _fake_sleep(secs: float) -> None:
        recorded_sleeps.append(secs)
        await asyncio.sleep(0.005)

    async def _async_handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.01)
            body = json.loads(request.content.decode("utf-8"))
            page_idx = int(body["pageIndex"])
            start = (page_idx - 1) * 100
            return httpx.Response(
                200,
                json={
                    "code": "000000",
                    "success": True,
                    "data": {
                        "eligibleUserCount": 450,
                        "updatedTime": 1797098399000,
                        "resourceSummaryList": {
                            "total": 450,
                            "data": all_rows[start : start + 100],
                        },
                    },
                },
            )
        finally:
            in_flight -= 1

    client = OfficialBinanceClient(sleep_fn=_fake_sleep, jitter_fn=lambda a, b: (a + b) / 2)
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_async_handler), follow_redirects=False
    )
    try:
        res = await fetch_growth_paas_leaderboard(
            client,
            rid,
            concurrency=2,
            page_delay_range=(0.15, 0.35),
            sleep_fn=_fake_sleep,
            jitter_fn=lambda a, b: 0.25,
        )
    finally:
        await client.close()

    assert res is not None
    assert res.ranked_total == 450
    # Concurrency strictly capped at 2!
    assert max_in_flight <= 2
    # Delay applied for pages 2..5 (4 pages)
    assert len(recorded_sleeps) == 4
    assert all(0.15 <= s <= 0.35 for s in recorded_sleeps)

    # Verify Retry-After parsing (integer + HTTP-date) & 429/403/202 backoff
    assert parse_retry_after("120") == 120.0
    assert parse_retry_after("99999") == 900.0  # bounded cap

    calls = {"429": 0, "403": 0, "202": 0}

    def _block_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "test429" in path:
            calls["429"] += 1
            return httpx.Response(429, headers={"Retry-After": "120"})
        if "test403" in path:
            calls["403"] += 1
            return httpx.Response(403)
        calls["202"] += 1
        return httpx.Response(202, headers={"x-amzn-waf-action": "challenge"})

    c2 = OfficialBinanceClient(sleep_fn=_fake_sleep, jitter_fn=lambda a, b: 1.0)
    c2._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_block_handler), follow_redirects=False
    )
    try:
        with pytest.raises(FetchError) as exc429:
            await c2.post_json("https://www.binance.com/bapi/test429", {"a": 1}, raise_on_error=True)
        assert exc429.value.status_code == 429
        assert exc429.value.retry_after == 120.0
        # Large Retry-After (>5s) did NOT inline-retry (no retry storm!)
        assert calls["429"] == 1
        assert c2.backoff_remaining("https://www.binance.com/bapi/test429") >= 115.0

        with pytest.raises(FetchError) as exc403:
            await c2.post_json("https://www.binance.com/bapi/test403", {"a": 1}, raise_on_error=True)
        assert exc403.value.status_code == 403
        assert calls["403"] == 1
        assert c2.backoff_remaining("https://www.binance.com/bapi/test403") >= 55.0

        st202 = await c2.get_text_with_status("https://www.binance.com/en/test202", raise_on_error=True)
        assert st202 == (202, "")
        assert calls["202"] == 1
        assert c2.backoff_remaining("https://www.binance.com/en/test202") >= 55.0
    finally:
        await c2.close()


@pytest.mark.asyncio
async def test_polite_cache_first_manual_cooldown_global_lock_and_unchanged_no_rewrite() -> None:
    """User tap = zero HTTP; manual Update Leaderboard respects cooldown; global lock serializes S15+S16; unchanged hash = no DB rewrite."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(7701, "public_user")
    await db.set_user_language(7701, "en")

    cache = BotCache()
    bot = FakeBot()
    notifier = NotificationService(bot=bot, db=db)
    svc = EventService(db=db, cache=cache)

    c15 = parse_announcement_to_candidate(
        "s15-polite",
        "Spot Trading Tournament Season 15: Trade to Share Up to 8,000,000 SENT Token Vouchers",
        SEASON_15_SENT_ANNOUNCEMENT,
    )
    c16 = parse_announcement_to_candidate(
        "s16-polite",
        "Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
        SEASON_16_ANNOUNCEMENT,
    )
    ev15, _ = await svc.ingest_candidate(c15, now_utc=NOW_REF, notify=False)
    ev16, _ = await svc.ingest_candidate(c16, now_utc=NOW_REF, notify=False)
    await db.update_event_fields(ev15["id"], {"status": "running"})
    await db.update_event_fields(ev16["id"], {"status": "running"})
    await svc.admin_edit_field(OWNER_ID, ev15["id"], "leaderboard_resource_id", None, "100048550")
    await svc.admin_edit_field(OWNER_ID, ev16["id"], "leaderboard_resource_id", None, "100048970")
    ev15 = await db.get_event(ev15["id"])
    ev16 = await db.get_event(ev16["id"])

    http_calls = 0
    active_rids: set[int] = set()
    concurrent_rids_detected = False

    async def _serialized_handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls, concurrent_rids_detected
        http_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        rid = int(body["resourceId"])
        if active_rids and rid not in active_rids:
            concurrent_rids_detected = True
        active_rids.add(rid)
        try:
            await asyncio.sleep(0.01)
            rows = _make_growth_paas_rows(120, rid)
            start = (int(body["pageIndex"]) - 1) * 100
            return httpx.Response(
                200,
                json={
                    "code": "000000",
                    "success": True,
                    "data": {
                        "eligibleUserCount": 120,
                        "updatedTime": 1797098399000,
                        "resourceSummaryList": {"total": 120, "data": rows[start : start + 100]},
                    },
                },
            )
        finally:
            active_rids.discard(rid)

    client = OfficialBinanceClient()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_serialized_handler), follow_redirects=False
    )
    try:
        lb = LeaderboardChecker(
            client,
            db,
            notifier=notifier,
            cache=cache,
            manual_cooldown_seconds=60.0,
            page_delay_range=(0.0, 0.0),
        )

        # 1. Global lock: running S15 + S16 concurrently via gather NEVER bursts both resourceIds simultaneously!
        r15, r16 = await asyncio.gather(lb.check_event(ev15), lb.check_event(ev16))
        assert r15 is True and r16 is True
        assert concurrent_rids_detected is False
        snaps_before = len(db.store.leaderboard_snapshots)
        notifs_before = len(bot.sent_messages)

        # 2. Unchanged hash -> NO DB rewrite, NO notification!
        assert await lb.check_event(ev15) is False
        assert len(db.store.leaderboard_snapshots) == snaps_before
        assert len(bot.sent_messages) == notifs_before

        # 3. User tapping Spot detail AND user tapping Refresh -> ZERO leaderboard HTTP calls!
        calls_before_user = http_calls
        ctx = FakeContext(
            bot,
            {"db": db, "cache": cache, "checkers": {"leaderboard": lb}, "owner_id": OWNER_ID},
        )
        await browse_handlers.show_event_detail(FakeUpdate(7701, text="open"), ctx, ev15["id"], is_refresh=False)
        await browse_handlers.show_event_detail(FakeUpdate(7701, text="refresh"), ctx, ev15["id"], is_refresh=True)
        assert http_calls == calls_before_user

        # 4. Admin manual Update Leaderboard respects cooldown (2nd tap = ZERO HTTP!)
        res1 = await lb.manual_update_event(ev15)
        assert res1["status"] == "unchanged"
        calls_after_first_manual = http_calls
        res2 = await lb.manual_update_event(ev15)
        assert res2["status"] == "cooldown"
        assert res2["remaining_seconds"] > 0
        assert http_calls == calls_after_first_manual
    finally:
        await client.close()


def test_static_no_evasion_no_proxy_rotation_no_waf_bypass_no_fingerprint_spoofing() -> None:
    """Static codebase audit: forbid proxy rotation, CAPTCHA/WAF bypass, and browser fingerprint spoofing."""
    forbidden_patterns = (
        r"\bcloudscraper\b",
        r"\bundected_chromedriver\b",
        r"\bplaywright_stealth\b",
        r"\b2captcha\b",
        r"\banticaptcha\b",
        r"\baws-waf-token\b",
        r"\brotate_prox",
        r"Sec-CH-UA",
        r"Sec-Fetch-Mode",
        r"Mozilla/5\.0 \(Windows NT",
        r"proxies\s*=",
    )
    for py_file in BOT_ROOT.rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        for pat in forbidden_patterns:
            assert not re.search(pat, src, re.IGNORECASE), (
                f"Forbidden evasion/spoofing pattern '{pat}' found in {py_file}"
            )

    http_src = (BOT_ROOT / "checkers" / "http_client.py").read_text(encoding="utf-8")
    assert "Accept-Encoding" in http_src and "gzip" in http_src
    assert "Retry-After" in http_src


# ======================================================================
# PART 2 — Guarded Gemini Advisor (Mocked)
# ======================================================================
@pytest.mark.asyncio
async def test_gemini_disabled_by_default_and_failure_never_blocks_publishing() -> None:
    """Gemini is OFF when key is empty; even when enabled and failing (500), deterministic publishing succeeds."""
    off_advisor = GeminiAdvisor(api_key="")
    assert off_advisor.enabled is False
    assert await off_advisor.classify_ambiguous_announcement("Title", "Body") is None
    await off_advisor.close()

    # Enabled but returning HTTP 500 -> never blocks deterministic announcement ingestion!
    def _fail_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="upstream error")

    fail_http = httpx.AsyncClient(transport=httpx.MockTransport(_fail_500))
    broken_gemini = GeminiAdvisor(api_key="AIzaFakeGeminiTestKey123456789012", http_client=fail_http)

    db = InMemoryDatabase()
    svc = EventService(db=db)
    cand = parse_announcement_to_candidate(
        "s16-det-ok",
        "Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, action = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert action == "created" and ev is not None

    checker = AnnouncementChecker(http_client=None, event_service=svc, db=db, gemini=broken_gemini)
    ev_ambig, status = await checker.try_gemini_ambiguous_draft(
        "ambig-500", "Special Yield Campaign", "Participate for rewards"
    )
    assert ev_ambig is None and status == "none"
    await fail_http.aclose()


@pytest.mark.asyncio
async def test_gemini_classification_draft_source_verification_bn_draft_and_redaction() -> None:
    """Verify: needs_review only, unverified numbers discarded, BN draft labelled, secrets redacted before send."""
    fake_secret_token = "999888777:AAHVerySecretBotToken999888777"
    fake_db_pass = "SupaSecretPass42!"
    fake_gemini_key = "AIzaSyFakeGeminiKeyForTest1234567890"
    fake_owner_id = 777666555
    redactor = ErrorSecretRedactor(
        [fake_secret_token, fake_db_pass, fake_gemini_key],
        owner_telegram_id=fake_owner_id,
    )

    outbound_requests: list[dict[str, Any]] = []

    def _mock_gemini(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-goog-api-key") == fake_gemini_key
        assert fake_gemini_key not in str(request.url)  # NEVER in URL!
        payload = json.loads(request.content.decode("utf-8"))
        user_txt = payload["contents"][0]["parts"][0]["text"]
        outbound_requests.append({"url": str(request.url), "text": user_txt})

        if "classify official Binance announcements" in payload["systemInstruction"]["parts"][0]["text"]:
            out = {
                "event_type": "defi",
                "confidence": 0.88,
                "reason": "Mentions Web3 vault subscription for yield",
            }
        elif "Extract ONLY facts" in payload["systemInstruction"]["parts"][0]["text"]:
            # Mix REAL source facts with HALLUCINATED numbers/date/pair -> hallucinated MUST be discarded!
            out = {
                "title": "Binance Web3 Vault Campaign",
                "period_start_utc": "2026-12-10 00:00",  # real
                "period_end_utc": "2099-01-01 00:00",  # hallucinated -> DISCARD!
                "pairs": ["ETH/USDC", "FAKE/USDT"],  # FAKE/USDT hallucinated -> DISCARD!
                "prize_pool_text": "999,999 BNB",  # hallucinated number -> DISCARD!
                "min_volume": "500 USD",  # real -> KEEP!
            }
        elif "Translate the Binance event" in payload["systemInstruction"]["parts"][0]["text"]:
            out = {
                "title_bn": "স্পট ট্রেডিং টুর্নামেন্ট সিজন 16: 400 BNB পুল",  # numbers match -> KEEP
                "short_title_bn": "স্পট টুর্নামেন্ট 999",  # hallucinated 999 -> DISCARD!
                "how_to_join_bn": "১. ইভেন্ট পেজে যোগ দিন এবং 500 USD ট্রেড করুন।",
            }
        else:
            out = {
                "summary_bn": "বাইন্যান্স সার্ভার সাময়িকভাবে রেট লিমিট করেছে।",
                "likely_cause_bn": "অতিরিক্ত অনুরোধের কারণে 429 এসেছে।",
                "suggested_check_bn": "কিছুক্ষণ পর আবার লিডারবোর্ড আপডেট করুন।",
            }
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(out)}]}}]},
        )

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_gemini))
    db = InMemoryDatabase()
    svc = EventService(db=db)
    advisor = GeminiAdvisor(
        api_key=fake_gemini_key,
        redactor=redactor,
        db=db,
        http_client=mock_client,
    )
    checker = AnnouncementChecker(http_client=None, event_service=svc, db=db, gemini=advisor)

    # 1. Ambiguous announcement -> routed STRICTLY to needs_review (NEVER auto-published!)
    source_body = (
        "Subscribe during 2026-12-10 00:00 UTC on ETH/USDC with minimum 500 USD. "
        f"Leaked debug: {fake_secret_token} password={fake_db_pass} owner={fake_owner_id} test@example.com"
    )
    ev, status = await checker.try_gemini_ambiguous_draft(
        "ambig-001", "Binance Web3 Vault Campaign", source_body
    )
    assert status == "needs_review"
    assert ev is not None
    assert ev["needs_review"] is True
    assert AI_LABEL_EN in ev["review_reason"]
    assert AI_LABEL_BN in ev["review_reason"]
    # Verify secrets/PII were redacted BEFORE sending to Gemini!
    for req in outbound_requests:
        for secret in (fake_secret_token, fake_db_pass, fake_gemini_key, str(fake_owner_id), "test@example.com"):
            assert secret not in req["text"]

    # Verify hallucinated values were DISCARDED and real values KEPT
    det_en = await db.get_event_detail(ev["id"], "en")
    ai_meta = det_en["extra_json"]["ai_suggestion"]
    assert det_en["extra_json"]["pairs"] == ["ETH/USDC"]
    assert "FAKE/USDT" not in det_en["extra_json"]["pairs"]
    assert det_en["extra_json"]["min_volume"] == "500 USD"
    assert ev["prize_pool_text"] != "999,999 BNB"
    assert any("period_end_utc" in d for d in ai_meta["discarded_unverified"])
    assert any("prize_pool_text" in d for d in ai_meta["discarded_unverified"])
    assert any("FAKE/USDT" in d for d in ai_meta["discarded_unverified"])

    # 2. Bengali translation draft: labelled + discards altered numbers
    bn_draft = await advisor.draft_bengali_translation(
        {
            "title": "Spot Trading Tournament Season 16: 400 BNB Pool",
            "short_title": "Spot Tournament S16",
            "how_to_join": "1. Join on event page and trade 500 USD.",
        },
        admin_id=OWNER_ID,
    )
    assert bn_draft is not None
    assert bn_draft.label_bn == AI_LABEL_BN
    assert bn_draft.title_bn is not None and "400 BNB" in bn_draft.title_bn
    assert bn_draft.short_title_bn is None  # hallucinated 999 discarded!
    assert "short_title_bn:number_mismatch" in bn_draft.discarded_unverified

    # 3. Admin Bengali error explanation (redacts secrets before send!)
    exp = await advisor.explain_error_log_bn(
        {
            "log_id": "ERR-20261212-0001",
            "severity": "ERROR",
            "component": "leaderboard",
            "error_type": "FetchError",
            "error_message": f"HTTP 429 with {fake_secret_token} owner {fake_owner_id}",
            "bot_action": "backed off",
        },
        admin_id=OWNER_ID,
    )
    assert exp is not None
    assert exp.label_bn == AI_LABEL_BN
    assert "429" in exp.likely_cause_bn
    assert fake_secret_token not in outbound_requests[-1]["text"]
    assert str(fake_owner_id) not in outbound_requests[-1]["text"]

    # Audit logged!
    actions = {a["action"] for a in db.store.audit_log}
    assert {"gemini_classify_draft", "gemini_field_draft", "gemini_bn_draft", "gemini_explain_error_bn"}.issubset(actions)
    await mock_client.aclose()


# ======================================================================
# PART 3 — Downloadable Error Logs .txt File
# ======================================================================
@pytest.mark.asyncio
async def test_error_logs_txt_download_auth_filename_format_order_cap_redaction_and_audit() -> None:
    """Admin/Owner download .txt; public blocked; filename/order/cap/header/redaction/audit verified."""
    fake_bot_token = "555444333:AAHSuperSecretDownloadToken999999"
    fake_db_pass = "UltraSecretPostgresPass88!"
    fake_db_url = f"postgresql://postgres.projref:{fake_db_pass}@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
    fake_rpc_key = "ALCHEMYKEYSECRET1122334455"
    fake_gemini_key = "AIzaSyDownloadTestGeminiSecretKey99"
    owner_id = 888777666
    admin_id = 8105
    public_id = 8106

    db = InMemoryDatabase()
    await db.ensure_owner(owner_id)
    await db.upsert_user(owner_id, "owner")
    await db.set_user_language(owner_id, "bn")
    await db.upsert_user(admin_id, "admin1")
    await db.set_user_language(admin_id, "en")
    await db.add_admin(owner_id, admin_id, "admin1")
    await db.upsert_user(public_id, "public1")
    await db.set_user_language(public_id, "en")

    bot = FakeBot()
    err_svc = ErrorLogService(
        db=db,
        bot=bot,
        owner_telegram_id=owner_id,
        secrets=[fake_bot_token, fake_db_url, fake_db_pass, fake_rpc_key, fake_gemini_key],
    )
    await db.record_checker_run("leaderboard", False, f"HTTP 429 key={fake_gemini_key}")
    await db.record_checker_run("announcements", True)

    base_dt = datetime(2026, 12, 12, 18, 0, 0, tzinfo=timezone.utc)
    # Create 55 distinct errors (oldest -> newest) with secrets injected into messages
    for i in range(55):
        await err_svc.log(
            severity="CRITICAL" if i == 54 else "ERROR",
            component="leaderboard" if i % 2 == 0 else "db",
            error_type=f"ErrKind{i}",
            message=(
                f"Failure #{i} token={fake_bot_token} db={fake_db_url} "
                f"rpc=/v2/{fake_rpc_key} gemini={fake_gemini_key} owner={owner_id}"
            ),
            bot_action="kept last good snapshot",
            retry_count=1,
            now_utc=base_dt + timedelta(minutes=i),
        )

    # 1. Direct formatter check: newest first, truncation header, filename Dhaka format, full redaction
    all_entries, total_db = await db.list_error_logs(filter_key="all", limit=200, offset=0)
    summary = await db.get_error_logs_summary()
    fname, raw_bytes, count, truncated = format_error_logs_txt_report(
        all_entries,
        summary=summary,
        total_in_db=total_db,
        max_entries=50,
        redactor=err_svc.redactor,
        now_utc=datetime(2026, 12, 12, 19, 30, 0, tzinfo=timezone.utc),
    )
    # 19:30 UTC == 01:30 Dhaka on 2026-12-13!
    assert fname == "binance-bot-error-logs-20261213-0130-Dhaka.txt"
    assert count == 50
    assert truncated is True
    txt = raw_bytes.decode("utf-8")
    assert "BINANCE EVENTS BOT — ERROR LOGS REPORT" in txt
    assert "Total errors in file: 50 (Total in DB: 55)" in txt
    assert "Truncated to the newest 50 error(s)" in txt
    assert "Checker status summary:" in txt
    assert "leaderboard:" in txt
    assert "--- BOT ERROR REPORT ---" in txt
    assert "--- END ---" in txt
    # Newest first: ErrKind54 MUST appear BEFORE ErrKind53 and ErrKind5!
    assert (
        txt.index("Error type: ErrKind54\n")
        < txt.index("Error type: ErrKind53\n")
        < txt.index("Error type: ErrKind5\n")
    )
    # Zero secrets leaked (including OWNER_TELEGRAM_ID and GEMINI_API_KEY!)
    for secret in (fake_bot_token, fake_db_pass, fake_rpc_key, fake_gemini_key, str(owner_id)):
        assert secret not in txt

    # Reset per-admin download cooldown table for clean handler test
    admin_handlers._ERROR_TXT_LAST_DOWNLOAD.clear()

    ctx = FakeContext(
        bot,
        {
            "db": db,
            "error_log": err_svc,
            "owner_id": owner_id,
            "error_txt_download_cooldown": 10.0,
        },
    )

    # 2. Public user CANNOT download .txt (zero documents sent!)
    upd_pub = FakeUpdate(public_id, text="📄 Download Error Logs (.txt)")
    await admin_handlers._download_error_logs_txt(upd_pub, ctx, limit=200)
    assert len(bot.sent_documents) == 0

    # 3. Appointed admin (EN) downloads Last 50 via Reply Keyboard -> sent ONLY to admin_id
    await admin_handlers.admin_command(FakeUpdate(admin_id, text="/admin"), ctx)
    r_adm = await tap_button(admin_id, "🧾 Error Logs", ctx)
    adm_btns = extract_button_texts(r_adm["reply_markup"])
    assert "📄 Download Error Logs (.txt)" in adm_btns
    assert "📄 Download Last 50 (.txt)" in adm_btns
    await tap_button(admin_id, "📄 Download Last 50 (.txt)", ctx)

    assert len(bot.sent_documents) == 1
    doc = bot.sent_documents[0]
    assert doc["chat_id"] == admin_id
    assert re.fullmatch(r"binance-bot-error-logs-\d{8}-\d{4}-Dhaka\.txt", doc["filename"])
    for secret in (fake_bot_token, fake_db_pass, fake_rpc_key, fake_gemini_key, str(owner_id)):
        assert secret not in doc["text"]
    assert any(
        a["action"] == "download_error_logs_txt" and a["admin_id"] == admin_id
        for a in db.store.audit_log
    )

    # 4. Immediate second download by same admin hits rate limit (no 2nd doc!)
    await tap_button(admin_id, "📄 Download Error Logs (.txt)", ctx)
    assert len(bot.sent_documents) == 1

    # 5. Owner (BN) sees Bengali button and downloads all 55 errors -> sent ONLY to owner_id
    await admin_handlers.admin_command(FakeUpdate(owner_id, text="/admin"), ctx)
    r_own = await tap_button(owner_id, "🧾 এরর লগ", ctx)
    own_btns = extract_button_texts(r_own["reply_markup"])
    assert "📄 এরর লগ ডাউনলোড (.txt)" in own_btns
    await tap_button(owner_id, "📄 এরর লগ ডাউনলোড (.txt)", ctx)
    assert len(bot.sent_documents) == 2
    assert bot.sent_documents[1]["chat_id"] == owner_id
    assert "Total errors in file: 55 (Total in DB: 55)" in bot.sent_documents[1]["text"]


@pytest.mark.asyncio
async def test_http_transient_timeout_retries_once_4xx_never_retries_and_negative_cache_rests() -> None:
    """Timeout retries once politely; 400/404 never retries; negative cache blocks hammering failing source."""
    counts = {"timeout": 0, "bad400": 0, "err500": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "timeout-once" in path:
            counts["timeout"] += 1
            if counts["timeout"] == 1:
                raise httpx.ReadTimeout("simulated transient timeout")
            return httpx.Response(200, json={"ok": True})
        if "bad-400" in path:
            counts["bad400"] += 1
            return httpx.Response(400, json={"code": "000002", "message": "illegal parameter"})
        counts["err500"] += 1
        return httpx.Response(500, text="server error")

    async def _fast_sleep(_: float) -> None:
        return None

    client = OfficialBinanceClient(max_retries=1, negative_ttl=30.0, sleep_fn=_fast_sleep)
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), follow_redirects=False
    )
    try:
        # 1. Transient timeout retries once and succeeds!
        res = await client.get_json("https://www.binance.com/bapi/timeout-once", raise_on_error=True)
        assert res == {"ok": True}
        assert counts["timeout"] == 2

        # 2. 400 validation error NEVER retries!
        with pytest.raises(FetchError):
            await client.get_json("https://www.binance.com/bapi/bad-400", raise_on_error=True)
        assert counts["bad400"] == 1
        assert client.negative_cache_remaining("https://www.binance.com/bapi/bad-400") > 0

        # 3. Subsequent call hits negative cache (zero upstream hit!)
        with pytest.raises(FetchError, match="negative cache"):
            await client.get_json("https://www.binance.com/bapi/bad-400", raise_on_error=True)
        assert counts["bad400"] == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_update_leaderboard_button_progress_rich_bn_en_summary_and_public_blocked() -> None:
    """Admin/Owner Update Leaderboard shows progress + rich BN/EN summary (ranked/after1000/per1000/pages/duration); public blocked."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(7801, "public_user")
    await db.set_user_language(7801, "en")

    cache = BotCache()
    bot = FakeBot()
    notifier = NotificationService(bot=bot, db=db)
    svc = EventService(db=db, cache=cache)

    cand = parse_announcement_to_candidate(
        "s15-btn-test",
        "Spot Trading Tournament Season 15: Trade to Share Up to 8,000,000 SENT Token Vouchers",
        SEASON_15_SENT_ANNOUNCEMENT,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    await db.update_event_fields(ev["id"], {"status": "running"})
    await svc.admin_edit_field(OWNER_ID, ev["id"], "leaderboard_resource_id", None, "100048550")
    ev = await db.get_event(ev["id"])

    all_rows = _make_growth_paas_rows(1150, 100048550, after_1000_vol=Decimal("520.00"))
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content.decode("utf-8"))
        start = (int(body["pageIndex"]) - 1) * 100
        return httpx.Response(
            200,
            json={
                "code": "000000",
                "success": True,
                "data": {
                    "eligibleUserCount": 1150,
                    "updatedTime": 1797098399000,
                    "resourceSummaryList": {"total": 1150, "data": all_rows[start : start + 100]},
                },
            },
        )

    client = OfficialBinanceClient()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), follow_redirects=False
    )
    try:
        lb = LeaderboardChecker(
            client,
            db,
            notifier=notifier,
            cache=cache,
            manual_cooldown_seconds=60.0,
            page_delay_range=(0.0, 0.0),
        )
        ctx = FakeContext(
            bot,
            {"db": db, "cache": cache, "checkers": {"leaderboard": lb}, "owner_id": OWNER_ID},
        )

        # 1. Public user CANNOT trigger Update Leaderboard (zero HTTP calls!)
        upd_pub = FakeUpdate(7801, text="🔄 Update Leaderboard")
        await admin_handlers._admin_update_leaderboard(upd_pub, ctx, ev["id"])
        assert calls == 0
        assert any("Binance Events Tracker" in r["text"] for r in upd_pub.effective_message.replies)

        # 2. Owner triggers Update Leaderboard (EN) -> progress message + rich summary + users notified
        upd_own = FakeUpdate(OWNER_ID, text="🔄 Update Leaderboard")
        await admin_handlers._admin_update_leaderboard(upd_own, ctx, ev["id"])
        assert calls == 12
        replies = [r["text"] for r in upd_own.effective_message.replies]
        assert any("Updating leaderboard from Binance" in txt for txt in replies)
        summary_msg = replies[-1]
        assert "Leaderboard Updated" in summary_msg
        assert "150 users (1,150 ranked participants)" in summary_msg
        assert "$78,000" in summary_msg
        assert "SENT (cap 2,000)" in summary_msg
        assert "2026-12-12 17:59 UTC / 23:59 Dhaka" in summary_msg
        assert "Pages: <b>12</b>" in summary_msg
        assert "Duration:" in summary_msg
        assert len(bot.sent_messages) >= 1  # public user notified on hash change

        # 3. Second immediate tap hits cooldown (zero HTTP calls!)
        calls_before_cd = calls
        await db.set_user_language(OWNER_ID, "bn")
        upd_cd = FakeUpdate(OWNER_ID, text="🔄 লিডারবোর্ড আপডেট")
        await admin_handlers._admin_update_leaderboard(upd_cd, ctx, ev["id"])
        assert calls == calls_before_cd
        assert any("সেকেন্ড অপেক্ষা করুন" in r["text"] for r in upd_cd.effective_message.replies)
    finally:
        await client.close()


# ===========================================================================
# Section 11: v2.1.3 Job 1B Widened Free Fallback Chain, Cross-Check & All Reward USDT Surfaces
# ===========================================================================


@pytest.mark.asyncio
async def test_v213_v2_v3_extended_source_chain_resting_skip_and_cross_check_outlier() -> None:
    """V2/V3: Resting GCP skipped at 0 calls; every extended CEX/DEX source succeeds on fallback; bad/outlier rejected."""
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    src_calls: list[str] = []
    mode: dict[str, Any] = {"ok": "mexc", "xdp_liq": 500000, "outlier_bad": False}

    def _mock_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        src_calls.append(u)
        if "api.binance.com" in u or "okx.com" in u or "bybit.com" in u:
            return httpx.Response(429, headers={"Retry-After": "120"}, json={})
        if "kraken.com" in u:
            return httpx.Response(503, json={})
        if "coinbase.com" in u:
            return httpx.Response(200, json={"data": {"amount": "not_a_number"}})
        if "fapi.binance.com" in u:
            return httpx.Response(418, headers={"Retry-After": "120"}, json={})
        if "api.mexc.com" in u:
            if mode["ok"] == "mexc":
                return httpx.Response(200, json={"symbol": "FOOUSDT", "price": "2.50"})
            if mode["ok"] == "outlier_check":
                return httpx.Response(200, json={"symbol": "XDPUSDT", "price": "999.00" if mode["outlier_bad"] else "0.0105"})
            return httpx.Response(400, json={"code": -1121})
        if "gateio.ws" in u:
            if mode["ok"] == "gateio":
                return httpx.Response(200, json=[{"currency_pair": "FOO_USDT", "last": "2.52"}])
            return httpx.Response(400, json={"label": "INVALID_CURRENCY"})
        if "kucoin.com" in u:
            if mode["ok"] == "kucoin":
                return httpx.Response(200, json={"code": "200000", "data": {"price": "2.53"}})
            return httpx.Response(200, json={"code": "200000", "data": None})
        if "bitget.com" in u:
            if mode["ok"] == "bitget":
                return httpx.Response(200, json={"code": "00000", "data": [{"symbol": "FOOUSDT", "lastPr": "2.54"}]})
            return httpx.Response(400, json={"code": "40034"})
        if "bingx.com" in u:
            if mode["ok"] == "bingx":
                return httpx.Response(200, json={"code": 0, "data": [{"symbol": "FOO_USDT", "trades": [{"price": "2.55"}]}]})
            return httpx.Response(200, json={"code": 100204})
        if "huobi.pro" in u:
            if mode["ok"] == "htx":
                return httpx.Response(200, json={"status": "ok", "tick": {"close": 2.56}})
            return httpx.Response(200, json={"status": "error"})
        if "gemini.com" in u:
            if mode["ok"] == "gemini":
                return httpx.Response(200, json={"bid": "2.57", "ask": "2.59", "last": "2.58"})
            return httpx.Response(404, json={"result": "error"})
        if "dexscreener.com" in u:
            return httpx.Response(
                200,
                json={
                    "pairs": [
                        {
                            "chainId": "base",
                            "baseToken": {"address": "0xabc123", "symbol": "XDP"},
                            "priceUsd": "0.01052",
                            "liquidity": {"usd": mode["xdp_liq"]},
                        }
                    ]
                },
            )
        if "geckoterminal.com" in u:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "attributes": {
                            "symbol": "XDP",
                            "price_usd": "0.01050",
                            "total_reserve_in_usd": "367468",
                        }
                    }
                },
            )
        return httpx.Response(404, json={})

    class _OfflineBinanceStub:
        async def get_json(self, _url: str, **_kw: Any) -> Any:
            return type("_R", (), {"ok": False, "status_code": 418, "error_class": "rate_limited", "retry_after": 3600.0, "data": None})()

    async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler)) as cl:
        ps = TokenPriceService(http_client=_OfflineBinanceStub(), public_http_client=cl, coingecko_http_client=cl)
        ps._source_blocked_until["binance_gcp"] = now + timedelta(minutes=30)
        q_mexc = await ps.resolve_reward_quote("FOO", surface="spot_card", timeout_seconds=0.8, now_utc=now)
        assert q_mexc is not None and q_mexc.source == "mexc" and q_mexc.price_usdt == Decimal("2.50")
        assert not any("api.binance.com" in u for u in src_calls)

        for expected_src, expected_p in (
            ("gateio", "2.52"),
            ("kucoin", "2.53"),
            ("bitget", "2.54"),
            ("bingx", "2.55"),
            ("htx", "2.56"),
            ("gemini", "2.58"),
        ):
            ps_step = TokenPriceService(http_client=_OfflineBinanceStub(), public_http_client=cl, coingecko_http_client=cl)
            ps_step._source_blocked_until["binance_gcp"] = now + timedelta(minutes=30)
            mode["ok"] = expected_src
            q = await ps_step.resolve_reward_quote("FOO", surface="test_step", timeout_seconds=0.8, now_utc=now)
            assert q is not None and q.source == expected_src
            assert q.price_usdt == Decimal(expected_p)

        ps_dex = TokenPriceService(http_client=_OfflineBinanceStub(), public_http_client=cl, coingecko_http_client=cl)
        ps_dex._source_blocked_until["binance_gcp"] = now + timedelta(minutes=30)
        mode["ok"] = "none"
        mode["xdp_liq"] = 5000  # below $10,000 floor -> DexScreener skipped -> GeckoTerminal succeeds!
        q_gt = await ps_dex.resolve_reward_quote(
            "XDP", contract_address="0xabc123", chain_id="8453", surface="alpha_dex", now_utc=now
        )
        assert q_gt is not None and q_gt.source == "geckoterminal" and q_gt.price_usdt == Decimal("0.01050")

        # Cross-check outlier rejection:
        # 1) Contract-exact token ignores symbol-only MEXC $999 impostor cleanly via DexScreener
        ps_cc = TokenPriceService(http_client=_OfflineBinanceStub(), public_http_client=cl, coingecko_http_client=cl)
        ps_cc._source_blocked_until["binance_gcp"] = now + timedelta(minutes=30)
        mode["ok"] = "outlier_check"
        mode["outlier_bad"] = True
        mode["xdp_liq"] = 500000
        q_clean = await ps_cc.resolve_reward_quote(
            "XDP", contract_address="0xabc123", chain_id="8453", surface="cross_check", now_utc=now
        )
        assert q_clean is not None and q_clean.source in ("dexscreener", "geckoterminal")
        assert q_clean.price_usdt < Decimal("1")

        # 2) Even without contract_address, an established reference rejects a >50% outlier CEX quote
        ps_ref = TokenPriceService(http_client=_OfflineBinanceStub(), public_http_client=cl, coingecko_http_client=cl)
        ps_ref._source_blocked_until["binance_gcp"] = now + timedelta(minutes=30)
        ps_ref._reference_prices["XDP"] = Decimal("0.0105")
        q_rej = await ps_ref.resolve_reward_quote("XDP", surface="ref_guard", now_utc=now)
        assert q_rej is None
        assert ps_ref._source_last_status.get("mexc") == "error_outlier"
        assert ps_ref._source_last_error_class.get("mexc") == "cross_check_outlier"


@pytest.mark.asyncio
async def test_v213_v1_v4_v5_all_reward_surfaces_and_explicit_unavailable_retry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """V1/V4/V5 + AUDIT-06: All reward surfaces show approx USD or explicit BN/EN unavailable line + Admin Source Health."""
    from bot.handlers import tools_alerts_details as tad
    from bot.services.calculator import (
        SpotCalculationResult,
        SpotCalculatorContext,
        render_spot_calculator_result,
    )

    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    calls_count = {"n": 0, "fail_all": False}

    def _handler(req: httpx.Request) -> httpx.Response:
        calls_count["n"] += 1
        if calls_count["fail_all"]:
            return httpx.Response(503, json={})
        if "api.mexc.com" in str(req.url) and "STRN" in str(req.url):
            return httpx.Response(200, json={"symbol": "STRNUSDT", "price": "0.10"})
        return httpx.Response(404, json={})

    class _OfflineBinanceStub2:
        async def get_json(self, _url: str, **_kw: Any) -> Any:
            return type("_R", (), {"ok": False, "status_code": 503, "error_class": "upstream_5xx", "retry_after": None, "data": None})()

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as cl:
        ps = TokenPriceService(http_client=_OfflineBinanceStub2(), public_http_client=cl, coingecko_http_client=cl)
        q_strn = await ps.resolve_reward_quote("STRN", surface="unit", now_utc=now)
        assert q_strn is not None and q_strn.price_usdt == Decimal("0.10")
        before_cache_calls = calls_count["n"]
        q_cached = await ps.resolve_reward_quote("STRN", surface="unit_2", now_utc=now + timedelta(seconds=10))
        assert q_cached is not None and calls_count["n"] == before_cache_calls

        base_ev = {
            "id": "e1",
            "status": "running",
            "start_at": now - timedelta(hours=1),
            "end_at": now + timedelta(days=3),
            "official_url": "https://www.binance.com/en/support/announcement/detail/strn-test",
            "prize_pool_text": "1,000,000 STRN",
            "prize_pool_amount": Decimal("1000000"),
            "prize_token": "STRN",
        }
        at_txt = render_event_detail(
            {**base_ev, "event_type": "alpha_trading"},
            {"title": "STRN Comp", "extra_json": {"token": "STRN", "pool_per_round": "1,000,000 STRN", "per_winner_reward": "500 STRN", "winners_count": 2000}},
            "en",
            price_quote=q_strn,
            now_utc=now,
            show_price_unavailable=True,
        )
        assert "1,000,000 STRN · 500 STRN each ≈ $50.00" in at_txt
        at_pool_only = render_event_detail(
            {**base_ev, "event_type": "alpha_trading"},
            {"title": "STRN Comp PoolOnly", "extra_json": {"token": "STRN", "pool_per_round": "1,000,000 STRN"}},
            "en",
            price_quote=q_strn,
            now_utc=now,
            show_price_unavailable=True,
        )
        assert "1,000,000 STRN ≈ $100,000.00" in at_pool_only

        ap_txt = render_event_detail(
            {**base_ev, "event_type": "alpha_points"},
            {"title": "STRN Airdrop", "extra_json": {"token": "STRN", "threshold": 240, "cost_points": 15, "allocation": "200 STRN"}},
            "bn",
            price_quote=q_strn,
            now_utc=now,
            show_price_unavailable=True,
        )
        assert "200 STRN ≈ $20" in ap_txt

        defi_txt = render_event_detail(
            {**base_ev, "event_type": "defi"},
            {"title": "Plume Vault", "extra_json": {"protocol": "Plume", "deposit_token": "USDC", "min_deposit": "100 USDC", "lock_period": "7d"}},
            "en",
            price_quote=q_strn,
            now_utc=now,
            show_price_unavailable=True,
        )
        assert "1,000,000 STRN ≈ $100,000.00" in defi_txt

        usdt_ev = {**base_ev, "event_type": "defi", "prize_pool_text": "50,000 USDT", "prize_pool_amount": Decimal("50000"), "prize_token": "USDT"}
        usdt_txt = render_event_detail(
            usdt_ev,
            {"title": "USDT Vault", "extra_json": {"protocol": "Vault", "deposit_token": "USDT"}},
            "en",
            price_quote=None,
            now_utc=now,
            show_price_unavailable=True,
        )
        assert "50,000 USDT" in usdt_txt and "unavailable" not in usdt_txt and "USDT ≈ $" not in usdt_txt

        ps_down = TokenPriceService(http_client=_OfflineBinanceStub2(), public_http_client=cl, coingecko_http_client=cl)
        calls_count["fail_all"] = True
        with caplog.at_level("WARNING"):
            q_miss = await ps_down.resolve_reward_quote("STRN", surface="lb_notif", timeout_seconds=0.8, now_utc=now)
        assert q_miss is None
        assert any("Reward USDT valuation unavailable" in rec.message and "STRN" in rec.message for rec in caplog.records)

        calc_ctx = SpotCalculatorContext(
            token="STRN",
            proportional_pool=Decimal("100000"),
            after_1000_total_volume=Decimal("50000"),
            rate_per_1000=Decimal("2000"),
            cap_per_user=Decimal("500"),
            min_volume_usd=Decimal("500"),
            after_1000_count=100,
            leaderboard_updated_at=now,
            is_ended=False,
        )
        calc_res = SpotCalculationResult(
            user_volume_usd=Decimal("1000"),
            uncapped_token=Decimal("2000"),
            capped_token=Decimal("500"),
            actual_token=Decimal("500"),
            cap_volume_usd=Decimal("250"),
            is_below_min=False,
            is_cap_hit=True,
            more_for_min_usd=Decimal("0"),
            more_for_cap_usd=None,
        )
        calc_bn_down = render_spot_calculator_result(base_ev, {"title": "Spot S1"}, calc_ctx, calc_res, "bn", price_quote=None, show_price_unavailable=True)
        calc_en_down = render_spot_calculator_result(base_ev, {"title": "Spot S1"}, calc_ctx, calc_res, "en", price_quote=None, show_price_unavailable=True)
        assert "💱 STRN-এর দাম এখন পাওয়া যাচ্ছে না" in calc_bn_down
        assert "💱 STRN price unavailable right now" in calc_en_down

        calls_count["fail_all"] = False
        ps_down._all_failed_until.pop("STRN", None)
        q_recovered = await ps_down.resolve_reward_quote("STRN", surface="lb_notif_retry", now_utc=now + timedelta(seconds=15))
        assert q_recovered is not None and q_recovered.price_usdt == Decimal("0.10")

        db = InMemoryDatabase()
        bot = FakeBot()
        await db.upsert_user(OWNER_ID, "owner")
        await db.set_user_language(OWNER_ID, "en")
        await db.ensure_owner(OWNER_ID)
        from bot.services.market_data import MarketDataService

        md = MarketDataService(db=db, price_service=ps)
        ctx = FakeContext(bot, {"db": db, "market_data": md, "price_service": ps, "owner_id": OWNER_ID})
        u_own = FakeUpdate(OWNER_ID, text="🩺 Source Health")
        await tad.show_admin_source_health(u_own, ctx)
        sh_txt = u_own.effective_message.replies[-1]["text"]
        assert "Token Price Sources (secret-free):" in sh_txt
        assert "Latest Winning Source: <b>MEXC Spot</b>" in sh_txt
        assert "Gate.io Spot" in sh_txt and "DexScreener" in sh_txt
