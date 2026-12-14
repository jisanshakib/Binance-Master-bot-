"""Tests for live Binance Spot public ticker USDT pricing on per-1,000-volume rewards."""

from __future__ import annotations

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
            "💰 Prize: 400 BNB",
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
            "🕐 Binance data: 06:59 Dhaka · Received 06:59",
            "💱 Price: 06:59 Dhaka",
            "📢 Official Binance Link",
        ]
        assert bn_lines == [
            "🏆 Spot Season 16",
            "💰 Prize: 400 BNB",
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
            "🕐 Binance data: 06:59 Dhaka · Update পেয়েছি 06:59-এ",
            "💱 দাম: সকাল ৬:৫৯",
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
        assert en_n_lines[8].startswith("🕐 Binance data: ") and "06:59 Dhaka · Received " in en_n_lines[8]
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
        assert bn_n_lines[8].startswith("🕐 Binance data: ") and "06:59 Dhaka · Update পেয়েছি " in bn_n_lines[8]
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
