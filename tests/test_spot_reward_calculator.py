"""Tests for v1.4.8 Spot-ONLY Reward Calculator (Binance Internal Spot Trading Tournament ONLY).

Covers:
1. Internal-only visibility: button present on Spot (BN + EN, fresh + cached) and STRICTLY
   ABSENT on Alpha Trading, Alpha Points, DeFi, and Booster.
2. Season 15 exact Decimal math (pool 1,600,000 / after-1,000 vol 317,472 -> rate ~5,040;
   total event volume ignored; $5,000 -> ~25,199 capped at 2,000 SENT) + fresh USDT value.
3. Cap NOT hit case (estimate + cap line, no 'reached cap' text).
4. Below minimum volume (<$500): reward 0 + honest message + extra volume for min & cap.
5. Bengali digits, commas, $ / USD suffixes; invalid input re-ask without crash.
6. Stale price hides ≈ $; stablecoin reward renders $ only.
7. Unavailable / zero after-1,000 / ended (with final snapshot vs without snapshot).
8. Navigation (Calculate again, Back to event, Cancel, Main Menu), session timeout returns
   to event, Reply-Keyboard-only (zero inline buttons), zero HTTP calls on tap.
9. BOT_VERSION == "1.4.8".
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from telegram import ReplyKeyboardMarkup

from bot.cache import BotCache
from bot.checkers.leaderboard import LeaderboardChecker, clear_after_1000_cache
from bot.config import BOT_VERSION
from bot.handlers import browse as browse_handlers
from bot.handlers import start as start_handlers
from bot.health import HealthState
from bot.services.calculator import (
    calculate_spot_reward,
    extract_spot_calculator_context,
    parse_calculator_volume_usd,
    render_spot_calculator_result,
)
from bot.services.events import EventCandidate, EventService
from bot.services.prices import TokenPriceQuote, TokenPriceService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)

USER_EN = 948010
USER_BN = 948011
NOW = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)
LB_TS = datetime(2026, 12, 13, 3, 59, tzinfo=timezone.utc)  # 09:59 Dhaka / সকাল ৯:৫৯ Dhaka


def _spot_s15_candidate(
    slug: str = "spot-s15-calc-test",
    *,
    token: str = "SENT",
    prize_pool_text: str = "8,000,000 SENT",
    prize_pool_amount: Decimal = Decimal("8000000"),
    prop_pool: str = "1600000",
    prop_cap: str = "2000",
    min_volume: str = "500 USD",
    ended: bool = False,
) -> EventCandidate:
    start_at = NOW - timedelta(days=10 if ended else 2)
    end_at = NOW - timedelta(days=1) if ended else NOW + timedelta(days=3)
    main_amt = int(prize_pool_amount - Decimal(prop_pool))
    ranks = [
        {"rank_range": "1st-1000th", "reward": f"{main_amt:,} {token}"},
        {
            "rank_range": "All Remaining Eligible Participants",
            "reward": f"Proportional share of {prop_pool} {token}, capped at {prop_cap} {token} per user",
        },
    ]
    extra = {
        "season": "Season 15",
        "pairs": ["ALGO/USDC", "SENT/USDT", "STRK/USDT"],
        "min_volume": min_volume,
        "proportional_pool_amount": prop_pool,
        "proportional_pool_token": token,
        "proportional_cap_per_user": prop_cap,
    }
    return EventCandidate(
        source="binance_announcement",
        source_event_id=slug,
        event_type="spot_tournament",
        start_at=start_at,
        end_at=end_at,
        prize_pool_text=prize_pool_text,
        prize_pool_amount=prize_pool_amount,
        prize_token=token,
        official_url=f"https://www.binance.com/en/support/announcement/detail/{slug}",
        detail_en={
            "title": "Spot Trading Tournament Season 15",
            "short_title": "Spot Season 15",
            "how_to_join": "1. Join\n2. Trade",
            "rank_table_json": ranks,
            "extra_json": dict(extra),
        },
        detail_bn={
            "title": "স্পট ট্রেডিং টুর্নামেন্ট সিজন 15",
            "short_title": "Spot Season 15",
            "how_to_join": "১. যোগ দিন\n২. ট্রেড করুন",
            "rank_table_json": ranks,
            "extra_json": dict(extra),
        },
    )


def _non_spot_candidates() -> list[EventCandidate]:
    return [
        EventCandidate(
            source="binance_announcement",
            source_event_id="alpha-tr-nocalc",
            event_type="alpha_trading",
            start_at=NOW - timedelta(days=1),
            end_at=NOW + timedelta(days=5),
            prize_pool_text="1,000,000 STRN",
            prize_pool_amount=Decimal("1000000"),
            prize_token="STRN",
            official_url="https://www.binance.com/en/support/announcement/detail/alpha-tr-nocalc",
            detail_en={
                "title": "STRN Alpha Trading Competition",
                "short_title": "STRN Alpha Trading",
                "how_to_join": "Buy STRN",
                "extra_json": {"rounds": "2", "pool_per_round": "1,000,000 STRN", "per_winner": "500 STRN"},
            },
        ),
        EventCandidate(
            source="binance_alpha",
            source_event_id="alpha-pt-nocalc",
            event_type="alpha_points",
            start_at=NOW - timedelta(hours=2),
            end_at=NOW + timedelta(hours=20),
            prize_pool_text="60 CYS",
            prize_pool_amount=Decimal("60"),
            prize_token="CYS",
            official_url="https://www.binance.com/en/support/announcement/detail/alpha-pt-nocalc",
            detail_en={
                "title": "CYS Alpha Points Airdrop",
                "short_title": "CYS Alpha Airdrop",
                "how_to_join": "Claim with 15 points",
                "extra_json": {"threshold": "245 points", "cost_points": "15 points"},
            },
        ),
        EventCandidate(
            source="binance_web3",
            source_event_id="defi-nocalc",
            event_type="defi",
            start_at=NOW - timedelta(days=1),
            end_at=NOW + timedelta(days=20),
            prize_pool_text="$50,000 BNB",
            prize_pool_amount=Decimal("50000"),
            prize_token="BNB",
            official_url="https://www.binance.com/en/support/announcement/detail/defi-nocalc",
            detail_en={
                "title": "Plume nFXCF Vault",
                "short_title": "Plume nFXCF",
                "how_to_join": "Subscribe USDC",
                "extra_json": {"deposit_token": "USDC", "min_deposit": "100 USDC", "lock_period": "30 days"},
            },
        ),
        EventCandidate(
            source="binance_web3",
            source_event_id="booster-nocalc",
            event_type="booster",
            start_at=NOW - timedelta(days=1),
            end_at=NOW + timedelta(days=10),
            prize_pool_text="1,000,000 BOOST",
            prize_pool_amount=Decimal("1000000"),
            prize_token="BOOST",
            official_url="https://www.binance.com/en/support/announcement/detail/booster-nocalc",
            detail_en={
                "title": "BoostFi Booster Campaign",
                "short_title": "BoostFi Booster",
                "how_to_join": "Complete quests",
                "extra_json": {"quests": [{"action": "Swap $10", "verification": "on-chain"}]},
            },
        ),
    ]


def test_parse_volume_bengali_digits_commas_invalid_and_version_148() -> None:
    """Volume parser accepts Bengali digits, commas, $, USD and rejects invalid/negative/zero/huge inputs."""
    assert BOT_VERSION == "1.17.0"
    assert HealthState().build_payload()["version"] == "1.17.0"

    assert parse_calculator_volume_usd("5000") == (Decimal("5000"), None)
    assert parse_calculator_volume_usd("5,000") == (Decimal("5000"), None)
    assert parse_calculator_volume_usd("$5,000.50") == (Decimal("5000.50"), None)
    assert parse_calculator_volume_usd("৫,০০০") == (Decimal("5000"), None)
    assert parse_calculator_volume_usd("১,২৫০.৭৫ USD") == (Decimal("1250.75"), None)
    assert parse_calculator_volume_usd("750 USDT") == (Decimal("750"), None)

    assert parse_calculator_volume_usd("") == (None, "empty")
    assert parse_calculator_volume_usd("abc") == (None, "invalid_format")
    assert parse_calculator_volume_usd("0") == (None, "non_positive")
    assert parse_calculator_volume_usd("-500") == (None, "non_positive")
    assert parse_calculator_volume_usd("999999999999999") == (None, "too_large")


def test_decimal_math_season15_cap_hit_cap_not_hit_below_min_stale_and_stable() -> None:
    """Verify exact Decimal math on Season 15 example (after-Top-1,000 ONLY, never total volume),
    cap hit, cap not hit, below-min (with & without cap > min), stale price, and stablecoin."""
    clear_after_1000_cache()
    cand = _spot_s15_candidate()
    ev = {
        "id": "s15-math-id",
        "event_type": "spot_tournament",
        "status": "running",
        "prize_pool_text": "8,000,000 SENT",
        "prize_token": "SENT",
    }
    snap = {
        "snapshot_hash": "hash-s15-calc-317472",
        "top_10_json": [{"rank": 1, "user_masked": "wh***1", "volume": "$5,000,000", "reward": "80,000 SENT"}],
        "total_participants": 1598,
        "total_volume": Decimal("99999999"),  # MUST NEVER be used!
        "after_1000_count": 598,
        "after_1000_total_volume": Decimal("317472"),
        "binance_updated_at": LB_TS,
        "fetched_at": LB_TS,
    }

    calc_ctx, status = extract_spot_calculator_context(ev, cand.detail_en, snap)
    assert status == "ready" and calc_ctx is not None
    # Exact rate = 1,600,000 / 317,472 * 1,000 = 5,039.8145... (~5,040 SENT)
    assert calc_ctx.rate_per_1000 == (Decimal("1600000") / Decimal("317472")) * Decimal("1000")

    fresh_q = TokenPriceQuote(
        token="SENT",
        symbol="SENTUSDT",
        price_usdt=Decimal("0.02653"),
        fetched_at=NOW,
        is_stable=False,
        is_stale=False,
        source="okx",
    )
    stale_q = TokenPriceQuote(
        token="SENT",
        symbol="SENTUSDT",
        price_usdt=Decimal("0.02653"),
        fetched_at=NOW - timedelta(minutes=30),
        is_stable=False,
        is_stale=True,
        source="okx",
    )

    # 1. $5,000 volume -> uncapped ~25,199 SENT (> 2,000 cap) -> cap hit -> actual 2,000 SENT!
    res_hit = calculate_spot_reward(calc_ctx, Decimal("5000"))
    assert res_hit.is_below_min is False
    assert res_hit.is_cap_hit is True
    assert res_hit.actual_token == Decimal("2000")

    bn_hit = render_spot_calculator_result(ev, cand.detail_bn, calc_ctx, res_hit, "bn", price_quote=fresh_q)
    assert "🧮 <b>তোমার আনুমানিক Reward</b>" in bn_hit
    assert "Season 15 · Volume: $5,000" in bn_hit
    assert "🎁 <b>~25,199 SENT ≈ $668.53</b>" in bn_hit
    assert "🔒 Cap: 2,000 SENT ≈ $53.06 — তুমি cap-এ পৌঁছে গেছো" in bn_hit
    assert "মানে আসল reward হবে <b>2,000 SENT ≈ $53.06</b>" in bn_hit
    assert "📈 বর্তমান হিসাব: প্রতি 1,000 volume-এ ~5,040 SENT" in bn_hit
    assert "🕐 লিডারবোর্ড: সকাল ৯:৫৯ Dhaka" in bn_hit
    assert "⚠️ এটা আনুমানিক — leaderboard বদলালে হিসাবও বদলাবে" in bn_hit

    en_hit = render_spot_calculator_result(ev, cand.detail_en, calc_ctx, res_hit, "en", price_quote=fresh_q)
    assert "🧮 <b>Your Estimated Reward</b>" in en_hit
    assert "🔒 Cap: 2,000 SENT ≈ $53.06 — you reached the cap" in en_hit
    assert "Actual reward will be <b>2,000 SENT ≈ $53.06</b>" in en_hit
    assert "📈 Current rate: ~5,040 SENT per 1,000 volume" in en_hit

    # 2. Stale price hides ≈ $ completely (token only!)
    bn_stale = render_spot_calculator_result(ev, cand.detail_bn, calc_ctx, res_hit, "bn", price_quote=stale_q)
    assert "🎁 <b>~25,199 SENT</b>" in bn_stale
    assert "🔒 Cap: 2,000 SENT — তুমি cap-এ পৌঁছে গেছো" in bn_stale
    assert "≈ $" not in bn_stale

    # 3. Cap NOT hit (e.g. BNB pool 80 / vol 500,000 -> rate 0.16 BNB/1k, cap 0.1 BNB -> cap_vol $625; $500 -> 0.08 BNB < 0.1)
    bnb_cand = _spot_s15_candidate(
        slug="spot-bnb-nocap",
        token="BNB",
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prop_pool="80",
        prop_cap="0.1",
    )
    ev_bnb = {**ev, "id": "s16-bnb-id", "prize_pool_text": "400 BNB", "prize_token": "BNB"}
    snap_bnb = {**snap, "snapshot_hash": "hash-bnb-500k", "after_1000_total_volume": Decimal("500000")}
    bnb_ctx, _ = extract_spot_calculator_context(ev_bnb, bnb_cand.detail_en, snap_bnb)
    assert bnb_ctx is not None
    res_no_hit = calculate_spot_reward(bnb_ctx, Decimal("500"))
    assert res_no_hit.is_below_min is False
    assert res_no_hit.is_cap_hit is False
    assert res_no_hit.actual_token == Decimal("0.08")
    en_no_hit = render_spot_calculator_result(ev_bnb, bnb_cand.detail_en, bnb_ctx, res_no_hit, "en")
    assert "🎁 <b>~0.08 BNB</b>" in en_no_hit
    assert "🔒 Cap: 0.1 BNB" in en_no_hit
    assert "reached the cap" not in en_no_hit

    # 4. Below minimum volume ($300 < $500) on BNB event where cap_vol ($625) > min ($500):
    # shows 0 BNB, more for min ($200), AND more for cap ($325, total $625)!
    res_low = calculate_spot_reward(bnb_ctx, Decimal("300"))
    assert res_low.is_below_min is True
    assert res_low.actual_token == Decimal("0")
    assert res_low.more_for_min_usd == Decimal("200")
    assert res_low.cap_volume_usd == Decimal("625")
    assert res_low.more_for_cap_usd == Decimal("325")
    bn_low = render_spot_calculator_result(ev_bnb, bnb_cand.detail_bn, bnb_ctx, res_low, "bn")
    assert "🎁 <b>0 BNB</b>" in bn_low
    assert "সর্বনিম্ন 500 USD লাগবে, এখনো reward-এর যোগ্য হওনি" in bn_low
    assert "$200" in bn_low
    assert "$625" in bn_low and "$325" in bn_low

    # 5. Stablecoin reward (USDC) -> $ only, no ≈
    usdc_cand = _spot_s15_candidate(
        slug="spot-usdc-calc",
        token="USDC",
        prize_pool_text="100,000 USDC",
        prize_pool_amount=Decimal("100000"),
        prop_pool="52000",
        prop_cap="500",
    )
    ev_usdc = {**ev, "id": "s20-usdc", "prize_pool_text": "100,000 USDC", "prize_token": "USDC"}
    snap_usdc = {**snap, "snapshot_hash": "hash-usdc-10m", "after_1000_total_volume": Decimal("10000000")}
    usdc_ctx, _ = extract_spot_calculator_context(ev_usdc, usdc_cand.detail_en, snap_usdc)
    assert usdc_ctx is not None
    res_usdc = calculate_spot_reward(usdc_ctx, Decimal("5000"))
    usdc_q = TokenPriceService(http_client=None).get_cached_quote("USDC")
    en_usdc = render_spot_calculator_result(ev_usdc, usdc_cand.detail_en, usdc_ctx, res_usdc, "en", price_quote=usdc_q)
    assert "🎁 <b>~$26.00</b>" in en_usdc
    assert "🔒 Cap: $500" in en_usdc
    assert "≈" not in en_usdc


@pytest.mark.asyncio
async def test_internal_only_visibility_end_to_end_bn_en_flow_invalid_timeout_and_ended() -> None:
    """Full end-to-end Reply-Keyboard flow:
    - Calculator button ONLY on Spot (absent on Alpha Trading, Alpha Points, DeFi, Booster).
    - Not-ready Spot shows honest 'not ready yet' message.
    - Ready Spot accepts BN/EN input, re-asks on invalid, calculates accurately, supports Calculate again / Back / Main Menu.
    - Session timeout returns cleanly to Spot event.
    - Ended Spot with final snapshot labels result '(Final snapshot)'; ended without snapshot explains honestly.
    """
    clear_after_1000_cache()
    db = InMemoryDatabase()
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

    cache = BotCache()
    price_svc = TokenPriceService(http_client=None, ttl_seconds=86400, max_stale_seconds=86400)
    price_svc.set_quote("SENT", Decimal("0.02653"), fetched_at=datetime.now(timezone.utc), source="okx")

    ev_svc = EventService(db=db, cache=cache)
    ev_spot_ready, _ = await ev_svc.ingest_candidate(_spot_s15_candidate("spot-ready"), now_utc=NOW, notify=False)
    ev_spot_nolb, _ = await ev_svc.ingest_candidate(_spot_s15_candidate("spot-nolb"), now_utc=NOW, notify=False)
    ev_spot_ended_ok, _ = await ev_svc.ingest_candidate(
        _spot_s15_candidate("spot-ended-ok", ended=True), now_utc=NOW, allow_ended=True, notify=False
    )
    ev_spot_ended_no, _ = await ev_svc.ingest_candidate(
        _spot_s15_candidate("spot-ended-no", ended=True), now_utc=NOW, allow_ended=True, notify=False
    )
    non_spot_evs = []
    for c in _non_spot_candidates():
        e_row, _ = await ev_svc.ingest_candidate(c, now_utc=NOW, notify=False)
        non_spot_evs.append(e_row)

    lb = LeaderboardChecker(http_client=None, db=db, notifier=None, cache=cache)
    for target_ev in (ev_spot_ready, ev_spot_ended_ok):
        await lb.process_snapshot(
            target_ev,
            top_10=[{"rank": 1, "user_masked": "wh***1", "volume": "$5,000,000", "reward": "80,000 SENT"}],
            total_participants=1598,
            after_1000_count=598,
            after_1000_total_volume=Decimal("317472"),
            binance_updated_at=LB_TS,
        )

    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache, "price_service": price_svc})

    # 1. Non-Spot events (Alpha Trading, Alpha Points, DeFi, Booster) MUST NOT show Reward Calculator button!
    for ns_ev in non_spot_evs:
        u = FakeUpdate(USER_EN)
        await browse_handlers.show_event_detail(u, ctx, ns_ev["id"])
        btns = extract_button_texts(u.effective_message.replies[-1]["reply_markup"])
        assert "🧮 Reward Calculator" not in btns, f"Calculator leaked onto {ns_ev['event_type']}"
        assert isinstance(u.effective_message.replies[-1]["reply_markup"], ReplyKeyboardMarkup)

    # 2. Spot event WITHOUT leaderboard data shows honest "not ready yet" on tap (no fake numbers)
    u_nolb = FakeUpdate(USER_EN)
    await browse_handlers.show_event_detail(u_nolb, ctx, ev_spot_nolb["id"])
    assert "🧮 Reward Calculator" in extract_button_texts(u_nolb.effective_message.replies[-1]["reply_markup"])
    r_nolb = await tap_button(USER_EN, "🧮 Reward Calculator", ctx)
    assert "not ready yet" in r_nolb["text"].lower()

    # 3. Ready Spot event -> full BN flow (Bengali digits, invalid re-ask, cap hit, Calculate again, Back to event)
    u_bn = FakeUpdate(USER_BN)
    await browse_handlers.show_event_detail(u_bn, ctx, ev_spot_ready["id"])
    # Open a second time to verify CACHED detail STILL shows the Spot calculator button!
    u_bn_cached = FakeUpdate(USER_BN)
    await browse_handlers.show_event_detail(u_bn_cached, ctx, ev_spot_ready["id"])
    assert "🧮 রিওয়ার্ড ক্যালকুলেটর" in extract_button_texts(
        u_bn_cached.effective_message.replies[-1]["reply_markup"]
    )

    r_prompt = await tap_button(USER_BN, "🧮 রিওয়ার্ড ক্যালকুলেটর", ctx)
    assert "তোমার মোট volume কত USD?" in r_prompt["text"]
    assert isinstance(r_prompt["reply_markup"], ReplyKeyboardMarkup)

    # Invalid text -> polite re-ask, stays on calculator prompt, no crash!
    r_bad = await tap_button(USER_BN, "hello not a number", ctx)
    assert "সঠিক ধনাত্মক সংখ্যা" in r_bad["text"]
    assert "তোমার মোট volume কত USD?" in r_bad["text"]

    # Bengali digits with comma -> exact cap-hit result!
    r_ok = await tap_button(USER_BN, "৫,০০০", ctx)
    assert "🧮 <b>তোমার আনুমানিক Reward</b>" in r_ok["text"]
    assert "🎁 <b>~25,199 SENT ≈ $668.53</b>" in r_ok["text"]
    assert "মানে আসল reward হবে <b>2,000 SENT ≈ $53.06</b>" in r_ok["text"]
    res_btns = extract_button_texts(r_ok["reply_markup"])
    assert "🔄 আবার হিসাব" in res_btns
    assert "⬅️ ইভেন্টে ফিরুন" in res_btns
    assert "🏠 মূল মেনু" in res_btns

    # Calculate again -> returns to prompt; Cancel -> returns cleanly to Spot event!
    r_again = await tap_button(USER_BN, "🔄 আবার হিসাব", ctx)
    assert "তোমার মোট volume কত USD?" in r_again["text"]
    r_cancel = await tap_button(USER_BN, "❌ বাতিল", ctx)
    assert "🏆 <b>Spot Season 15</b>" in r_cancel["text"]

    # Outside calculator, arbitrary text still returns Main Menu (no typed search!)
    r_free = await tap_button(USER_BN, "5000", ctx)
    assert "মূল মেনু" in r_free["text"] or "🏦 বাইন্যান্স ইন্টারনাল" in extract_button_texts(r_free["reply_markup"])

    # 4. Session timeout returns cleanly to Spot event detail!
    u_to = FakeUpdate(USER_EN)
    await browse_handlers.show_event_detail(u_to, ctx, ev_spot_ready["id"])
    await tap_button(USER_EN, "🧮 Reward Calculator", ctx)
    sess = await db.get_user_session(USER_EN)
    assert sess is not None and sess["screen"] == "spot_calc_input"
    u_expired = FakeUpdate(USER_EN, text="5000")
    await browse_handlers.handle_spot_calculator_input(
        u_expired, ctx, sess, now_utc=datetime.now(timezone.utc) + timedelta(minutes=10)
    )
    to_reply = u_expired.effective_message.replies[-1]["text"]
    assert "timed out" in to_reply.lower()
    assert "🏆 <b>Spot Season 15</b>" in to_reply

    # 5. Ended Spot WITH final snapshot labels result "(Final snapshot)"; ended WITHOUT snapshot says unavailable
    u_end_ok = FakeUpdate(USER_EN)
    await browse_handlers.show_event_detail(u_end_ok, ctx, ev_spot_ended_ok["id"])
    await tap_button(USER_EN, "🧮 Reward Calculator", ctx)
    r_end_ok = await tap_button(USER_EN, "5000", ctx)
    assert "(Final snapshot)" in r_end_ok["text"]
    assert "Actual reward will be <b>2,000 SENT ≈ $53.06</b>" in r_end_ok["text"]

    u_end_no = FakeUpdate(USER_EN)
    await browse_handlers.show_event_detail(u_end_no, ctx, ev_spot_ended_no["id"])
    r_end_no = await tap_button(USER_EN, "🧮 Reward Calculator", ctx)
    assert "ended" in r_end_no["text"].lower() and "not available" in r_end_no["text"].lower()

    # 6. Verify start_handlers router still routes Back to event & Main Menu from result screen
    await tap_button(USER_EN, "🏠 Main Menu", ctx)
    sess_after = await db.get_user_session(USER_EN)
    assert sess_after["screen"] == "main_menu"
    assert start_handlers.USER_TEXT_INPUT_SCREENS == frozenset({"spot_calc_input", "alpha_calc_vol"})


@pytest.mark.asyncio
async def test_home_page_calculator_public_only_running_spot_list_parity_stale_and_pagination() -> None:
    """Home page Reward Calculator (v1.4.9):
    - Visible on Public Main Menu (BN + EN); Owner/Admin home panel unchanged (no clutter).
    - Empty state shows honest BN/EN message when no running Spot event exists.
    - Lists ONLY running Spot events with short label '🏆 Season X — <pool> · শেষ/Ends <date>'
      (excludes hidden, deleted, upcoming, ended, Alpha, DeFi, Booster).
    - Selecting event runs exact same calculator service & matches detail-card entry byte-for-byte.
    - Event without ready snapshot is listed; selecting shows honest 'not ready' + refreshed list.
    - Stale button after event ends/hides shows graceful message + refreshed list (no crash/wrong calc).
    - Pagination (>10 running Spot events), Back, Event list, Back to event, Main Menu all work.
    """
    clear_after_1000_cache()
    owner_id = 949001
    db = InMemoryDatabase()
    await db.ensure_owner(owner_id)
    await db.upsert_user(owner_id, "owner")
    await db.set_user_language(owner_id, "en")
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

    cache = BotCache()
    price_svc = TokenPriceService(http_client=None, ttl_seconds=86400, max_stale_seconds=86400)
    price_svc.set_quote("SENT", Decimal("0.02653"), fetched_at=datetime.now(timezone.utc), source="okx")
    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache, "price_service": price_svc})

    # 1. Owner home panel keeps its own layout (NO public Reward Calculator button clutter!)
    u_owner = FakeUpdate(owner_id, text="/start")
    await start_handlers.start_command(u_owner, ctx)
    owner_btns = extract_button_texts(u_owner.effective_message.replies[-1]["reply_markup"])
    assert "🧮 Reward Calculator" not in owner_btns
    assert "🧮 রিওয়ার্ড ক্যালকুলেটর" not in owner_btns

    # 2. Public user home menu has Reward Calculator button (EN + BN); empty state works honestly
    u_en = FakeUpdate(USER_EN, text="/menu")
    await start_handlers.menu_command(u_en, ctx)
    assert "🧮 Reward Calculator" in extract_button_texts(u_en.effective_message.replies[-1]["reply_markup"])
    r_empty_en = await tap_button(USER_EN, "🧮 Reward Calculator", ctx)
    assert "No Spot Tournament event is running right now" in r_empty_en["text"]
    assert "🏠 Main Menu" in extract_button_texts(r_empty_en["reply_markup"])

    u_bn = FakeUpdate(USER_BN, text="/menu")
    await start_handlers.menu_command(u_bn, ctx)
    assert "🧮 রিওয়ার্ড ক্যালকুলেটর" in extract_button_texts(u_bn.effective_message.replies[-1]["reply_markup"])
    r_empty_bn = await tap_button(USER_BN, "🧮 রিওয়ার্ড ক্যালকুলেটর", ctx)
    assert "এখন কোনো Spot ইভেন্ট চলছে না" in r_empty_bn["text"]

    # 3. Seed mixed events: 2 running Spot (S15 ready, S16 no-snapshot), plus hidden, deleted,
    #    upcoming, ended Spot, AND Alpha Trading, Alpha Points, DeFi, Booster!
    ev_svc = EventService(db=db, cache=cache)
    s15_cand = _spot_s15_candidate("spot-home-s15")
    s15_cand.end_at = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)  # 16 Dec Dhaka
    ev_s15, _ = await ev_svc.ingest_candidate(s15_cand, now_utc=NOW, notify=False)

    s16_cand = _spot_s15_candidate(
        "spot-home-s16",
        token="BNB",
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prop_pool="80",
        prop_cap="0.1",
    )
    s16_cand.end_at = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)  # 17 Dec Dhaka
    s16_cand.detail_en["extra_json"]["season"] = "Season 16"
    s16_cand.detail_bn["extra_json"]["season"] = "Season 16"
    ev_s16, _ = await ev_svc.ingest_candidate(s16_cand, now_utc=NOW, notify=False)

    # Excluded Spot states: hidden, deleted, upcoming, ended
    ev_hid, _ = await ev_svc.ingest_candidate(_spot_s15_candidate("spot-home-hid"), now_utc=NOW, notify=False)
    await db.update_event_fields(ev_hid["id"], {"is_hidden": True})
    ev_del, _ = await ev_svc.ingest_candidate(_spot_s15_candidate("spot-home-del"), now_utc=NOW, notify=False)
    await db.update_event_fields(ev_del["id"], {"status": "deleted"})
    upc_cand = _spot_s15_candidate("spot-home-upc")
    upc_cand.start_at = NOW + timedelta(days=2)
    upc_cand.end_at = NOW + timedelta(days=9)
    await ev_svc.ingest_candidate(upc_cand, now_utc=NOW, notify=False)
    await ev_svc.ingest_candidate(
        _spot_s15_candidate("spot-home-ended", ended=True), now_utc=NOW, allow_ended=True, notify=False
    )
    for ns in _non_spot_candidates():
        await ev_svc.ingest_candidate(ns, now_utc=NOW, notify=False)

    lb = LeaderboardChecker(http_client=None, db=db, notifier=None, cache=cache)
    await lb.process_snapshot(
        ev_s15,
        top_10=[{"rank": 1, "user_masked": "wh***1", "volume": "$5,000,000", "reward": "80,000 SENT"}],
        total_participants=1598,
        after_1000_count=598,
        after_1000_total_volume=Decimal("317472"),
        binance_updated_at=LB_TS,
    )

    # 4. BN Home -> Calculator lists ONLY Season 15 and Season 16 in exact short Dhaka format
    await start_handlers.menu_command(FakeUpdate(USER_BN, text="/menu"), ctx)
    r_list_bn = await tap_button(USER_BN, "🧮 রিওয়ার্ড ক্যালকুলেটর", ctx)
    assert "কোন ইভেন্টের হিসাব করবে?" in r_list_bn["text"]
    list_btns_bn = extract_button_texts(r_list_bn["reply_markup"])
    assert list_btns_bn == [
        "🏆 Season 15 — 8,000,000 SENT · শেষ 16 Dec",
        "🏆 Season 16 — 400 BNB · শেষ 17 Dec",
        "⬅️ পেছনে",
        "🏠 মূল মেনু",
    ]

    # 5. Selecting Season 16 (no snapshot yet) -> honest 'not ready' + refreshed list!
    r_s16_not_ready = await tap_button(USER_BN, "🏆 Season 16 — 400 BNB · শেষ 17 Dec", ctx)
    assert "এখনো প্রস্তুত হয়নি" in r_s16_not_ready["text"]
    assert "🏆 Season 15 — 8,000,000 SENT · শেষ 16 Dec" in extract_button_texts(
        r_s16_not_ready["reply_markup"]
    )

    # 6. Selecting Season 15 -> prompt -> '৫,০০০' -> exact result matching Event Detail entry byte-for-byte!
    r_s15_prompt = await tap_button(USER_BN, "🏆 Season 15 — 8,000,000 SENT · শেষ 16 Dec", ctx)
    assert "তোমার মোট volume কত USD?" in r_s15_prompt["text"]
    r_s15_home_res = await tap_button(USER_BN, "৫,০০০", ctx)
    assert "🎁 <b>~25,199 SENT ≈ $668.53</b>" in r_s15_home_res["text"]
    assert "মানে আসল reward হবে <b>2,000 SENT ≈ $53.06</b>" in r_s15_home_res["text"]
    home_res_btns = extract_button_texts(r_s15_home_res["reply_markup"])
    assert "🔄 আবার হিসাব" in home_res_btns
    assert "📋 ইভেন্ট তালিকা" in home_res_btns
    assert "⬅️ ইভেন্টে ফিরুন" in home_res_btns
    assert "🏠 মূল মেনু" in home_res_btns

    # Compare byte-for-byte parity with Event Detail card calculator entry!
    u_det = FakeUpdate(USER_BN)
    await browse_handlers.show_event_detail(u_det, ctx, ev_s15["id"])
    await tap_button(USER_BN, "🧮 রিওয়ার্ড ক্যালকুলেটর", ctx)
    r_s15_card_res = await tap_button(USER_BN, "৫,০০০", ctx)
    assert r_s15_home_res["text"] == r_s15_card_res["text"]

    # 7. Stale selection safety: user opens Home calculator list, THEN Season 15 ends/hides,
    #    user taps stale Season 15 button -> graceful notice + refreshed list (NO crash, NO wrong calc!)
    await start_handlers.menu_command(FakeUpdate(USER_EN, text="/menu"), ctx)
    r_list_en = await tap_button(USER_EN, "🧮 Reward Calculator", ctx)
    assert "🏆 Season 15 — 8,000,000 SENT · Ends 16 Dec" in extract_button_texts(
        r_list_en["reply_markup"]
    )
    await db.update_event_fields(ev_s15["id"], {"status": "ended"})
    r_stale = await tap_button(USER_EN, "🏆 Season 15 — 8,000,000 SENT · Ends 16 Dec", ctx)
    assert "no longer running or available" in r_stale["text"]
    stale_btns = extract_button_texts(r_stale["reply_markup"])
    assert "🏆 Season 15 — 8,000,000 SENT · Ends 16 Dec" not in stale_btns
    assert "🏆 Season 16 — 400 BNB · Ends 17 Dec" in stale_btns

    # 8. Pagination when >10 running Spot events exist + Back / Main Menu
    for idx in range(1, 12):
        c_extra = _spot_s15_candidate(f"spot-page-{idx}")
        c_extra.detail_en["extra_json"]["season"] = f"Season {20 + idx}"
        c_extra.detail_bn["extra_json"]["season"] = f"Season {20 + idx}"
        c_extra.end_at = NOW + timedelta(days=2 + idx)
        await ev_svc.ingest_candidate(c_extra, now_utc=NOW, notify=False)

    await start_handlers.menu_command(FakeUpdate(USER_EN, text="/menu"), ctx)
    r_p1 = await tap_button(USER_EN, "🧮 Reward Calculator", ctx)
    assert "Page 1/2" in r_p1["text"]
    p1_btns = extract_button_texts(r_p1["reply_markup"])
    assert "Next ▶️" in p1_btns
    r_p2 = await tap_button(USER_EN, "Next ▶️", ctx)
    assert "Page 2/2" in r_p2["text"]
    assert "◀️ Previous" in extract_button_texts(r_p2["reply_markup"])
    r_back_p1 = await tap_button(USER_EN, "◀️ Previous", ctx)
    assert "Page 1/2" in r_back_p1["text"]
    r_home = await tap_button(USER_EN, "⬅️ Back", ctx)
    assert "🧮 Reward Calculator" in extract_button_texts(r_home["reply_markup"])
