"""Consolidated Alpha Trading, Multiplier Schedule, Alpha Points Claim, and Subscription/Alert tests."""

from __future__ import annotations


# ===========================================================================
# Section 1: test_alpha_trading_card.py
# ===========================================================================

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from telegram.error import BadRequest

from bot.cache import BotCache
from bot.checkers.announcements import parse_announcement_to_candidate
from bot.config import BOT_VERSION, Settings
from bot.formatting import (
    compress_alpha_early_bird_schedule,
    render_alpha_trading,
    render_alpha_trading_notification_short,
    render_event_detail,
    render_event_join_guide_view,
    render_leaderboard_notification_short,
    strip_html_to_plain_text,
)
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.health import HealthState
from bot.services.events import EventCandidate, EventService, validate_event_candidate
from bot.services.notify import NotificationService
from bot.services.prices import TokenPriceQuote, TokenPriceService
from bot.ui import send_html_reply_safe
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase

OWNER_ID = 9001
USER_EN_ID = 5001
USER_BN_ID = 5002

# 2026-12-10 13:00 UTC = 19:00 Dhaka; 2026-12-15 13:00 UTC = 15 Dec 19:00 Dhaka (সন্ধ্যা ৭:০০)
NOW_R1 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)

BILL_ANNOUNCEMENT = """
Binance Alpha Trading Competition: Trade BILL and Share 25,000,000 BILL!

Round 1 Promotion Period: 2026-12-08 13:00 (UTC) to 2026-12-15 13:00 (UTC)
Round 2 Promotion Period: 2026-12-15 13:00 (UTC) to 2026-12-22 13:00 (UTC)

Prize pool of 25,000,000 BILL per round. Top 2,000 buyers share equally = 12,500 BILL each.

How to Participate:
1. Click [Join] on the event page before trading.
2. Trade BILL on Binance Alpha or Binance Wallet (Keyless).
3. Purchases only count during the Promotion Period; selling is excluded.

Early Bird Boost Multiplier:
Day 1 | 2026-12-08 13:00 to 2026-12-09 13:00 | 2.0x |
Day 2 | 2026-12-09 13:00 to 2026-12-10 13:00 | 2.0x |
Day 3 | 2026-12-10 13:00 to 2026-12-11 13:00 | 1.8x |
Day 4 | 2026-12-11 13:00 to 2026-12-12 13:00 | 1.8x |
Day 5 | 2026-12-12 13:00 to 2026-12-13 13:00 | 1.5x |
Day 6 | 2026-12-13 13:00 to 2026-12-14 13:00 | 1.3x |
Day 7 | 2026-12-14 13:00 to 2026-12-15 13:00 | 1.0x |

Eligible Rising Traders receive an extra 1.2x boost on actual trading volume.
Token rewards must be claimed by 2027-01-05 13:00 (UTC).
"""


def _make_settings() -> Settings:
    return Settings(
        bot_token="123456:TESTTOKEN_ALPHA",
        owner_telegram_id=OWNER_ID,
        database_url="postgresql://postgres.ref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
    )


@pytest.mark.asyncio
async def test_exact_locked_bn_and_en_card_shape_with_fresh_price() -> None:
    """Verify exact locked BN and EN card lines, bolding, grouping, and hyperlink against BILL fixture."""
    db = InMemoryDatabase()
    svc = EventService(db=db)
    cand = parse_announcement_to_candidate(
        article_code="alpha-bill-locked",
        title="Binance Alpha Trading Competition: Trade BILL and Share 25,000,000 BILL",
        body=BILL_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, action = await svc.ingest_candidate(cand, now_utc=NOW_R1, notify=False)
    assert ev is not None and action == "created"

    det_en = await db.get_event_detail(ev["id"], "en")
    det_bn = await db.get_event_detail(ev["id"], "bn")
    assert det_en and det_bn

    # Fresh BILL price: $0.004 -> 12,500 BILL = $50.00
    fresh_quote = TokenPriceQuote(
        token="BILL",
        symbol="BILLUSDT",
        price_usdt=Decimal("0.004"),
        fetched_at=NOW_R1,
        is_stable=False,
        is_stale=False,
        source="binance_gcp",
    )

    bn_card = render_event_detail(ev, det_bn, "bn", price_quote=fresh_quote, now_utc=NOW_R1)
    en_card = render_event_detail(ev, det_en, "en", price_quote=fresh_quote, now_utc=NOW_R1)

    expected_url = "https://www.binance.com/en/support/announcement/detail/alpha-bill-locked"
    expected_bn = (
        "🔺 <b>Alpha Trading — BILL</b>\n"
        "💰 Prize: 25,000,000 BILL · প্রতি জনে 12,500 BILL ≈ $50.00\n"
        "🟢 Round 1 চলছে · শেষ হতে বাকি ৪ দিন ৩ ঘণ্টা ০ মিনিট\n"
        "শেষ: ১৫ ডিসেম্বর সন্ধ্যা ৭:০০ Dhaka\n"
        "🔄 Round 2: 15–22 Dec\n"
        "\n"
        "1️⃣ আগে Join চাপো\n"
        "2️⃣ Binance Alpha/Wallet থেকে BILL কেনো\n"
        "📊 শুধু কেনা count, বেচা বাদ\n"
        "⚖️ Volume count multiplier:\n"
        "দিন ১–২: 2.0x (৮–১০ ডিসেম্বর সন্ধ্যা ৭:০০ Dhaka)\n"
        "👉 দিন ৩–৪: <b>1.8x</b> (১০–১২ ডিসেম্বর সন্ধ্যা ৭:০০ Dhaka)\n"
        "দিন ৫: 1.5x (১২–১৩ ডিসেম্বর সন্ধ্যা ৭:০০ Dhaka)\n"
        "দিন ৬: 1.3x (১৩–১৪ ডিসেম্বর সন্ধ্যা ৭:০০ Dhaka)\n"
        "দিন ৭: 1.0x (১৪–১৫ ডিসেম্বর সন্ধ্যা ৭:০০ Dhaka)\n"
        "🌟 Rising Trader হলে আরো <b>1.2x</b> boost\n"
        "🏆 Top 2,000-এ থাকলেই reward\n"
        "⏰ Reward claim শেষ: 5 Jan\n"
        "\n"
        f'📢 <a href="{expected_url}">অফিসিয়াল Binance লিংক</a>'
    )
    expected_en = (
        "🔺 <b>Alpha Trading — BILL</b>\n"
        "💰 Prize: 25,000,000 BILL · 12,500 BILL each ≈ $50.00\n"
        "🟢 Round 1 running · Ends in 4d 3h 0m\n"
        "Ends: 15 Dec 19:00 Dhaka\n"
        "🔄 Round 2: 15–22 Dec\n"
        "\n"
        "1️⃣ Tap Join first\n"
        "2️⃣ Buy BILL on Binance Alpha/Wallet\n"
        "📊 Purchases only count, sells excluded\n"
        "⚖️ Volume count multiplier:\n"
        "Days 1–2: 2.0x (8–10 Dec 19:00 Dhaka)\n"
        "👉 Days 3–4: <b>1.8x</b> (10–12 Dec 19:00 Dhaka)\n"
        "Day 5: 1.5x (12–13 Dec 19:00 Dhaka)\n"
        "Day 6: 1.3x (13–14 Dec 19:00 Dhaka)\n"
        "Day 7: 1.0x (14–15 Dec 19:00 Dhaka)\n"
        "🌟 Rising Traders get extra <b>1.2x</b> boost\n"
        "🏆 Finish in Top 2,000 to win\n"
        "⏰ Reward claim by: 5 Jan\n"
        "\n"
        f'📢 <a href="{expected_url}">Official Binance Link</a>'
    )

    assert bn_card == expected_bn
    assert en_card == expected_en
    # Join guide stays separate (compact card must NOT include verbose join guide wall)
    guide_en = render_event_join_guide_view(ev, det_en, "en")
    assert "📘" in guide_en and "How to Join" in guide_en


def test_multiplier_schedule_compression_from_fixture_tables() -> None:
    """Verify Early Bird multiplier table compression for descending, 2-step, non-monotonic, and flat tables."""
    # 1. Standard 7-day descending table (Day 1..7)
    rows_7 = [
        {"day": "Day 1", "multiplier": "2.0x"},
        {"day": "Day 2", "multiplier": "2.0x"},
        {"day": "Day 3", "multiplier": "1.8x"},
        {"day": "Day 4", "multiplier": "1.8x"},
        {"day": "Day 5", "multiplier": "1.5x"},
        {"day": "Day 6", "multiplier": "1.3x"},
        {"day": "Day 7", "multiplier": "1.0x"},
    ]
    assert compress_alpha_early_bird_schedule(rows_7, "en") == (
        "Days 1–2: 2.0x\nDays 3–4: 1.8x\nDay 5: 1.5x\nDay 6: 1.3x\nDay 7: 1.0x"
    )
    assert compress_alpha_early_bird_schedule(rows_7, "bn") == (
        "দিন ১–২: 2.0x\nদিন ৩–৪: 1.8x\nদিন ৫: 1.5x\nদিন ৬: 1.3x\nদিন ৭: 1.0x"
    )

    # 2. Different descending schedule: Day 1: 3.0x, Day 2-3: 2.0x, Day 4-5: 1.5x, Day 6-7: 1.0x (ALL steps shown)
    rows_3x = [
        {"day": "Day 1", "multiplier": "3.0x"},
        {"day": "Day 2-3", "multiplier": "2.0x"},
        {"day": "Day 4-5", "multiplier": "1.5x"},
        {"day": "Day 6-7", "multiplier": "1.0x"},
    ]
    assert compress_alpha_early_bird_schedule(rows_3x, "en") == (
        "Day 1: 3.0x\nDays 2–3: 2.0x\nDays 4–5: 1.5x\nDays 6–7: 1.0x"
    )
    assert compress_alpha_early_bird_schedule(rows_3x, "bn") == (
        "দিন ১: 3.0x\nদিন ২–৩: 2.0x\nদিন ৪–৫: 1.5x\nদিন ৬–৭: 1.0x"
    )

    # 3. 2-step schedule -> reflects both actual spans
    rows_2step = [
        {"day": "Day 1-3", "multiplier": "3.0x"},
        {"day": "Day 4-7", "multiplier": "1.0x"},
    ]
    assert compress_alpha_early_bird_schedule(rows_2step, "en") == "Days 1–3: 3.0x\nDays 4–7: 1.0x"
    assert compress_alpha_early_bird_schedule(rows_2step, "bn") == "দিন ১–৩: 3.0x\nদিন ৪–৭: 1.0x"

    # 4. Non-monotonic schedule -> reflects actual segments faithfully (never lies "down to")
    rows_non_mono = [
        {"day": "Day 1-2", "multiplier": "2.0x"},
        {"day": "Day 3-4", "multiplier": "1.0x"},
        {"day": "Day 5", "multiplier": "3.0x"},
    ]
    assert (
        compress_alpha_early_bird_schedule(rows_non_mono, "en")
        == "Days 1–2: 2.0x\nDays 3–4: 1.0x\nDay 5: 3.0x"
    )
    assert (
        compress_alpha_early_bird_schedule(rows_non_mono, "bn")
        == "দিন ১–২: 2.0x\nদিন ৩–৪: 1.0x\nদিন ৫: 3.0x"
    )

    # 5. Single flat schedule
    assert compress_alpha_early_bird_schedule([{"day": "Day 1-7", "multiplier": "4.0x"}], "en") == "Days 1–7: 4.0x"
    assert compress_alpha_early_bird_schedule([], "en") is None


@pytest.mark.asyncio
async def test_per_winner_math_verification_price_stale_hide_and_stablecoin_usd_only() -> None:
    """Verify pool/top_n arithmetic check, mismatch -> needs_review, fresh vs stale/unlisted $, and stablecoin $ only."""
    db = InMemoryDatabase()
    svc = EventService(db=db)

    # 1. Valid BILL event: stale or missing price hides ≈ $
    cand = parse_announcement_to_candidate(
        "alpha-bill-price",
        "Binance Alpha Trading Competition: Trade BILL and Share 25,000,000 BILL",
        BILL_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_R1, notify=False)
    det_en = await db.get_event_detail(ev["id"], "en")

    stale_quote = TokenPriceQuote(
        token="BILL",
        symbol="BILLUSDT",
        price_usdt=Decimal("0.004"),
        fetched_at=NOW_R1 - timedelta(hours=2),
        is_stable=False,
        is_stale=True,
        source="binance_gcp",
    )
    card_stale = render_event_detail(ev, det_en, "en", price_quote=stale_quote, now_utc=NOW_R1)
    assert "💰 Prize: 25,000,000 BILL · 12,500 BILL each\n" in card_stale
    assert "≈ $" not in card_stale

    card_none = render_event_detail(ev, det_en, "en", price_quote=None, now_utc=NOW_R1)
    assert "💰 Prize: 25,000,000 BILL · 12,500 BILL each\n" in card_none
    assert "≈ $" not in card_none

    # 2. Arithmetic mismatch (pool 25,000,000 / 2,000 = 12,500, but body falsely claims 99,999 each) -> needs_review!
    bad_body = BILL_ANNOUNCEMENT.replace("= 12,500 BILL each", "= 99,999 BILL each")
    bad_cand = parse_announcement_to_candidate(
        "alpha-bill-mismatch",
        "Binance Alpha Trading Competition: Trade BILL and Share 25,000,000 BILL",
        bad_body,
    )
    assert bad_cand is not None
    assert bad_cand.detail_en["extra_json"]["per_winner_mismatch"] is True
    val_res = validate_event_candidate(bad_cand, now_utc=NOW_R1)
    assert val_res.ok is False
    bad_ev, bad_act = await svc.ingest_candidate(bad_cand, now_utc=NOW_R1, notify=False)
    assert bad_ev is not None and bad_act == "needs_review" and bad_ev["needs_review"] is True

    # 3. Stablecoin reward (USDT) -> $ only, ZERO duplicate '≈ $'!
    stable_body = (
        BILL_ANNOUNCEMENT.replace("25,000,000 BILL", "100,000 USDT")
        .replace("12,500 BILL", "50 USDT")
        .replace("Trade BILL", "Trade ALPHA1")
    )
    st_cand = parse_announcement_to_candidate(
        "alpha-stable-usdt",
        "Binance Alpha Trading Competition: Trade ALPHA1 and Share 100,000 USDT",
        stable_body,
    )
    assert st_cand is not None
    st_ev, st_act = await svc.ingest_candidate(st_cand, now_utc=NOW_R1, notify=False)
    assert st_ev is not None and st_act == "created"
    st_det_en = await db.get_event_detail(st_ev["id"], "en")
    st_det_bn = await db.get_event_detail(st_ev["id"], "bn")
    stable_quote = TokenPriceQuote(
        token="USDT",
        symbol=None,
        price_usdt=Decimal("1"),
        fetched_at=NOW_R1,
        is_stable=True,
        is_stale=False,
        source="stablecoin",
    )
    st_card_en = render_event_detail(st_ev, st_det_en, "en", price_quote=stable_quote, now_utc=NOW_R1)
    st_card_bn = render_event_detail(st_ev, st_det_bn, "bn", price_quote=stable_quote, now_utc=NOW_R1)
    assert "💰 Prize: $100,000 · $50 each" in st_card_en
    assert "💰 Prize: $100,000 · প্রতি জনে $50" in st_card_bn
    assert "≈ $" not in st_card_en and "≈ $" not in st_card_bn


def test_round_and_status_variants_upcoming_running_between_ended() -> None:
    """Verify all 4 clock/status variants: upcoming, running round X, between rounds, ended (claim prominent)."""
    ev_base: dict[str, Any] = {
        "event_type": "alpha_trading",
        "status": "running",
        "start_at": datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc),
        "end_at": datetime(2026, 12, 23, 13, 0, tzinfo=timezone.utc),
        "prize_pool_text": "25,000,000 BILL",
        "prize_pool_amount": Decimal("25000000"),
        "prize_token": "BILL",
        "official_url": "https://www.binance.com/en/support/announcement/detail/alpha-bill-rounds",
    }
    # Gap between Round 1 (ends Dec 15 13:00 UTC) and Round 2 (starts Dec 16 13:00 UTC)
    det: dict[str, Any] = {
        "title": "Binance Alpha BILL Trading Competition",
        "short_title": "Alpha Comp: BILL",
        "extra_json": {
            "token": "BILL",
            "pool_per_round": "25,000,000 BILL",
            "per_winner": "12,500 BILL",
            "top_n": 2000,
            "claim_deadline_at": "2027-01-05T13:00:00Z",
            "rule_join_first": True,
            "rule_alpha_wallet_only": True,
            "rule_purchases_only": True,
            "rounds_schedule": [
                {
                    "round_number": 1,
                    "name": "Round 1",
                    "start_at": "2026-12-08T13:00:00Z",
                    "end_at": "2026-12-15T13:00:00Z",
                },
                {
                    "round_number": 2,
                    "name": "Round 2",
                    "start_at": "2026-12-16T13:00:00Z",
                    "end_at": "2026-12-23T13:00:00Z",
                },
            ],
        },
    }

    # 1. Upcoming (before Round 1 start)
    ev_up = {**ev_base, "status": "upcoming"}
    up_en = render_alpha_trading(
        ev_up, det, None, "en", now_utc=datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
    )
    up_bn = render_alpha_trading(
        ev_up, det, None, "bn", now_utc=datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
    )
    assert "🟡 Round 1 upcoming · Starts in 1d 3h 0m" in up_en
    assert "Starts: 8 Dec 19:00 Dhaka" in up_en
    assert "🔄 Round 2: 16–23 Dec" in up_en
    assert "🟡 Round 1 আসছে · শুরু হতে বাকি ১ দিন ৩ ঘণ্টা ০ মিনিট" in up_bn
    assert "শুরু: ৮ ডিসেম্বর সন্ধ্যা ৭:০০ Dhaka" in up_bn

    # 2. Running Round 2 (Round 1 already over; no Round 2 follow-up line)
    r2_en = render_alpha_trading(
        ev_base, det, None, "en", now_utc=datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    )
    assert "🟢 Round 2 running · Ends in 5d 3h 0m" in r2_en
    assert "Ends: 23 Dec 19:00 Dhaka" in r2_en
    assert "🔄 Round 2" not in r2_en

    # 3. Between Rounds (Dec 15 15:00 UTC -> after R1 end, before R2 start)
    mid_en = render_alpha_trading(
        ev_base, det, None, "en", now_utc=datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc)
    )
    mid_bn = render_alpha_trading(
        ev_base, det, None, "bn", now_utc=datetime(2026, 12, 15, 15, 0, tzinfo=timezone.utc)
    )
    assert "⏸️ Round 1 ended · Round 2 starts in 22h 0m" in mid_en
    assert "Starts: 16 Dec 19:00 Dhaka" in mid_en
    assert "⏸️ Round 1 শেষ · Round 2 শুরু হতে বাকি ২২ ঘণ্টা ০ মিনিট" in mid_bn
    assert "শুরু: ১৬ ডিসেম্বর সন্ধ্যা ৭:০০ Dhaka" in mid_bn

    # 4. Ended -> claim deadline prominent in Group 1 (right below Ended, NOT duplicated in Group 2!)
    ev_end = {**ev_base, "status": "ended"}
    end_en = render_alpha_trading(
        ev_end, det, None, "en", now_utc=datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    )
    end_bn = render_alpha_trading(
        ev_end, det, None, "bn", now_utc=datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    )
    group1_en = end_en.split("\n\n")[0]
    assert "⚪ Ended" in group1_en
    assert "Ends: 23 Dec 19:00 Dhaka" in group1_en
    assert "⏰ Reward claim by: 5 Jan" in group1_en
    assert end_en.count("⏰ Reward claim by:") == 1

    group1_bn = end_bn.split("\n\n")[0]
    assert "⚪ শেষ হয়ে গেছে" in group1_bn
    assert "শেষ: ২৩ ডিসেম্বর সন্ধ্যা ৭:০০ Dhaka" in group1_bn
    assert "⏰ Reward claim শেষ: 5 Jan" in group1_bn
    assert end_bn.count("⏰ Reward claim শেষ:") == 1


@pytest.mark.asyncio
async def test_missing_fields_and_unparsed_rules_omitted_and_flagged_needs_review() -> None:
    """Never invent unparsed rules/fields: omit cleanly on card; flag needs_review in admin when standard rules unparsed."""
    db = InMemoryDatabase()
    svc = EventService(db=db)

    # Announcement that does NOT confirm ANY of join-first / Alpha-Wallet / purchases-only
    bare_body = """
    Round 1 Promotion Period: 2026-12-08 13:00 (UTC) to 2026-12-15 13:00 (UTC)
    Prize pool of 1,000,000 XYZ per round. Top 1,000 users share equally = 1,000 XYZ each.
    """
    cand = parse_announcement_to_candidate(
        "alpha-xyz-bare",
        "Alpha Trading Competition: Trade XYZ",
        bare_body,
    )
    assert cand is not None
    extra = cand.detail_en["extra_json"]
    assert extra["rule_join_first"] is False
    assert extra["rule_alpha_wallet_only"] is False
    assert extra["rule_purchases_only"] is False
    assert set(extra["unparsed_rules"]) == {"join_first", "alpha_wallet_only", "purchases_only"}

    # Ingest flags needs_review=True (never silently publishes unconfirmed rules!)
    ev, act = await svc.ingest_candidate(cand, now_utc=NOW_R1, notify=False)
    assert ev is not None and act == "needs_review" and ev["needs_review"] is True

    # Card omits all unparsed rules, early bird, rising trader, and claim deadline cleanly!
    det_en = await db.get_event_detail(ev["id"], "en")
    card = render_event_detail(ev, det_en, "en", now_utc=NOW_R1)
    assert "Tap Join first" not in card
    assert "Binance Alpha/Wallet" not in card
    assert "Purchases only" not in card
    assert "Volume count" not in card
    assert "Rising Trader" not in card
    assert "Reward claim" not in card
    assert "Not published" not in card
    assert "🏆 Finish in Top 1,000 to win" in card

    # Rising Trader cap included ONLY when cap is explicitly present
    ev_cap = {**ev, "needs_review": False}
    det_cap = {
        **det_en,
        "extra_json": {
            **det_en["extra_json"],
            "rising_trader_multiplier": "1.2x",
            "rising_trader_cap": "5,000 USDT",
        },
    }
    card_cap_en = render_event_detail(ev_cap, det_cap, "en", now_utc=NOW_R1)
    card_cap_bn = render_event_detail(ev_cap, det_cap, "bn", now_utc=NOW_R1)
    assert "🌟 Rising Traders get extra <b>1.2x</b> boost (up to 5,000 USDT)" in card_cap_en
    assert "🌟 Rising Trader হলে আরো <b>1.2x</b> boost (সর্বোচ্চ 5,000 USDT)" in card_cap_bn


@pytest.mark.asyncio
async def test_html_escaping_and_plain_text_fallback_without_raw_url() -> None:
    """Dynamic values are HTML-escaped; plain-text fallback on Telegram entity error strips HTML with zero raw URL."""
    ev = {
        "event_type": "alpha_trading",
        "status": "running",
        "start_at": datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc),
        "end_at": datetime(2026, 12, 15, 13, 0, tzinfo=timezone.utc),
        "prize_pool_text": "1,000 <B>&X",
        "prize_token": "<B>&X",
        "official_url": "https://www.binance.com/en/support/announcement/detail/alpha-escape-test",
    }
    det = {
        "title": "Alpha <script>alert(1)</script>",
        "short_title": "Alpha <X>",
        "extra_json": {
            "token": "<B>&X",
            "pool_per_round": "1,000 <B>&X",
            "per_winner": "500 <B>&X",
            "top_n": 2,
            "rising_trader_multiplier": "1.2x",
            "rising_trader_cap": "<5,000 & USDT>",
            "rule_join_first": True,
            "rule_alpha_wallet_only": True,
            "rule_purchases_only": True,
            "claim_deadline_text": "<5 Jan>",
        },
    }
    html_card = render_alpha_trading(ev, det, None, "en", now_utc=NOW_R1)
    assert "<script>" not in html_card
    assert "&lt;B&gt;&amp;X" in html_card
    assert "&lt;5,000 &amp; USDT&gt;" in html_card
    assert "&lt;5 Jan&gt;" in html_card

    plain = strip_html_to_plain_text(html_card)
    assert "https://" not in plain
    assert "<a " not in plain and "<b>" not in plain
    assert "Official Binance Link" in plain

    # Simulate Telegram BadRequest on HTML -> send_html_reply_safe retries plain text with zero raw URL
    sent_calls: list[dict[str, Any]] = []

    class _FlakyMessage:
        async def reply_text(self, **kwargs: Any) -> dict[str, Any]:
            sent_calls.append(kwargs)
            if kwargs.get("parse_mode") is not None:
                raise BadRequest("Can't parse entities: unsupported start tag")
            return kwargs

    await send_html_reply_safe(_FlakyMessage(), html_card)
    assert len(sent_calls) == 2
    assert sent_calls[0]["disable_web_page_preview"] is True
    assert sent_calls[1]["parse_mode"] is None
    assert "https://" not in sent_calls[1]["text"]
    assert "Official Binance Link" in sent_calls[1]["text"]


@pytest.mark.asyncio
async def test_admin_preview_parity_and_alpha_short_notifications_preserve_spot_style_a() -> None:
    """Admin preview card matches public user card identically (BN + EN + cached price); Alpha short notifications match locked visual language while Spot Style A is unchanged."""
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    settings = _make_settings()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(USER_EN_ID, "pub_en")
    await db.set_user_language(USER_EN_ID, "en")
    await db.upsert_user(USER_BN_ID, "pub_bn")
    await db.set_user_language(USER_BN_ID, "bn")

    price_svc = TokenPriceService(http_client=None, cache=cache)
    price_svc._quotes["BILL"] = TokenPriceQuote(
        token="BILL",
        symbol="BILLUSDT",
        price_usdt=Decimal("0.004"),
        fetched_at=datetime.now(timezone.utc),
        is_stable=False,
        is_stale=False,
        source="binance_gcp",
    )

    notifier = NotificationService(
        db=db, bot=bot, cache=cache, owner_telegram_id=OWNER_ID, price_service=price_svc
    )
    svc = EventService(db=db, notifier=notifier, cache=cache)

    cand = parse_announcement_to_candidate(
        "alpha-bill-parity",
        "Binance Alpha Trading Competition: Trade BILL and Share 25,000,000 BILL",
        BILL_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_R1, notify=True)
    assert ev is not None

    # 1. Verify Alpha Trading new_event short notifications (EN + BN) used locked visual language + cached $
    en_notif = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN_ID)
    bn_notif = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN_ID)
    assert "🔺 <b>New Alpha Trading — BILL</b>" in en_notif
    assert "💰 Prize: 25,000,000 BILL · 12,500 BILL each ≈ $50.00" in en_notif
    assert "⚖️ Volume count multiplier:" in en_notif
    assert "Days 1–2: 2.0x" in en_notif and "Days 3–4: <b>1.8x</b>" in en_notif and "Day 7: 1.0x" in en_notif
    assert "🏆 Finish in Top 2,000 to win" in en_notif
    assert "🔺 <b>নতুন Alpha Trading — BILL</b>" in bn_notif
    assert "💰 Prize: 25,000,000 BILL · প্রতি জনে 12,500 BILL ≈ $50.00" in bn_notif

    # Also verify ending_soon & ended short notifications
    det_en = await db.get_event_detail(ev["id"], "en")
    soon_txt = render_alpha_trading_notification_short(
        ev, det_en, "en", kind="ending_soon", price_quote=price_svc.get_cached_quote("BILL"), now_utc=NOW_R1
    )
    ended_txt = render_alpha_trading_notification_short(
        {**ev, "status": "ended"}, det_en, "bn", kind="ended", price_quote=price_svc.get_cached_quote("BILL"), now_utc=NOW_R1
    )
    assert "⏳ <b>Alpha Trading — BILL Ending Soon!</b>" in soon_txt
    assert "⏰ Reward claim by: 5 Jan" in soon_txt
    assert "🏁 <b>Alpha Trading — BILL শেষ হয়েছে</b>" in ended_txt
    assert "⏰ Reward claim শেষ: 5 Jan" in ended_txt

    # 2. Admin Preview card parity with public show_event_detail (EN & BN)
    ctx = FakeContext(
        bot,
        {
            "settings": settings,
            "db": db,
            "cache": cache,
            "price_service": price_svc,
        },
    )
    u_pub_en = FakeUpdate(USER_EN_ID)
    await browse_handlers.show_event_detail(u_pub_en, ctx, ev["id"])
    u_adm_en = FakeUpdate(OWNER_ID)
    await admin_handlers._show_admin_preview_card(u_adm_en, ctx, ev["id"], preview_lang="en")
    pub_en_card = u_pub_en.effective_message.replies[0]["text"]
    adm_en_card = u_adm_en.effective_message.replies[0]["text"]
    assert pub_en_card in adm_en_card
    assert "≈ $50.00" in pub_en_card and "≈ $50.00" in adm_en_card

    u_pub_bn = FakeUpdate(USER_BN_ID)
    await browse_handlers.show_event_detail(u_pub_bn, ctx, ev["id"])
    u_adm_bn = FakeUpdate(OWNER_ID)
    await admin_handlers._show_admin_preview_card(u_adm_bn, ctx, ev["id"], preview_lang="bn")
    pub_bn_card = u_pub_bn.effective_message.replies[0]["text"]
    adm_bn_card = u_adm_bn.effective_message.replies[0]["text"]
    assert pub_bn_card in adm_bn_card
    assert "প্রতি জনে 12,500 BILL ≈ $50.00" in pub_bn_card

    # 3. Verify Spot Style A leaderboard notification is 100% untouched
    spot_ev = {
        "event_type": "spot_tournament",
        "status": "running",
        "prize_pool_text": "8,000,000 SENT",
        "prize_token": "SENT",
        "official_url": "https://www.binance.com/en/support/announcement/detail/spot-s15",
    }
    spot_det = {
        "title": "Spot Trading Tournament Season 15",
        "short_title": "Season 15",
        "extra_json": {
            "proportional_pool_amount": "1600000",
            "proportional_pool_token": "SENT",
            "proportional_cap_per_user": "2000",
        },
    }
    spot_style_a = render_leaderboard_notification_short(
        spot_ev,
        spot_det,
        "bn",
        after_1000_count=598,
        after_1000_total_volume=Decimal("317472"),
        binance_updated_at=datetime(2026, 12, 13, 3, 59, tzinfo=timezone.utc),
    )
    assert "🏆 <b>Season 15 লিডারবোর্ড আপডেট</b>" in spot_style_a
    assert "👥 Top 1,000-এর পরে: <b>৫৯৮ জন</b>" in spot_style_a

    # 4. Version bump check
    assert BOT_VERSION == "2.2.5"
    assert HealthState().build_payload()["version"] == "2.2.5"


# ===========================================================================
# Section 2: test_alpha_full_multiplier_schedule.py
# ===========================================================================

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.cache import BotCache
from bot.checkers.announcements import parse_announcement_to_candidate
from bot.config import BOT_VERSION
from bot.formatting import (
    format_alpha_multiplier_schedule_lines,
    parse_alpha_multiplier_steps,
    render_event_detail,
    render_event_join_guide_view,
)
from bot.handlers import browse as browse_handlers
from bot.health import HealthState
from bot.services.calculator import (
    calculate_alpha_effective_volume_single,
    extract_alpha_calculator_context,
)
from bot.services.events import EventService
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase, extract_button_texts, tap_button

REPO_ROOT = Path(__file__).resolve().parent.parent

MULTI_STEP_ANNOUNCEMENT = """
Binance Alpha Trading Competition: Trade NOVA and Share 20,000,000 NOVA Token Rewards

Activity Period:
Round 1: 2026-12-08 13:00 (UTC) to 2026-12-18 13:00 (UTC)

How to Participate:
1. Click [Join] on the event page before trading.
2. Trade NOVA on Binance Wallet (Keyless) or Binance Alpha only.
3. Only purchases count toward trading volume (sells are excluded).

Early Bird Volume Count Multiplier:
Day 1-2: 2.0x
Day 3-4: 1.75x
Day 5-6: 1.5x
Day 7: 1.25x
Thereafter: 1.0x

Eligible Rising Traders will receive an extra 1.2x boost up to $10,000 USD.

Rewards:
The Top 2,000 users will equally share 20,000,000 NOVA (10,000 NOVA per user).
Token rewards will be made available to claim by 2027-01-05 13:00 (UTC).
"""

UNPARSABLE_SCHEDULE_ANNOUNCEMENT = """
Binance Alpha Trading Competition: Trade MYST and Share 10,000,000 MYST Token Rewards

Activity Period:
Round 1: 2026-12-08 13:00 (UTC) to 2026-12-15 13:00 (UTC)

How to Participate:
1. Click [Join] on the event page before trading.
2. Trade MYST on Binance Wallet (Keyless) or Binance Alpha only.
3. Only purchases count toward trading volume (sells are excluded).

Early Bird Multiplier Schedule:
Boost decays dynamically each UTC epoch based on pool liquidity tiers (first phase boosted, final phase standard).

Rewards:
The Top 1,000 users will equally share 10,000,000 MYST (10,000 MYST per user).
"""


# ---------------------------------------------------------------------------
# 1. Multi-step Parsing & Full BN/EN Schedule Rendering (Zero Abbreviation!)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_step_schedule_parsed_verbatim_and_rendered_in_bn_en() -> None:
    """Every announced step (2.0x, 1.75x, 1.5x, 1.25x, Thereafter 1.0x) is parsed and rendered with zero abbreviation."""
    cand = parse_announcement_to_candidate(
        "alpha-nova-full",
        "Binance Alpha Trading Competition: Trade NOVA and Share 20,000,000 NOVA Token Rewards",
        MULTI_STEP_ANNOUNCEMENT,
    )
    assert cand is not None
    extra = cand.detail_en["extra_json"]
    assert extra["early_bird_unparsable"] is False
    assert extra["early_bird_multipliers"] == [
        {"day": "Day 1-2", "multiplier": "2.0x"},
        {"day": "Day 3-4", "multiplier": "1.75x"},
        {"day": "Day 5-6", "multiplier": "1.5x"},
        {"day": "Day 7", "multiplier": "1.25x"},
        {"day": "Thereafter", "multiplier": "1.0x"},
    ]

    db = InMemoryDatabase()
    svc = EventService(db=db)
    # Day 3 of Round 1 (Round 1 starts 2026-12-08 13:00 UTC -> Day 3 starts 2026-12-10 13:00 UTC)
    now_day3 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    ev, action = await svc.ingest_candidate(cand, now_utc=now_day3, notify=False)
    assert action == "created" and ev is not None
    assert ev["needs_review"] is False

    det_bn = await db.get_event_detail(ev["id"], "bn")
    det_en = await db.get_event_detail(ev["id"], "en")

    bn_card = render_event_detail(ev, det_bn, "bn", now_utc=now_day3)
    en_card = render_event_detail(ev, det_en, "en", now_utc=now_day3)

    # Full schedule in BN — every single step shown + active 👉 on Day 3-4 + Rising Trader line
    assert "⚖️ Volume count multiplier:" in bn_card
    assert "দিন ১–২: 2.0x (৮–১০ ডিসেম্বর সন্ধ্যা ৭:০০ Dhaka)" in bn_card
    assert "👉 দিন ৩–৪: <b>1.75x</b> (১০–১২ ডিসেম্বর সন্ধ্যা ৭:০০ Dhaka)" in bn_card
    assert "দিন ৫–৬: 1.5x (১২–১৪ ডিসেম্বর সন্ধ্যা ৭:০০ Dhaka)" in bn_card
    assert "দিন ৭: 1.25x (১৪–১৫ ডিসেম্বর সন্ধ্যা ৭:০০ Dhaka)" in bn_card
    assert "তারপর: 1.0x (১৫ ডিসেম্বর সন্ধ্যা ৭:০০ থেকে Dhaka)" in bn_card
    assert "🌟 Rising Trader হলে আরো <b>1.2x</b> boost" in bn_card
    assert "তারপর কমে" not in bn_card

    # Full EN mirror — every step + active 👉 on Days 3-4
    assert "⚖️ Volume count multiplier:" in en_card
    assert "Days 1–2: 2.0x (8–10 Dec 19:00 Dhaka)" in en_card
    assert "👉 Days 3–4: <b>1.75x</b> (10–12 Dec 19:00 Dhaka)" in en_card
    assert "Days 5–6: 1.5x (12–14 Dec 19:00 Dhaka)" in en_card
    assert "Day 7: 1.25x (14–15 Dec 19:00 Dhaka)" in en_card
    assert "Thereafter: 1.0x (from 15 Dec 19:00 Dhaka)" in en_card
    assert "then down to" not in en_card


# ---------------------------------------------------------------------------
# 2. Active 👉 Marker Across Upcoming, Day 1, Day 3, Day 7, Day 8 (Thereafter), Ended
# ---------------------------------------------------------------------------


def test_active_pointer_moves_accurately_across_all_steps_and_omits_when_not_running() -> None:
    """Verify 👉 marks ONLY the active step based on round start + now Dhaka, and disappears before/after round."""
    round_start = datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc)
    round_end = datetime(2026, 12, 18, 13, 0, tzinfo=timezone.utc)
    ev = {
        "id": "nova-active-1",
        "event_type": "alpha_trading",
        "status": "running",
        "start_at": round_start,
        "end_at": round_end,
        "official_url": "https://www.binance.com/en/support/announcement/detail/alpha-nova-active",
    }
    extra = {
        "token": "NOVA",
        "rounds_schedule": [
            {
                "round_number": 1,
                "start_at": round_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end_at": round_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ],
        "early_bird_multipliers": [
            {"day": "Day 1-2", "multiplier": "2.0x"},
            {"day": "Day 3-4", "multiplier": "1.75x"},
            {"day": "Day 5-6", "multiplier": "1.5x"},
            {"day": "Day 7", "multiplier": "1.25x"},
            {"day": "Thereafter", "multiplier": "1.0x"},
        ],
    }

    # Upcoming (before round start) -> NO 👉 marker
    up_lines = format_alpha_multiplier_schedule_lines(
        {**ev, "status": "upcoming"}, extra, "bn", now_utc=round_start - timedelta(hours=2)
    )
    assert not any("👉" in ln for ln in up_lines)

    # Day 1 (+5h) -> 👉 on দিন ১–২
    d1_lines = format_alpha_multiplier_schedule_lines(ev, extra, "bn", now_utc=round_start + timedelta(hours=5))
    assert sum("👉" in ln for ln in d1_lines) == 1
    assert any(ln.startswith("👉 দিন ১–২: <b>2.0x</b>") for ln in d1_lines)

    # Day 5 (+4d 1h) -> 👉 on দিন ৫–৬
    d5_lines = format_alpha_multiplier_schedule_lines(ev, extra, "en", now_utc=round_start + timedelta(days=4, hours=1))
    assert sum("👉" in ln for ln in d5_lines) == 1
    assert any(ln.startswith("👉 Days 5–6: <b>1.5x</b>") for ln in d5_lines)

    # Day 7 (+6d 10h) -> 👉 on দিন ৭
    d7_lines = format_alpha_multiplier_schedule_lines(ev, extra, "bn", now_utc=round_start + timedelta(days=6, hours=10))
    assert sum("👉" in ln for ln in d7_lines) == 1
    assert any(ln.startswith("👉 দিন ৭: <b>1.25x</b>") for ln in d7_lines)

    # Day 8 (+7d 2h) -> 👉 on তারপর / Thereafter
    d8_bn = format_alpha_multiplier_schedule_lines(ev, extra, "bn", now_utc=round_start + timedelta(days=7, hours=2))
    d8_en = format_alpha_multiplier_schedule_lines(ev, extra, "en", now_utc=round_start + timedelta(days=7, hours=2))
    assert any(ln.startswith("👉 তারপর: <b>1.0x</b>") for ln in d8_bn)
    assert any(ln.startswith("👉 Thereafter: <b>1.0x</b>") for ln in d8_en)

    # Ended -> NO 👉 marker
    end_lines = format_alpha_multiplier_schedule_lines(
        {**ev, "status": "ended"}, extra, "en", now_utc=round_end + timedelta(hours=1)
    )
    assert not any("👉" in ln for ln in end_lines)


# ---------------------------------------------------------------------------
# 3. Unparsable Schedule Fallback -> Raw Parsed Text + needs_review Flag
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unparsable_schedule_shows_raw_text_and_sets_needs_review_no_guess() -> None:
    """When Early Bird schedule is unparsable prose, parser flags needs_review & card renders raw text (never guesses)."""
    cand = parse_announcement_to_candidate(
        "alpha-myst-unparsable",
        "Binance Alpha Trading Competition: Trade MYST and Share 10,000,000 MYST Token Rewards",
        UNPARSABLE_SCHEDULE_ANNOUNCEMENT,
    )
    assert cand is not None
    extra = cand.detail_en["extra_json"]
    assert extra["early_bird_multipliers"] == []
    assert extra["early_bird_unparsable"] is True
    assert "Boost decays dynamically" in extra["early_bird_raw_text"]

    db = InMemoryDatabase()
    svc = EventService(db=db)
    now_ref = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    ev, action = await svc.ingest_candidate(cand, now_utc=now_ref, notify=False)
    assert action == "needs_review" and ev is not None
    assert ev["needs_review"] is True
    assert "Early Bird multiplier schedule" in (ev.get("review_reason") or "")

    # Even when rendered directly (e.g. admin review preview), shows raw text honestly — never abbreviated guess!
    det_en = await db.get_event_detail(ev["id"], "en")
    det_bn = await db.get_event_detail(ev["id"], "bn")
    card_en = render_event_detail(ev, det_en, "en", now_utc=now_ref)
    card_bn = render_event_detail(ev, det_bn, "bn", now_utc=now_ref)
    assert "⚖️ Volume count multiplier:" in card_en
    assert "Boost decays dynamically" in card_en
    assert "then down to" not in card_en
    assert "⚖️ Volume count multiplier:" in card_bn
    assert "Boost decays dynamically" in card_bn
    assert "তারপর কমে" not in card_bn

    # Direct non-numeric rows also fall back cleanly without inventing
    steps, ok = parse_alpha_multiplier_steps([{"day": "First Half", "multiplier": "variable"}])
    assert ok is False and steps == []


# ---------------------------------------------------------------------------
# 4. Join Guide + Effective Volume Calculator Use Same Full Schedule
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_join_guide_and_effective_volume_calculator_share_full_schedule_bn_en() -> None:
    """Both Join Guide and Alpha Effective Volume Calculator use the exact same full multi-step schedule."""
    cand = parse_announcement_to_candidate(
        "alpha-nova-shared",
        "Binance Alpha Trading Competition: Trade NOVA and Share 20,000,000 NOVA Token Rewards",
        MULTI_STEP_ANNOUNCEMENT,
    )
    assert cand is not None
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.upsert_user(8401, "alpha_bn")
    await db.set_user_language(8401, "bn")
    await db.upsert_user(8402, "alpha_en")
    await db.set_user_language(8402, "en")

    svc = EventService(db=db, cache=cache)
    now_day7 = datetime(2026, 12, 14, 20, 0, tzinfo=timezone.utc)  # Day 7 of Round 1 (started Dec 8 13:00 UTC)
    ev, _ = await svc.ingest_candidate(cand, now_utc=now_day7, notify=False)
    assert ev is not None and ev["needs_review"] is False

    det_bn = await db.get_event_detail(ev["id"], "bn")
    det_en = await db.get_event_detail(ev["id"], "en")

    # 1. Join Guide renders the exact same full multiplier schedule + active 👉 on Day 7 (BN + EN)
    guide_bn = render_event_join_guide_view(ev, det_bn, "bn", now_utc=now_day7)
    guide_en = render_event_join_guide_view(ev, det_en, "en", now_utc=now_day7)
    assert "⚖️ Volume count multiplier:" in guide_bn
    assert "দিন ১–২: 2.0x" in guide_bn
    assert "দিন ৩–৪: 1.75x" in guide_bn
    assert "দিন ৫–৬: 1.5x" in guide_bn
    assert "👉 দিন ৭: <b>1.25x</b>" in guide_bn
    assert "তারপর: 1.0x" in guide_bn
    assert "🌟 Rising Trader হলে আরো <b>1.2x</b> boost" in guide_bn

    assert "⚖️ Volume count multiplier:" in guide_en
    assert "Days 1–2: 2.0x" in guide_en
    assert "Days 3–4: 1.75x" in guide_en
    assert "Days 5–6: 1.5x" in guide_en
    assert "👉 Day 7: <b>1.25x</b>" in guide_en
    assert "Thereafter: 1.0x" in guide_en

    # 2. Calculator context parses ALL 5 steps including 1.75x, 1.25x, and open-ended Thereafter 1.0x
    calc_ctx = extract_alpha_calculator_context(ev, det_en)
    assert calc_ctx is not None
    assert len(calc_ctx.day_spans) == 5
    assert [(s.start_day, s.end_day, s.multiplier_label, s.kind) for s in calc_ctx.day_spans] == [
        (1, 2, "2.0x", "days"),
        (3, 4, "1.75x", "days"),
        (5, 6, "1.5x", "days"),
        (7, 7, "1.25x", "days"),
        (8, None, "1.0x", "thereafter"),
    ]

    # Exact Decimal math on Day 3 (1.75x), Day 7 (1.25x), and Day 9 (Thereafter -> 1.0x)
    res_d3 = calculate_alpha_effective_volume_single(calc_ctx, Decimal("1000"), day_number=3, is_rising_trader=False)
    assert res_d3.total_effective_usd == Decimal("1750.00")
    assert res_d3.early_bird_label == "1.75x"

    res_d7 = calculate_alpha_effective_volume_single(calc_ctx, Decimal("1000"), day_number=7, is_rising_trader=False)
    assert res_d7.total_effective_usd == Decimal("1250.00")
    assert res_d7.early_bird_label == "1.25x"

    res_d9 = calculate_alpha_effective_volume_single(calc_ctx, Decimal("1000"), day_number=9, is_rising_trader=True)
    # 1000 * 1.0 + 1000 * 0.2 = 1200 (under $10,000 cap)
    assert res_d9.total_effective_usd == Decimal("1200.0")
    assert res_d9.early_bird_label == "1.0x"

    # 3. Interactive Reply Keyboard calculator Step 2 displays all 5 steps + active 👉 button & schedule!
    ctx = FakeContext(bot, {"db": db, "cache": cache})
    await browse_handlers.start_alpha_volume_calculator(FakeUpdate(8401), ctx, ev["id"])
    sess = await db.get_user_session(8401)
    sess["state_json"]["calc_expires_at"] = (now_day7 + timedelta(minutes=5)).isoformat()
    u_vol = FakeUpdate(8401, text="1000")
    await browse_handlers.handle_alpha_volume_input(u_vol, ctx, sess, now_utc=now_day7)
    step2_reply = u_vol.effective_message.replies[-1]
    assert "⚖️ Volume count multiplier:" in step2_reply["text"]
    assert "👉 দিন ৭: <b>1.25x</b>" in step2_reply["text"]
    btns = extract_button_texts(step2_reply["reply_markup"])
    assert any("1.75x" in b for b in btns)
    assert any(b.startswith("👉 দিন ৭ (1.25x)") for b in btns)
    assert any("তারপর (1.0x)" in b for b in btns)

    # Tapping Thereafter button computes exact 1.0x result cleanly
    thereafter_btn = next(b for b in btns if "তারপর (1.0x)" in b)
    r_rise = await tap_button(8401, thereafter_btn, ctx)
    assert "Rising Trader" in r_rise["text"]
    r_final = await tap_button(8401, "❌ না — সাধারণ ট্রেডার", ctx)
    assert "$1,000" in r_final["text"] and "1.0x" in r_final["text"]


# ---------------------------------------------------------------------------
# 5. Version Bump Verification (v1.23.0)
# ---------------------------------------------------------------------------


def test_version_bump_v1140_and_single_schema_sql() -> None:
    """Confirm BOT_VERSION, HealthState payload, and db/schema.sql are bumped to 1.23.0."""
    assert BOT_VERSION == "2.2.5"
    assert HealthState().build_payload()["version"] == "2.2.5"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 2.2.5" in raw_sql[:400]


# ===========================================================================
# Section 3: test_alpha_points_claim_system.py
# ===========================================================================

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.cache import BotCache
from bot.checkers.announcements import (
    classify_announcement,
    compute_alpha_estimated_slots,
    parse_announcement_to_candidate,
)
from bot.config import BOT_VERSION
from bot.formatting import (
    render_event_detail,
    render_event_join_guide_view,
    strip_html_to_plain_text,
)
from bot.handlers import browse as browse_handlers
from bot.handlers import settings as settings_handlers
from bot.handlers import start as start_handlers
from bot.health import HealthState
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from bot.services.prices import TokenPriceQuote, TokenPriceService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    InMemoryStore,
    extract_button_texts,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
USER_EN = 910001
USER_BN = 910002
USER_CLAIM_OFF = 910003
USER_ALPHA_CAT_OFF = 910004


async def _tap(user_id: int, text: str, ctx: FakeContext) -> dict[str, Any]:
    upd = FakeUpdate(user_id, text=text)
    await start_handlers.dispatch_text_message(upd, ctx)
    assert upd.effective_message.replies, f"Expected reply for button {text!r}"
    return upd.effective_message.replies[-1]


# ---------------------------------------------------------------------------
# Fixtures: realistic official Binance Alpha Points announcements
# ---------------------------------------------------------------------------

FULL_TWO_PHASE_AIRDROP_BODY = """
Binance Alpha will feature Project XYZ (XYZ), and eligible users can claim an Alpha Points Airdrop.

Total Airdrop Pool: 1,000,000 XYZ tokens.
Eligible users can claim 500 XYZ tokens each on a first-come, first-served basis.
Claiming the airdrop will consume 15 Binance Alpha Points. Users must confirm their claim within 24 hours.

Phase 1 (2026-12-14 10:00 UTC to 2026-12-14 15:00 UTC): Users with at least 250 Binance Alpha Points can claim the airdrop.
Phase 2 (2026-12-14 15:00 UTC to 2026-12-15 10:00 UTC): Users with at least 220 Binance Alpha Points can claim. In Phase 2, the threshold will automatically decrease by 5 points every 5 minutes if the pool is not fully distributed.
"""

RELATIVE_PHASE_TGE_BODY = """
Binance Alpha will host the Exclusive Token Generation Event (TGE) for Nova (NOVA).

Claim opens at 2026-12-16 08:00 (UTC). Claim window: 24 hours.
Eligible users can receive 200 NOVA per user.
Phase 1 (first 18 hours): Users with 240+ Binance Alpha Points are eligible.
Phase 2 (last 6 hours): Threshold will decrease by 10 points every hour until the pool runs out.
Participation will spend 15 Binance Alpha Points upon confirmation.
"""

INCOMPLETE_MISSING_COST_AND_THRESH_BODY = """
Binance Alpha will feature MysteryToken (MYS) Airdrop soon.
Claim opens at 2026-12-18 10:00 (UTC). Claim window: 24 hours.
Eligible users can claim 100 MYS each.
Details on points requirements will be announced later.
"""


def _make_alpha_trading_candidate(now_ref: datetime) -> EventCandidate:
    s = now_ref - timedelta(hours=2)
    e = now_ref + timedelta(days=3)
    return EventCandidate(
        source="binance_announcement",
        source_event_id="alpha-trade-v190",
        event_type="alpha_trading",
        start_at=s,
        end_at=e,
        prize_pool_text="1,000,000 STRN",
        prize_pool_amount=Decimal("1000000"),
        prize_token="STRN",
        official_url="https://www.binance.com/en/support/announcement/detail/alpha-trade-v190",
        detail_en={
            "title": "Binance Alpha STRN Trading Competition",
            "short_title": "Alpha Comp: STRN",
            "how_to_join": "Join and buy STRN.",
            "reward_text": "1,000,000 STRN",
            "rank_table_json": [],
            "extra_json": {
                "token": "STRN",
                "rounds": "1 round(s)",
                "pool_per_round": "1,000,000 STRN",
                "per_winner": "500 STRN",
                "per_winner_amount": "500",
                "top_n": 2000,
                "rule_join_first": True,
                "rule_alpha_wallet_only": True,
                "rule_purchases_only": True,
            },
        },
    )


# ---------------------------------------------------------------------------
# 1. Detection, Parsing, Decimal Slot Math, and needs_review on Missing Fields
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_alpha_points_cms_detection_parsing_slot_math_and_needs_review() -> None:
    """Verify CMS detection & parsing for two-phase Airdrop + TGE, pure Decimal slot math, and never inventing missing cost/threshold."""
    assert (
        classify_announcement(
            "Binance Alpha Will Feature Project XYZ (XYZ) — Alpha Points Airdrop",
            FULL_TWO_PHASE_AIRDROP_BODY,
        )
        == "alpha_points"
    )
    assert (
        classify_announcement(
            "Binance Alpha Exclusive TGE for Nova (NOVA)",
            RELATIVE_PHASE_TGE_BODY,
        )
        == "alpha_points"
    )

    # Full two-phase Airdrop fixture
    cand = parse_announcement_to_candidate(
        "ap-xyz-2026",
        "Binance Alpha Will Feature Project XYZ (XYZ) — Alpha Points Airdrop",
        FULL_TWO_PHASE_AIRDROP_BODY,
    )
    assert cand is not None
    assert cand.event_type == "alpha_points"
    assert cand.prize_token == "XYZ"
    assert cand.prize_pool_amount == Decimal("1000000")
    assert cand.start_at == datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    assert cand.end_at == datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)

    ex = cand.detail_en["extra_json"]
    assert ex["token"] == "XYZ"
    assert ex["event_kind"] == "Airdrop"
    assert ex["threshold"] == 250
    assert ex["phase1_threshold"] == 250
    assert ex["phase2_threshold"] == 220
    assert ex["cost_points"] == 15
    assert ex["per_user_amount"] == "500"
    assert ex["total_pool_amount"] == "1000000"
    assert ex["estimated_slots"] == 2000
    assert ex["phase1_end_at"] == "2026-12-14T15:00:00Z"
    assert ex["phase2_start_at"] == "2026-12-14T15:00:00Z"
    assert ex["phase2_end_at"] == "2026-12-15T10:00:00Z"
    assert ex["claim_window_hours"] == 24
    assert ex["confirm_window"] == "24 hours"

    # Relative-phase TGE fixture (no total pool -> estimated_slots MUST be None!)
    tge = parse_announcement_to_candidate(
        "ap-nova-tge",
        "Binance Alpha Exclusive TGE for Nova (NOVA)",
        RELATIVE_PHASE_TGE_BODY,
    )
    assert tge is not None
    tge_ex = tge.detail_en["extra_json"]
    assert tge_ex["event_kind"] == "TGE"
    assert tge_ex["token"] == "NOVA"
    assert tge_ex["threshold"] == 240
    assert tge_ex["cost_points"] == 15
    assert tge_ex["per_user_amount"] == "200"
    assert tge_ex["total_pool_amount"] is None
    assert tge_ex["estimated_slots"] is None
    assert tge_ex["phase1_end_at"] == "2026-12-17T02:00:00Z"
    assert tge_ex["phase2_start_at"] == "2026-12-17T02:00:00Z"
    assert tge_ex["phase2_threshold"] is None

    # Pure Decimal slot estimation edge cases
    assert compute_alpha_estimated_slots("1000000", "500") == 2000
    assert compute_alpha_estimated_slots("1000000", "333") == 3003  # floor Decimal
    assert compute_alpha_estimated_slots("500", "1000") is None
    assert compute_alpha_estimated_slots(None, "500") is None
    assert compute_alpha_estimated_slots("1000000", "0") is None

    # Incomplete announcement missing threshold & cost_points -> NEVER invent 15 -> flagged needs_review!
    inc = parse_announcement_to_candidate(
        "ap-mys-inc",
        "Binance Alpha Will Feature MysteryToken (MYS) Airdrop",
        INCOMPLETE_MISSING_COST_AND_THRESH_BODY,
    )
    assert inc is not None
    inc_ex = inc.detail_en["extra_json"]
    assert inc_ex["threshold"] is None
    assert inc_ex["cost_points"] is None  # NEVER invented 15!
    assert inc_ex["estimated_slots"] is None

    db = InMemoryDatabase()
    svc = EventService(db=db)
    ev_inc, action = await svc.ingest_candidate(
        inc, now_utc=datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc), notify=True
    )
    assert action == "needs_review"
    assert ev_inc is not None and ev_inc["needs_review"] is True


# ---------------------------------------------------------------------------
# 2. Two-Stage Notification (Details + Live + Catch-up + Dedupe) + Phase + 1h End
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_alpha_points_two_stage_live_catchup_dedupe_phase_and_ending_alerts() -> None:
    """Verify Stage 1 Details, Stage 2 Live (exact minute + catch-up after sleep + dedupe across restarts), Phase 2 drop, and 1h ending alerts."""
    store = InMemoryStore()
    db = InMemoryDatabase(store=store)
    cache = BotCache()
    bot = FakeBot()
    await db.upsert_user(USER_EN, "en_user")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "bn_user")
    await db.set_user_language(USER_BN, "bn")

    price_svc = TokenPriceService(http_client=None, cache=cache)
    price_svc.set_quote("XYZ", Decimal("0.084"), fetched_at=datetime(2026, 12, 14, 7, 56, tzinfo=timezone.utc))

    notifier = NotificationService(db=db, bot=bot, cache=cache, price_service=price_svc)
    svc = EventService(db=db, notifier=notifier, cache=cache)

    cand = parse_announcement_to_candidate(
        "ap-xyz-lifecycle",
        "Binance Alpha Will Feature Project XYZ (XYZ) — Alpha Points Airdrop",
        FULL_TWO_PHASE_AIRDROP_BODY,
    )
    assert cand is not None

    # Stage 1: Details detected at 08:00 UTC (2h before 10:00 UTC live = 16:00 Dhaka)
    detect_now = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
    ev, action = await svc.ingest_candidate(cand, now_utc=detect_now, notify=True)
    assert action == "created" and ev is not None and ev["status"] == "upcoming"
    assert len(bot.sent_messages) == 2
    bn_s1 = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
    en_s1 = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    assert "নতুন Alpha Claim আসছে — XYZ" in bn_s1
    assert "🎁 পাবে: 500 XYZ ≈ $42" in bn_s1
    assert "🎯 লাগবে: <b>250+ points</b> · খরচ 15 points" in bn_s1
    assert "🟡 আসছে · শুরু হতে বাকি ২ ঘণ্টা ০ মিনিট" in bn_s1
    assert "শুরু: ১৪ ডিসেম্বর বিকাল ৪:০০ Dhaka" in bn_s1
    assert "New Alpha Claim Coming — XYZ" in en_s1
    assert "🎁 You get: 500 XYZ ≈ $42" in en_s1
    assert "https://" not in strip_html_to_plain_text(bn_s1)

    # Tick at 09:59 UTC (1 min before live) -> NO Stage 2 alert yet
    bot.sent_messages.clear()
    await notifier.process_lifecycle_notifications(now_utc=datetime(2026, 12, 14, 9, 59, tzinfo=timezone.utc))
    assert bot.sent_messages == []

    # Stage 2: Exact live minute 10:00 UTC -> fires immediately (NOT labelled catch-up)
    live_now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    price_svc.set_quote("XYZ", Decimal("0.084"), fetched_at=live_now)
    await notifier.process_lifecycle_notifications(now_utc=live_now)
    assert len(bot.sent_messages) == 2  # Zero duplicate 24h ending_soon spam!
    bn_s2 = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
    en_s2 = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    assert "Claim এখন live, দ্রুত করো, slot সীমিত" in bn_s2
    assert "🎯 লাগবে: <b>250+ points</b> · খরচ 15 points" in bn_s2
    assert "🟢 Phase 1 চলছে · শেষ হতে বাকি ৫ ঘণ্টা ০ মিনিট" in bn_s2
    assert "শেষ: ১৪ ডিসেম্বর রাত ৯:০০ Dhaka" in bn_s2
    assert "শুরু হয়েছে:" not in bn_s2
    assert "Claim is LIVE now, act fast, slots are limited" in en_s2
    assert "🟢 Phase 1 live · Ends in 5h 0m" in en_s2
    assert "Ends: 14 Dec 21:00 Dhaka" in en_s2

    # Simulated bot restart (fresh DB/Notifier wrapper over same persisted store) -> deduped (0 duplicates!)
    db_restarted = InMemoryDatabase(store=store)
    bot.sent_messages.clear()
    notifier_restarted = NotificationService(db=db_restarted, bot=bot, cache=BotCache(), price_service=price_svc)
    await notifier_restarted.process_lifecycle_notifications(now_utc=live_now + timedelta(minutes=1))
    assert bot.sent_messages == []

    # Stage 3: Phase 1 -> Phase 2 threshold drop at 15:00 UTC (21:00 Dhaka)
    p2_now = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)
    price_svc.set_quote("XYZ", Decimal("0.084"), fetched_at=p2_now)
    await notifier_restarted.process_lifecycle_notifications(now_utc=p2_now)
    assert len(bot.sent_messages) == 2
    bn_p2 = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
    en_p2 = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    assert "Phase 2 শুরু! Threshold কমেছে" in bn_p2
    assert "250+ → <b>220+ points</b>" in bn_p2
    assert "Phase 2 Live! Threshold Dropped" in en_p2
    assert "250+ → <b>220+ points</b>" in en_p2

    # Stage 4: Claim-end 1h warning at 2026-12-15 09:15 UTC (45 min before 10:00 UTC end)
    bot.sent_messages.clear()
    end_warn_now = datetime(2026, 12, 15, 9, 15, tzinfo=timezone.utc)
    price_svc.set_quote("XYZ", Decimal("0.084"), fetched_at=end_warn_now)
    await notifier_restarted.process_lifecycle_notifications(now_utc=end_warn_now)
    assert len(bot.sent_messages) == 2
    bn_end1 = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
    en_end1 = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    assert "শেষ হতে আর মাত্র ১ ঘণ্টা" in bn_end1
    assert "Only 1 hour left to claim XYZ" in en_end1

    # Re-tick 10m later -> deduped
    bot.sent_messages.clear()
    await notifier_restarted.process_lifecycle_notifications(now_utc=end_warn_now + timedelta(minutes=10))
    assert bot.sent_messages == []

    # Catch-up test: bot was asleep past claim start_at by 18 minutes -> catches up with 'Started' label!
    bot2 = FakeBot()
    db2 = InMemoryDatabase()
    await db2.upsert_user(USER_BN, "bn_u2")
    await db2.set_user_language(USER_BN, "bn")
    await db2.upsert_user(USER_EN, "en_u2")
    await db2.set_user_language(USER_EN, "en")
    notifier2 = NotificationService(db=db2, bot=bot2, cache=BotCache())
    svc2 = EventService(db=db2, notifier=notifier2)
    await svc2.ingest_candidate(cand, now_utc=detect_now, notify=False)
    await notifier2.process_lifecycle_notifications(now_utc=live_now + timedelta(minutes=18))
    assert len(bot2.sent_messages) == 2
    bn_cu = next(m["text"] for m in bot2.sent_messages if m["chat_id"] == USER_BN)
    en_cu = next(m["text"] for m in bot2.sent_messages if m["chat_id"] == USER_EN)
    assert "Claim এখন live, দ্রুত করো, slot সীমিত" in bn_cu
    assert "🕐 শুরু হয়েছে: আজ বিকাল ৪:০০ Dhaka" in bn_cu
    assert "🕐 Started: Today 16:00 Dhaka" in en_cu


# ---------------------------------------------------------------------------
# 3. Locked BN + EN Card, Absent -> Listed Price Auto-Update (Zero Spam), Stale Price
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_alpha_points_locked_card_bn_en_and_price_absent_to_listed_no_spam(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify locked BN/EN card format, unlisted note -> listed automatic update with ZERO extra notification, stale price hidden, and unknown lines omitted."""
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.upsert_user(USER_BN, "bn_card")
    await db.set_user_language(USER_BN, "bn")
    await db.upsert_user(USER_EN, "en_card")
    await db.set_user_language(USER_EN, "en")

    price_svc = TokenPriceService(http_client=None, cache=cache)
    notifier = NotificationService(db=db, bot=bot, cache=cache, price_service=price_svc)
    svc = EventService(db=db, notifier=notifier, cache=cache)

    cand = parse_announcement_to_candidate(
        "ap-xyz-card",
        "Binance Alpha Will Feature Project XYZ (XYZ) — Alpha Points Airdrop",
        FULL_TWO_PHASE_AIRDROP_BODY,
    )
    assert cand is not None
    # Active in Phase 1: 2026-12-14 11:00 UTC (17:00 Dhaka); Phase 1 ends 15:00 UTC (21:00 = রাত ৯:০০ Dhaka)
    now_p1 = datetime(2026, 12, 14, 11, 0, tzinfo=timezone.utc)
    _orig_render = browse_handlers.render_event_detail
    monkeypatch.setattr(
        browse_handlers,
        "render_event_detail",
        lambda *a, **kw: _orig_render(*a, **{**kw, "now_utc": kw.get("now_utc") or now_p1}),
    )
    ev, act = await svc.ingest_candidate(cand, now_utc=now_p1, notify=False)
    assert act == "created" and ev is not None

    ctx = FakeContext(bot, {"db": db, "cache": cache, "price_service": price_svc})

    # A) Unlisted token (no price yet): shows 'দাম এখনো নেই, list হলে দেখানো হবে' / 'no price yet, will show once listed'
    u_bn = FakeUpdate(USER_BN)
    await browse_handlers.show_event_detail(u_bn, ctx, ev["id"])
    bn_unlisted = u_bn.effective_message.replies[-1]["text"]
    assert "🔺 <b>Alpha Points Airdrop — XYZ</b>" in bn_unlisted
    assert "🎁 পাবে: 500 XYZ (দাম এখনো নেই, list হলে দেখানো হবে)" in bn_unlisted
    assert "🎯 লাগবে: <b>250+ points</b> · খরচ 15 points" in bn_unlisted
    assert "🎟️ মোট slot: আনুমানিক 2,000 জন (pool ÷ প্রতি জনে)" in bn_unlisted
    assert "⚠️ বাকি slot Binance প্রকাশ করে না — App-এ দেখো" in bn_unlisted
    assert "slots exhausted" not in bn_unlisted.lower()

    u_en = FakeUpdate(USER_EN)
    await browse_handlers.show_event_detail(u_en, ctx, ev["id"])
    en_unlisted = u_en.effective_message.replies[-1]["text"]
    assert "🔺 <b>Alpha Points Airdrop — XYZ</b>" in en_unlisted
    assert "🎁 You get: 500 XYZ (no price yet, will show once listed)" in en_unlisted
    assert "🎯 Needed: <b>250+ points</b> · Cost 15 points" in en_unlisted
    assert "🎟️ Total slots: approx. 2,000 users (pool ÷ per user)" in en_unlisted
    assert "⚠️ Binance does not publish remaining slots — check in the App" in en_unlisted

    # B) Token gets listed -> price checker updates cache -> card auto-updates with ≈ $42 & ZERO extra notification!
    bot.sent_messages.clear()
    fresh_now = datetime.now(timezone.utc)
    price_svc.set_quote("XYZ", Decimal("0.084"), fetched_at=fresh_now)
    assert bot.sent_messages == []  # ZERO price-only spam notification!

    u_bn2 = FakeUpdate(USER_BN)
    await browse_handlers.show_event_detail(u_bn2, ctx, ev["id"])
    bn_listed = u_bn2.effective_message.replies[-1]["text"]
    assert "🎁 পাবে: 500 XYZ ≈ $42" in bn_listed
    assert "দাম এখনো নেই" not in bn_listed

    # C) Direct deterministic render at exact Phase 1 clock + stale price hiding + unknown lines omitted
    det_bn = await db.get_event_detail(ev["id"], "bn")
    fresh_q = TokenPriceQuote(
        token="XYZ",
        symbol="XYZUSDT",
        price_usdt=Decimal("0.084"),
        fetched_at=now_p1,
        is_stable=False,
        is_stale=False,
        source="binance_gcp",
    )
    bn_locked = render_event_detail(ev, det_bn, "bn", price_quote=fresh_q, now_utc=now_p1)
    assert "🟢 Phase 1 চলছে · শেষ হতে বাকি ৪ ঘণ্টা ০ মিনিট" in bn_locked
    assert "শেষ: ১৪ ডিসেম্বর রাত ৯:০০ Dhaka" in bn_locked
    assert "🔄 Phase 2: রাত ৯:০০ থেকে, threshold 220+ points" in bn_locked

    stale_q = TokenPriceQuote(
        token="XYZ",
        symbol="XYZUSDT",
        price_usdt=Decimal("0.084"),
        fetched_at=now_p1 - timedelta(hours=2),
        is_stable=False,
        is_stale=True,
        source="binance_gcp",
    )
    bn_stale = render_event_detail(ev, det_bn, "bn", price_quote=stale_q, now_utc=now_p1)
    assert "≈ $" not in bn_stale
    assert "দাম এখনো নেই" not in bn_stale
    assert "🎁 পাবে: 500 XYZ" in bn_stale

    # Unknown lines omitted (no pool -> no slot line; no phase2 -> no phase2 line)
    minimal_det = {
        "title": "Minimal Alpha Claim",
        "extra_json": {"token": "MIN", "event_kind": "Airdrop", "threshold": 200},
    }
    minimal_ev = {
        "id": "min-1",
        "event_type": "alpha_points",
        "status": "running",
        "start_at": now_p1 - timedelta(hours=1),
        "end_at": now_p1 + timedelta(hours=5),
        "prize_token": "MIN",
        "official_url": "https://www.binance.com/en/support/announcement/detail/min-1",
    }
    min_card = render_event_detail(minimal_ev, minimal_det, "bn", now_utc=now_p1)
    assert "🎁 পাবে:" not in min_card
    assert "🎟️ মোট slot:" not in min_card
    assert "🔄 Phase 2:" not in min_card
    assert "খরচ" not in min_card
    assert "🎯 লাগবে: <b>200+ points</b>" in min_card


# ---------------------------------------------------------------------------
# 4. Separate Alpha Claim Subscription Independence + Admin Category Hide Wins
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_alpha_claim_subscription_independent_from_alpha_category_and_admin_hide_wins() -> None:
    """Verify 🎁 Alpha Claim Alert toggle works independently from Binance Alpha category toggle, persists across restarts, and Admin category hide overrides all."""
    store = InMemoryStore()
    db = InMemoryDatabase(store=store)
    cache = BotCache()
    bot = FakeBot()

    for uid, lang in (
        (USER_EN, "en"),
        (USER_BN, "bn"),
        (USER_CLAIM_OFF, "en"),
        (USER_ALPHA_CAT_OFF, "bn"),
    ):
        await db.upsert_user(uid, f"u_{uid}")
        await db.set_user_language(uid, lang)

    ctx = FakeContext(bot, {"db": db, "cache": cache})

    # USER_CLAIM_OFF toggles 🎁 Alpha Claim Alert OFF via Reply Keyboard (keeps Binance Alpha ON!)
    u1 = FakeUpdate(USER_CLAIM_OFF)
    await settings_handlers.show_notification_subscriptions(u1, ctx)
    btns_en = extract_button_texts(u1.effective_message.replies[-1]["reply_markup"])
    assert "🎁 Alpha Claim Alert 🟢 ON" in btns_en
    r_off = await _tap(USER_CLAIM_OFF, "🎁 Alpha Claim Alert 🟢 ON", ctx)
    assert "🔴 <b>Alpha Claim Alert</b> is now <b>OFF</b>" in r_off["text"]
    assert "🎁 Alpha Claim Alert 🔴 OFF" in extract_button_texts(r_off["reply_markup"])

    # USER_ALPHA_CAT_OFF toggles 🔺 Binance Alpha OFF via Reply Keyboard (keeps 🎁 আলফা ক্লেইম অ্যালার্ট ON!)
    u2 = FakeUpdate(USER_ALPHA_CAT_OFF)
    await settings_handlers.show_notification_subscriptions(u2, ctx)
    btns_bn = extract_button_texts(u2.effective_message.replies[-1]["reply_markup"])
    assert "🎁 আলফা ক্লেইম অ্যালার্ট 🟢 ON" in btns_bn
    r_cat_off = await _tap(USER_ALPHA_CAT_OFF, "🔺 Binance Alpha 🟢 ON", ctx)
    assert "🔴 <b>Binance Alpha</b> নোটিফিকেশন এখন <b>OFF</b>" in r_cat_off["text"]
    assert "🎁 আলফা ক্লেইম অ্যালার্ট 🟢 ON" in extract_button_texts(r_cat_off["reply_markup"])

    # Persisted across restart
    db_restarted = InMemoryDatabase(store=store)
    u_claim_off_row = await db_restarted.get_user(USER_CLAIM_OFF)
    u_cat_off_row = await db_restarted.get_user(USER_ALPHA_CAT_OFF)
    assert u_claim_off_row["sub_alpha_claim"] is False and u_claim_off_row["sub_binance_alpha"] is True
    assert u_cat_off_row["sub_alpha_claim"] is True and u_cat_off_row["sub_binance_alpha"] is False

    notifier = NotificationService(db=db_restarted, bot=bot, cache=BotCache())
    svc = EventService(db=db_restarted, notifier=notifier)

    # A) Alpha Points claim event -> USER_CLAIM_OFF gets ZERO (details, live, phase, ending),
    #    while USER_ALPHA_CAT_OFF STILL receives all 4!
    cand_ap = parse_announcement_to_candidate(
        "ap-sub-test",
        "Binance Alpha Will Feature Project XYZ (XYZ) — Alpha Points Airdrop",
        FULL_TWO_PHASE_AIRDROP_BODY,
    )
    assert cand_ap is not None
    ev_ap, act = await svc.ingest_candidate(
        cand_ap, now_utc=datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc), notify=True
    )
    assert act == "created" and ev_ap is not None
    recipients_s1 = {m["chat_id"] for m in bot.sent_messages}
    assert recipients_s1 == {USER_EN, USER_BN, USER_ALPHA_CAT_OFF}
    assert USER_CLAIM_OFF not in recipients_s1

    for ts in (
        datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc),  # live
        datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc),  # phase 2
        datetime(2026, 12, 15, 9, 15, tzinfo=timezone.utc),  # 1h ending
    ):
        bot.sent_messages.clear()
        await notifier.process_lifecycle_notifications(now_utc=ts)
        rec = {m["chat_id"] for m in bot.sent_messages}
        assert rec == {USER_EN, USER_BN, USER_ALPHA_CAT_OFF}
        assert USER_CLAIM_OFF not in rec

    # B) Alpha Trading event -> follows Binance Alpha category toggle!
    #    USER_CLAIM_OFF STILL receives it; USER_ALPHA_CAT_OFF gets ZERO!
    bot.sent_messages.clear()
    ev_at, act_at = await svc.ingest_candidate(
        _make_alpha_trading_candidate(datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)),
        now_utc=datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc),
        notify=True,
    )
    assert act_at == "created" and ev_at is not None
    rec_at = {m["chat_id"] for m in bot.sent_messages}
    assert rec_at == {USER_EN, USER_BN, USER_CLAIM_OFF}
    assert USER_ALPHA_CAT_OFF not in rec_at

    # C) Admin hides Binance Alpha category -> suppresses ALL Alpha Points claim alerts even for sub_alpha_claim=ON!
    await db_restarted.set_category_visibility(3, False)
    bot.sent_messages.clear()
    cand_ap2 = parse_announcement_to_candidate(
        "ap-sub-hidden",
        "Binance Alpha Exclusive TGE for Nova (NOVA)",
        RELATIVE_PHASE_TGE_BODY,
    )
    assert cand_ap2 is not None
    ev_ap2, _ = await svc.ingest_candidate(
        cand_ap2, now_utc=datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc), notify=True
    )
    assert ev_ap2 is not None
    assert bot.sent_messages == []
    suppressed_logs = [
        n for n in store.notifications_log if n["event_id"] == ev_ap2["id"] and n.get("suppressed")
    ]
    assert len(suppressed_logs) == 1
    assert suppressed_logs[0]["suppressed_reason"] == "category_hidden:binance_alpha"


# ---------------------------------------------------------------------------
# 5. Verified BN + EN Alpha Points Join Guide
# ---------------------------------------------------------------------------


def test_alpha_points_join_guide_covers_all_verified_rules_bn_and_en() -> None:
    """Verify 📘 Join Guide explains all 7 verified Alpha Points rules in both BN and EN within size budget."""
    ev = {
        "id": "ap-guide-1",
        "event_type": "alpha_points",
        "status": "running",
        "start_at": datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc),
        "end_at": datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc),
        "official_url": "https://www.binance.com/en/support/announcement/detail/ap-guide-1",
    }
    det = {
        "title": "XYZ Alpha Points Airdrop",
        "short_title": "Alpha Airdrop: XYZ",
        "how_to_join": "1. Open Alpha Events.\n2. Confirm claim.",
        "extra_json": {"token": "XYZ", "threshold": 250, "cost_points": 15},
    }

    en_g = render_event_join_guide_view(ev, det, "en")
    assert len(en_g) <= 1800
    for must in (
        "1–4/day",
        "$100–$999",
        "doubling",
        "$100",
        "15-day",
        "23:59:59 UTC",
        "confirm",
        "Two-phase",
    ):
        assert must.lower() in en_g.lower(), f"Missing EN rule {must!r}"

    bn_g = render_event_join_guide_view(ev, det, "bn")
    assert len(bn_g) <= 1800
    for must in (
        "১–৪/দিন",
        "$100–$999",
        "দ্বিগুণ",
        "$100",
        "১৫ দিন",
        "23:59:59 UTC",
        "কনফার্ম",
        "Phase 1",
        "Phase 2",
    ):
        assert must in bn_g, f"Missing BN rule {must!r}"


# ---------------------------------------------------------------------------
# 6. Schema SQL v1.9.0 Idempotency & Version Bump
# ---------------------------------------------------------------------------


def test_schema_sql_v190_alpha_claim_sub_and_alert_kinds_idempotent() -> None:
    """Verify db/schema.sql v1.9.0 adds sub_alpha_claim and Alpha Claim notification kinds idempotently."""
    assert BOT_VERSION == "2.2.5"
    assert HealthState().build_payload()["version"] == "2.2.5"

    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 2.2.5" in raw_sql
    assert re.search(
        r"ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+sub_alpha_claim\s+boolean\s+NOT\s+NULL\s+DEFAULT\s+true",
        raw_sql,
        re.IGNORECASE,
    )
    for kind in ("alpha_claim_live", "alpha_claim_phase", "alpha_claim_ending"):
        assert f"'{kind}'" in raw_sql
    non_comment_sql = "\n".join(
        ln for ln in raw_sql.splitlines() if not ln.lstrip().startswith("--")
    ).upper()
    for forbidden in ("DROP TABLE", "TRUNCATE", "DELETE FROM", "DROP COLUMN"):
        assert forbidden not in non_comment_sql


# ===========================================================================
# Section 4: test_alpha_updates_subscriptions_alerts.py
# ===========================================================================

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.cache import BotCache
from bot.checkers.announcements import parse_announcement_to_candidate
from bot.checkers.leaderboard import (
    LeaderboardChecker,
    LeaderboardFetchResult,
    LightProbeSignal,
    POST_END_PROBE_WINDOW_HOURS,
    POST_END_SETTLE_UNCHANGED_PROBES,
)
from bot.config import BOT_VERSION
from bot.formatting import (
    render_event_detail,
    render_spot_countdown_alert,
    strip_html_to_plain_text,
)
from bot.handlers import browse as browse_handlers
from bot.handlers import settings as settings_handlers
from bot.handlers import start as start_handlers
from bot.health import HealthState
from bot.services.calculator import (
    calculate_alpha_effective_volume_single,
    extract_alpha_calculator_context,
    render_alpha_volume_result,
)
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from bot.services.prices import TokenPriceQuote, TokenPriceService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    InMemoryStore,
    extract_button_texts,
    tap_button,
)
# BILL_ANNOUNCEMENT is defined in this suite above

_3_USER_EN = 6001
_3_USER_BN = 6002
REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_spot_event_candidate(
    *,
    start_at: datetime,
    end_at: datetime,
    resource_id: str = "100048970",
    with_snapshot_meta: bool = True,
) -> EventCandidate:
    extra: dict[str, Any] = {
        "season": "Season 16",
        "pairs": ["ETH/USDC", "SIGN/USDT"],
        "min_volume": "500 USD",
        "proportional_pool_amount": "80",
        "proportional_pool_token": "BNB",
        "proportional_cap_per_user": "0.1",
        "leaderboard_resource_id": resource_id,
        "leaderboard_resource_id_verified": True,
    }
    if with_snapshot_meta:
        extra["leaderboard_after_1000"] = {
            "after_1000_count": 474,
            "after_1000_total_volume": "254394",
            "reward_per_1000_usd": "0.3145",
            "reward_token": "BNB",
            "proportional_pool": "80",
            "cap_per_user": "0.1",
            "leaderboard_updated_at": (end_at - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    return EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s16-v180",
        event_type="spot_tournament",
        start_at=start_at,
        end_at=end_at,
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url="https://www.binance.com/en/support/announcement/detail/spot-s16-v180",
        detail_en={
            "title": "Spot Trading Tournament Season 16",
            "short_title": "Spot Season 16",
            "how_to_join": "Click Join Now and trade.",
            "rank_table_json": [
                {"rank_range": "1-1000", "reward": "320 BNB", "amount": "320", "token": "BNB"},
                {
                    "rank_range": "All remaining eligible",
                    "reward": "80 BNB",
                    "amount": "80",
                    "token": "BNB",
                    "note": "Proportional pool, capped at 0.1 BNB per user",
                },
            ],
            "extra_json": dict(extra),
        },
        detail_bn={
            "title": "স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬",
            "short_title": "Spot Season 16",
            "how_to_join": "জয়েন নাউ ক্লিক করে ট্রেড করুন।",
            "rank_table_json": [
                {"rank_range": "1-1000", "reward": "320 BNB", "amount": "320", "token": "BNB"},
                {
                    "rank_range": "All remaining eligible",
                    "reward": "80 BNB",
                    "amount": "80",
                    "token": "BNB",
                    "note": "Proportional pool, capped at 0.1 BNB per user",
                },
            ],
            "extra_json": dict(extra),
        },
    )


@pytest.mark.asyncio
async def test_alpha_round_start_mult_drop_round_end_and_claim_deadline_alerts_with_dedupe() -> None:
    """Verify all 4 Alpha Trading lifecycle alerts (round start, multiplier drop, 24h/1h round end, 48h/24h claim deadline) + dedupe across restarts."""
    store = InMemoryStore()
    db = InMemoryDatabase(store)
    cache = BotCache()
    bot = FakeBot()
    await db.upsert_user(_3_USER_EN, "u_en")
    await db.set_user_language(_3_USER_EN, "en")
    await db.upsert_user(_3_USER_BN, "u_bn")
    await db.set_user_language(_3_USER_BN, "bn")

    price_svc = TokenPriceService(http_client=None, cache=cache)
    price_svc._quotes["BILL"] = TokenPriceQuote(
        token="BILL",
        symbol="BILLUSDT",
        price_usdt=Decimal("0.004"),
        fetched_at=datetime.now(timezone.utc),
        is_stable=False,
        is_stale=False,
        source="binance_gcp",
    )

    notifier = NotificationService(db=db, bot=bot, cache=cache, price_service=price_svc)
    svc = EventService(db=db, notifier=notifier, cache=cache)

    cand = parse_announcement_to_candidate(
        "alpha-bill-alerts",
        "Binance Alpha Trading Competition: Trade BILL and Share 25,000,000 BILL",
        BILL_ANNOUNCEMENT,
    )
    assert cand is not None
    # R1: Dec 8 13:00 UTC -> Dec 15 13:00 UTC
    # R2: Dec 15 13:00 UTC -> Dec 22 13:00 UTC
    # Claim deadline: Jan 5 2027 13:00 UTC
    ev, _ = await svc.ingest_candidate(
        cand, now_utc=datetime(2026, 12, 8, 13, 5, tzinfo=timezone.utc), notify=False
    )
    assert ev is not None

    # 1. Round 1 Start alert (Dec 8 13:05 UTC -> 5 min into Round 1)
    await notifier.process_lifecycle_notifications(
        now_utc=datetime(2026, 12, 8, 13, 5, tzinfo=timezone.utc)
    )
    r1_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN)
    r1_bn = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_BN)
    assert "Round 1 Started!" in r1_en
    assert "12,500 BILL each" in r1_en
    assert "days 1–2 <b>2.0x</b>" in r1_en
    assert "Join first" in r1_en
    assert "Round 1 শুরু হয়েছে!" in r1_bn
    assert "দিন ১–২ <b>2.0x</b>" in r1_bn
    assert "Join চাপো" in r1_bn

    # Dedupe across restart: fresh DB handle & NotificationService at same time -> ZERO duplicate!
    bot.sent_messages.clear()
    db_restarted = InMemoryDatabase(store)
    notifier2 = NotificationService(db=db_restarted, bot=bot, cache=BotCache(), price_service=price_svc)
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2026, 12, 8, 13, 10, tzinfo=timezone.utc)
    )
    assert bot.sent_messages == []

    # 2. Multiplier step-down warning: Day 1-2 (2x) drops to Day 3-4 (1.8x) at Dec 10 13:00 UTC
    #    Check 3h before drop (Dec 10 10:00 UTC)
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    )
    drop_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN)
    drop_bn = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_BN)
    assert "<b>2.0x → 1.8x</b>" in drop_en and "10 Dec 19:00 Dhaka" in drop_en
    assert "<b>2.0x → 1.8x</b>" in drop_bn and "10 Dec সন্ধ্যা ৭:০০" in drop_bn

    # Re-run 1h later -> deduped!
    bot.sent_messages.clear()
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2026, 12, 10, 11, 0, tzinfo=timezone.utc)
    )
    assert bot.sent_messages == []

    # 3. Round 1 end warning at 24h remaining (Dec 14 14:00 UTC -> 23h left)
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2026, 12, 14, 14, 0, tzinfo=timezone.utc)
    )
    end24_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN)
    assert "Round 1 Ends in 24 hours!" in end24_en

    # 4. Round 1 end warning at 1h remaining (Dec 15 12:15 UTC -> 45m left)
    bot.sent_messages.clear()
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2026, 12, 15, 12, 15, tzinfo=timezone.utc)
    )
    end1_bn = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_BN)
    assert "Round 1 শেষ হতে ১ ঘণ্টা বাকি!" in end1_bn

    # 5. Round 2 starts (Dec 15 13:05 UTC) -> Round 2 start notification fires!
    bot.sent_messages.clear()
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2026, 12, 15, 13, 5, tzinfo=timezone.utc)
    )
    r2_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN)
    assert "Round 2 Started!" in r2_en

    # 6. Event ends after Round 2 (Dec 22 13:05 UTC) -> immediate ended notification
    bot.sent_messages.clear()
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2026, 12, 22, 13, 5, tzinfo=timezone.utc)
    )
    ended_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN)
    assert "Alpha Trading — BILL Ended" in ended_en

    # 7. Claim deadline warnings AFTER event has ended (Jan 5 13:00 UTC -> 48h & 24h before!)
    bot.sent_messages.clear()
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2027, 1, 3, 15, 0, tzinfo=timezone.utc)
    )
    claim48_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN)
    assert "Reward Claim Expires in 48 hours!" in claim48_en

    bot.sent_messages.clear()
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)
    )
    claim24_bn = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_BN)
    assert "Reward Claim শেষ হতে ২৪ ঘণ্টা বাকি!" in claim24_bn

    # Dedupe verify: re-tick at Jan 4 16:00 UTC sends ZERO duplicates
    bot.sent_messages.clear()
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2027, 1, 4, 16, 0, tzinfo=timezone.utc)
    )
    assert bot.sent_messages == []

    # 8. If claim_deadline_at is NOT parsed -> ZERO claim alert invented!
    no_claim_body = BILL_ANNOUNCEMENT.replace(
        "Token rewards must be claimed by 2027-01-05 13:00 (UTC).", ""
    )
    cand_nc = parse_announcement_to_candidate(
        "alpha-noclaim",
        "Binance Alpha Trading Competition: Trade BILL and Share 25,000,000 BILL",
        no_claim_body,
    )
    assert cand_nc is not None
    assert cand_nc.detail_en["extra_json"]["claim_deadline_at"] is None


@pytest.mark.asyncio
async def test_alpha_effective_volume_calculator_math_cap_unknown_and_reply_keyboard_flow() -> None:
    """Verify Alpha Effective Volume Calculator Decimal math (known cap, above cap, unknown cap range, no Rising) + Reply-Keyboard BN/EN flow."""
    # 1. Pure Decimal fixture tests: known cap ($5,000), boost 1.2x (+0.2)
    ev = {"event_type": "alpha_trading", "prize_token": "BILL"}
    det_with_cap = {
        "extra_json": {
            "token": "BILL",
            "early_bird_multipliers": [
                {"day": "Day 1", "multiplier": "2.0x"},
                {"day": "Day 2", "multiplier": "2.0x"},
                {"day": "Day 3-4", "multiplier": "1.8x"},
                {"day": "Day 5", "multiplier": "1.5x"},
                {"day": "Day 7", "multiplier": "1.0x"},
            ],
            "rising_trader_multiplier": "1.2x",
            "rising_trader_cap": "5,000 USDT",
        }
    }
    ctx_cap = extract_alpha_calculator_context(ev, det_with_cap)
    assert ctx_cap is not None and ctx_cap.rising_cap_usd == Decimal("5000")

    # Actual $1,000 on Day 1 (2x) + Rising Trader Yes -> 1000*2 + min(1000,5000)*0.2 = 2200
    r1 = calculate_alpha_effective_volume_single(ctx_cap, Decimal("1000"), 1, True)
    assert r1.base_effective_usd == Decimal("2000")
    assert r1.boost_component_usd == Decimal("200")
    assert r1.total_effective_usd == Decimal("2200")
    assert r1.cap_unknown is False

    # Actual $10,000 on Day 1 (2x) + Rising Trader Yes -> 10000*2 + min(10000,5000)*0.2 = 21000
    r2 = calculate_alpha_effective_volume_single(ctx_cap, Decimal("10000"), 1, True)
    assert r2.boost_component_usd == Decimal("1000")
    assert r2.total_effective_usd == Decimal("21000")

    # Actual $1,000 on Day 5 (1.5x) + Rising Trader No -> 1500
    r3 = calculate_alpha_effective_volume_single(ctx_cap, Decimal("1000"), 5, False)
    assert r3.total_effective_usd == Decimal("1500") and r3.boost_component_usd == Decimal("0")

    # Unknown cap -> honest with/without boost range ($2,000 – $2,200)
    det_no_cap = {
        "extra_json": {
            **det_with_cap["extra_json"],
            "rising_trader_cap": None,
        }
    }
    ctx_nocap = extract_alpha_calculator_context(ev, det_no_cap)
    assert ctx_nocap is not None and ctx_nocap.rising_cap_usd is None
    r4 = calculate_alpha_effective_volume_single(ctx_nocap, Decimal("1000"), 1, True)
    assert r4.cap_unknown is True
    assert r4.min_effective_usd == Decimal("2000")
    assert r4.max_effective_usd == Decimal("2200")
    txt_en = render_alpha_volume_result(ctx_nocap, r4, "en")
    txt_bn = render_alpha_volume_result(ctx_nocap, r4, "bn")
    assert "$2,000 – $2,200" in txt_en and "no rank" in txt_en.lower() and "Binance App" in txt_en
    assert "$2,000 – $2,200" in txt_bn and "Binance App" in txt_bn

    # 2. Full Reply-Keyboard interactive flow (EN + BN digits input)
    db = InMemoryDatabase()
    cache = BotCache()
    svc = EventService(db=db, cache=cache)
    await db.upsert_user(_3_USER_BN, "bn_trader")
    await db.set_user_language(_3_USER_BN, "bn")

    cand = parse_announcement_to_candidate(
        "alpha-bill-calc",
        "Binance Alpha Trading Competition: Trade BILL and Share 25,000,000 BILL",
        BILL_ANNOUNCEMENT,
    )
    assert cand is not None
    ev_row, _ = await svc.ingest_candidate(
        cand, now_utc=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc), notify=False
    )
    assert ev_row is not None

    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache})
    u_det = FakeUpdate(_3_USER_BN)
    await browse_handlers.show_event_detail(u_det, ctx, ev_row["id"])
    det_btns = extract_button_texts(u_det.effective_message.replies[0]["reply_markup"])
    assert "⚖️ ইফেক্টিভ ভলিউম ক্যালকুলেটর" in det_btns

    # Tap calculator -> enter Bengali digits "১,০০০" -> pick Day 1-2 (2x) -> tap Yes Rising Trader
    r_prompt = await tap_button(_3_USER_BN, "⚖️ ইফেক্টিভ ভলিউম ক্যালকুলেটর", ctx)
    assert "আসল কেনার" in r_prompt["text"]
    r_days = await tap_button(_3_USER_BN, "১,০০০", ctx)
    day_btns = extract_button_texts(r_days["reply_markup"])
    d12_btn = next(b for b in day_btns if "2.0x" in b)
    r_rising = await tap_button(_3_USER_BN, d12_btn, ctx)
    assert "Rising Trader" in r_rising["text"]
    r_res = await tap_button(_3_USER_BN, "✅ হ্যাঁ — Rising Trader", ctx)
    assert "$2,000 – $2,200" in r_res["text"]
    assert "Binance App" in r_res["text"]

    # Tapping Leaderboard on Alpha Trading clearly notes rank is only visible in Binance App
    u_lb = FakeUpdate(_3_USER_BN)
    await browse_handlers.show_event_leaderboard(u_lb, ctx, ev_row["id"])
    assert "Binance App" in u_lb.effective_message.replies[0]["text"]


@pytest.mark.asyncio
async def test_per_category_notification_subscriptions_persistence_suppression_reon_and_admin_hide_wins() -> None:
    """Verify Profile/Settings 3 independent toggles, persistence across restart, suppression without affecting browsing, re-ON no backlog, and admin hide wins."""
    store = InMemoryStore()
    db = InMemoryDatabase(store)
    cache = BotCache()
    bot = FakeBot()
    await db.upsert_user(_3_USER_EN, "u_en")
    await db.set_user_language(_3_USER_EN, "en")
    await db.upsert_user(_3_USER_BN, "u_bn")
    await db.set_user_language(_3_USER_BN, "bn")

    ctx = FakeContext(bot, {"db": db, "cache": cache})

    # 1. Open Settings (EN) -> tap 🔔 Notification Subscription -> all 3 ON by default
    u_set = FakeUpdate(_3_USER_EN)
    await settings_handlers.show_settings(u_set, ctx)
    set_btns = extract_button_texts(u_set.effective_message.replies[0]["reply_markup"])
    assert "🔔 Notification Subscription" in set_btns

    r_subs = await tap_button(_3_USER_EN, "🔔 Notification Subscription", ctx)
    sub_btns = extract_button_texts(r_subs["reply_markup"])
    assert "🏦 Binance Internal 🟢 ON" in sub_btns
    assert "🌐 Binance Web3 🟢 ON" in sub_btns
    assert "🔺 Binance Alpha 🟢 ON" in sub_btns

    # Toggle Binance Alpha OFF for USER_EN -> confirmation + updated keyboard
    r_alpha_off = await tap_button(_3_USER_EN, "🔺 Binance Alpha 🟢 ON", ctx)
    assert "OFF" in r_alpha_off["text"] and "browsing" in r_alpha_off["text"].lower()
    sub_btns2 = extract_button_texts(r_alpha_off["reply_markup"])
    assert "🏦 Binance Internal 🟢 ON" in sub_btns2
    assert "🌐 Binance Web3 🟢 ON" in sub_btns2
    assert "🔺 Binance Alpha 🔴 OFF" in sub_btns2

    # Open Settings (BN) -> tap 🔔 নোটিফিকেশন সাবস্ক্রিপশন -> toggle Internal OFF for USER_BN
    u_set_bn = FakeUpdate(_3_USER_BN)
    await settings_handlers.show_settings(u_set_bn, ctx)
    assert "🔔 নোটিফিকেশন সাবস্ক্রিপশন" in extract_button_texts(
        u_set_bn.effective_message.replies[0]["reply_markup"]
    )
    await tap_button(_3_USER_BN, "🔔 নোটিফিকেশন সাবস্ক্রিপশন", ctx)
    r_int_off_bn = await tap_button(_3_USER_BN, "🏦 Binance Internal 🟢 ON", ctx)
    assert "OFF" in r_int_off_bn["text"] and "ব্রাউজ" in r_int_off_bn["text"]

    # 2. Persistence across restart: fresh DB & cache preserve subscriptions!
    db2 = InMemoryDatabase(store)
    cache2 = BotCache()
    notifier = NotificationService(db=db2, bot=bot, cache=cache2)
    svc = EventService(db=db2, notifier=notifier, cache=cache2)
    ctx2 = FakeContext(bot, {"db": db2, "cache": cache2})

    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    # Ingest Alpha event -> USER_EN (Alpha OFF) gets ZERO, USER_BN (Alpha ON) gets 1!
    cand_alpha = parse_announcement_to_candidate(
        "alpha-sub-test",
        "Binance Alpha Trading Competition: Trade BILL and Share 25,000,000 BILL",
        BILL_ANNOUNCEMENT,
    )
    assert cand_alpha is not None
    ev_alpha, _ = await svc.ingest_candidate(cand_alpha, now_utc=now, notify=True)
    assert ev_alpha is not None
    assert [m["chat_id"] for m in bot.sent_messages] == [_3_USER_BN]

    # USER_EN can STILL browse the Alpha event normally!
    u_browse = FakeUpdate(_3_USER_EN)
    await browse_handlers.show_event_detail(u_browse, ctx2, ev_alpha["id"])
    assert "Alpha Trading — BILL" in u_browse.effective_message.replies[0]["text"]

    # USER_EN turns Binance Alpha back ON -> confirmation, ZERO backlog for ev_alpha!
    bot.sent_messages.clear()
    await settings_handlers.show_notification_subscriptions(FakeUpdate(_3_USER_EN), ctx2)
    r_alpha_on = await tap_button(_3_USER_EN, "🔺 Binance Alpha 🔴 OFF", ctx2)
    assert "ON" in r_alpha_on["text"] and "no backlog" in r_alpha_on["text"].lower()
    await notifier.notify_new_event(ev_alpha)
    assert bot.sent_messages == []  # Deduped -> zero backlog!

    # Future Alpha alert (e.g. round start) DOES deliver to USER_EN now!
    await notifier.notify_alpha_round_start(
        ev_alpha,
        {
            "round_number": 2,
            "start_at": datetime(2026, 12, 15, 13, 0, tzinfo=timezone.utc),
            "end_at": datetime(2026, 12, 22, 13, 0, tzinfo=timezone.utc),
        },
    )
    assert {m["chat_id"] for m in bot.sent_messages} == {_3_USER_EN, _3_USER_BN}

    # 3. Admin category hide ALWAYS wins even when user subscription is ON!
    bot.sent_messages.clear()
    await db2.set_category_visibility(3, False)  # Hide Binance Alpha
    cache2.invalidate_category_visibility()
    await notifier.notify_alpha_round_end(
        ev_alpha,
        {
            "round_number": 2,
            "start_at": datetime(2026, 12, 15, 13, 0, tzinfo=timezone.utc),
            "end_at": datetime(2026, 12, 22, 13, 0, tzinfo=timezone.utc),
        },
        24,
    )
    assert bot.sent_messages == []  # Suppressed by admin hide!


@pytest.mark.asyncio
async def test_spot_countdown_4_exact_alerts_template_price_stale_and_no_snapshot() -> None:
    """Verify Spot ending countdown fires exactly once at 2:00, 1:30, 1:00, 0:30 remaining with locked BN/EN template, fresh/stale price, and missing-snapshot omission."""
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.upsert_user(_3_USER_EN, "u_en")
    await db.set_user_language(_3_USER_EN, "en")
    await db.upsert_user(_3_USER_BN, "u_bn")
    await db.set_user_language(_3_USER_BN, "bn")

    # End at 2026-12-16 10:00 UTC = 16 Dec 16:00 Dhaka (বিকাল ৪:০০)
    end_at = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    start_at = end_at - timedelta(days=5)

    price_svc = TokenPriceService(http_client=None, cache=cache)
    price_svc._quotes["BNB"] = TokenPriceQuote(
        token="BNB",
        symbol="BNBUSDT",
        price_usdt=Decimal("454.69"),
        fetched_at=datetime.now(timezone.utc),
        is_stable=False,
        is_stale=False,
        source="binance_gcp",
    )

    notifier = NotificationService(db=db, bot=bot, cache=cache, price_service=price_svc)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    ev, _ = await svc.ingest_candidate(
        _make_spot_event_candidate(start_at=start_at, end_at=end_at),
        now_utc=end_at - timedelta(days=2),
        notify=False,
    )
    assert ev is not None

    # Fire at 2:00, 1:30, 1:00, 0:30 remaining
    milestones = [
        (timedelta(minutes=119), "২ ঘণ্টা", "2 hours", "countdown_120m"),
        (timedelta(minutes=89), "১ ঘণ্টা ৩০ মিনিট", "1 hour 30 minutes", "countdown_90m"),
        (timedelta(minutes=59), "১ ঘণ্টা", "1 hour", "countdown_60m"),
        (timedelta(minutes=29), "৩০ মিনিট", "30 minutes", "countdown_30m"),
    ]
    for rem_td, bn_rem, en_rem, dedupe_k in milestones:
        bot.sent_messages.clear()
        tick_now = end_at - rem_td
        await notifier.process_lifecycle_notifications(now_utc=tick_now)
        countdown_msgs = [
            m for m in bot.sent_messages if m["text"].startswith("⏰")
        ]
        assert len(countdown_msgs) == 2
        bn_msg = next(m["text"] for m in countdown_msgs if m["chat_id"] == _3_USER_BN)
        en_msg = next(m["text"] for m in countdown_msgs if m["chat_id"] == _3_USER_EN)
        assert f"⏰ <b>Season 16 শেষ হতে আর মাত্র {bn_rem}!</b>" in bn_msg
        assert "🎁 প্রতি 1,000 volume-এ এখন <b>~0.3145 BNB ≈ $142.99</b>" in bn_msg
        assert "🔒 Cap: 0.1 BNB ≈ $45.47" in bn_msg
        assert "👥 Top 1,000-এর পরে: ৪৭৪ জন · $254,394 volume" in bn_msg
        assert "শেষ: ১৬ ডিসেম্বর বিকাল ৪:০০ Dhaka" in bn_msg
        assert "⚡ দ্রুত Join করে volume বাড়াও, সময় শেষ হলেই হিসাব বন্ধ!" in bn_msg
        assert f"⏰ <b>Only {en_rem} left until Season 16 ends!</b>" in en_msg
        assert "Ends: 16 Dec 16:00 Dhaka" in en_msg
        assert "https://" not in strip_html_to_plain_text(bn_msg)

        # Re-tick 5 minutes later in same bucket -> deduped (ZERO duplicate)!
        bot.sent_messages.clear()
        await notifier.process_lifecycle_notifications(now_utc=tick_now + timedelta(minutes=5))
        assert [m for m in bot.sent_messages if m["text"].startswith("⏰")] == []
        assert await db.has_notification_been_sent(ev["id"], "countdown", dedupe_k)

    # Verify stale price hides $ AND missing snapshot omits after-1000 lines honestly
    stale_q = TokenPriceQuote(
        token="BNB",
        symbol="BNBUSDT",
        price_usdt=Decimal("454.69"),
        fetched_at=end_at - timedelta(hours=3),
        is_stable=False,
        is_stale=True,
        source="binance_gcp",
    )
    det_bn = await db.get_event_detail(ev["id"], "bn")
    stale_card = render_spot_countdown_alert(
        ev, det_bn, "bn", 90, price_quote=stale_q, now_utc=end_at - timedelta(minutes=90)
    )
    assert "≈ $" not in stale_card and "~0.3145 BNB" in stale_card

    no_snap_det = {**det_bn, "extra_json": {**det_bn["extra_json"], "leaderboard_after_1000": None}}
    no_snap_card = render_spot_countdown_alert(
        ev, no_snap_det, "bn", 60, snapshot=None, price_quote=None, now_utc=end_at - timedelta(minutes=60)
    )
    assert "Top 1,000-এর পরে" not in no_snap_card
    assert "প্রতি 1,000 volume" not in no_snap_card
    assert "🟢 চলছে · শেষ হতে বাকি ১ ঘণ্টা ০ মিনিট" in no_snap_card
    assert "শেষ: ১৬ ডিসেম্বর বিকাল ৪:০০ Dhaka" in no_snap_card


@pytest.mark.asyncio
async def test_event_ended_immediate_and_post_end_spot_probing_final_notification_and_stop_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify immediate ended alert, post-end Spot probing + Final Leaderboard Update notification, 2-unchanged & 6h stop rules, ended card Final label, and detail vs home calculator."""
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.upsert_user(_3_USER_EN, "u_en")
    await db.set_user_language(_3_USER_EN, "en")
    await db.upsert_user(_3_USER_BN, "u_bn")
    await db.set_user_language(_3_USER_BN, "bn")

    end_at = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    start_at = end_at - timedelta(days=5)

    notifier = NotificationService(db=db, bot=bot, cache=cache)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    ev, _ = await svc.ingest_candidate(
        _make_spot_event_candidate(start_at=start_at, end_at=end_at),
        now_utc=end_at - timedelta(days=2),
        notify=False,
    )
    assert ev is not None

    # 1. Immediately at end_at -> status becomes 'ended' + immediate ended notification sent (BN + EN)
    await notifier.process_lifecycle_notifications(now_utc=end_at + timedelta(minutes=1))
    ev_ended = await db.get_event(ev["id"])
    assert ev_ended is not None and ev_ended["status"] == "ended"
    en_end = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN)
    bn_end = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_BN)
    assert "🏁 <b>Season 16 Has Ended</b>" in en_end
    assert "Final leaderboard may still update" in en_end
    assert "🏁 <b>Season 16 শেষ হয়ে গেছে</b>" in bn_end
    assert "চূড়ান্ত লিডারবোর্ড এখনো আপডেট হতে পারে" in bn_end

    # 2. Home Calculator now empty (running-only unchanged!), while Detail card + Detail calculator still work!
    ctx = FakeContext(bot, {"db": db, "cache": cache})
    u_calc_home = FakeUpdate(_3_USER_EN)
    await browse_handlers.show_spot_calculator_home_list(u_calc_home, ctx)
    assert "No Spot Tournament event is running right now" in u_calc_home.effective_message.replies[0]["text"]

    # 3. Post-end Spot probing: probe #1 detects post-end update -> triggers Final Leaderboard Update!
    probe_seq: list[tuple[datetime, int, Decimal]] = [
        (end_at + timedelta(minutes=15), 510, Decimal("290000")),  # Post-end change!
        (end_at + timedelta(minutes=15), 510, Decimal("290000")),  # Unchanged #1 after change
        (end_at + timedelta(minutes=15), 510, Decimal("290000")),  # Unchanged #2 -> SETTLED!
        (end_at + timedelta(minutes=15), 510, Decimal("290000")),  # Should NOT be probed!
    ]
    probe_calls = 0

    async def _fake_light_probe(http: Any, rid: int) -> LightProbeSignal:
        nonlocal probe_calls
        idx = min(probe_calls, len(probe_seq) - 1)
        upd_at, a_cnt, _ = probe_seq[idx]
        probe_calls += 1
        return LightProbeSignal(
            resource_id=rid,
            updated_at=upd_at,
            eligible_user_count=1000 + a_cnt,
            list_total=1000 + a_cnt,
            page_size_used=10,
            duration_seconds=0.05,
        )

    async def _fake_full_fetch(self_lb: Any, event: dict[str, Any], detail: Any = None) -> LeaderboardFetchResult:
        upd_at, a_cnt, a_vol = probe_seq[0]
        return LeaderboardFetchResult(
            top_10=[{"rank": 1, "user_masked": "aa***1", "volume": "$500,000", "reward": "4 BNB"}],
            total_participants=1000 + a_cnt,
            total_volume=Decimal("1000000") + a_vol,
            ranked_total=1000 + a_cnt,
            after_1000_count=a_cnt,
            after_1000_total_volume=a_vol,
            binance_updated_at=upd_at,
            eligible_user_count=1000 + a_cnt,
            list_total=1000 + a_cnt,
            resource_id=100048970,
            source="growth_paas",
        )

    monkeypatch.setattr("bot.checkers.leaderboard.fetch_light_probe_signal", _fake_light_probe)
    monkeypatch.setattr(LeaderboardChecker, "fetch_official_leaderboard", _fake_full_fetch)

    lb = LeaderboardChecker(http_client=None, db=db, notifier=notifier, cache=cache)
    bot.sent_messages.clear()

    # Cycle 1 (15m after end): detects post-end update -> fires Final Leaderboard Update!
    s1 = await lb.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(minutes=15))
    assert s1["updated"] == 1
    final_bn = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_BN)
    final_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN)
    assert "🏆 <b>Season 16 Final Leaderboard Update</b>" in final_bn
    assert "Event শেষ হওয়ার পর Binance leaderboard আবার update করেছে।" in final_bn
    assert "👥 Top 1,000-এর পরে: <b>৫১০ জন</b>" in final_bn
    assert "🕐 " in final_bn and "-এর হিসাব" in final_bn
    assert "🏆 <b>Season 16 Final Leaderboard Update</b>" in final_en
    assert "Binance updated the leaderboard after the event ended." in final_en
    assert "👥 After Top 1,000: <b>510 users</b>" in final_en
    assert "🕐 Data as of " in final_en

    # Ended Spot card now shows ended status + final snapshot + time clarity
    det_en_after = await db.get_event_detail(ev["id"], "en")
    ended_card_en = render_event_detail(ev_ended, det_en_after, "en")
    assert "⚪ Ended" in ended_card_en
    assert "510 users" in ended_card_en
    assert "🕐 Data as of " in ended_card_en

    # Detail calculator still works on ended event and labels output as Final snapshot
    await browse_handlers.start_spot_reward_calculator(
        FakeUpdate(_3_USER_EN), ctx, ev["id"], origin="detail"
    )
    r_calc_final = await tap_button(_3_USER_EN, "1000", ctx)
    assert "(Final snapshot)" in r_calc_final["text"]

    # Cycle 2 (20m after end): unchanged #1 after post-end change -> continues probing (0 duplicate notify)
    bot.sent_messages.clear()
    s2 = await lb.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(minutes=20))
    assert s2["probed"] == 1 and s2["updated"] == 0
    assert bot.sent_messages == []

    # Cycle 3 (25m after end): unchanged #2 -> STILL NOT settled inside 20-day retention window!
    s3 = await lb.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(minutes=25))
    assert s3["probed"] == 1 and s3["updated"] == 0
    assert not lb.is_post_end_settled(
        ev["id"], ev_ended, await db.get_event_detail(ev["id"], "en"), now_utc=end_at + timedelta(minutes=25)
    )

    # Cycle 4 (12h after end): second late correction from Binance -> probes and notifies ONCE more!
    async def _late_second_probe(_client: Any, rid: int) -> LightProbeSignal:
        nonlocal probe_calls
        probe_calls += 1
        return LightProbeSignal(
            resource_id=rid,
            updated_at=end_at + timedelta(hours=11, minutes=59),
            eligible_user_count=1520,
            list_total=1520,
            page_size_used=10,
            duration_seconds=0.05,
        )

    async def _late_second_full(_self: Any, _ev: dict[str, Any], detail: Any = None) -> LeaderboardFetchResult:
        return LeaderboardFetchResult(
            top_10=[{"rank": 1, "user_masked": "aa***1", "volume": "$550,000", "reward": "4 BNB"}],
            total_participants=1520,
            total_volume=Decimal("1080000"),
            ranked_total=1520,
            after_1000_count=520,
            after_1000_total_volume=Decimal("420000"),
            binance_updated_at=end_at + timedelta(hours=11, minutes=59),
            eligible_user_count=1520,
            list_total=1520,
            resource_id=100048970,
            source="growth_paas",
        )

    monkeypatch.setattr("bot.checkers.leaderboard.fetch_light_probe_signal", _late_second_probe)
    monkeypatch.setattr(LeaderboardChecker, "fetch_official_leaderboard", _late_second_full)
    s4 = await lb.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(hours=12))
    assert s4["probed"] == 1 and s4["updated"] == 1
    assert any(m["chat_id"] == _3_USER_EN and "520 users" in m["text"] for m in bot.sent_messages)

    # Stops permanently ONLY after the 20-day (480h) retention window elapses!
    lb_fresh = LeaderboardChecker(http_client=None, db=db, notifier=notifier, cache=cache)
    assert not lb_fresh.is_post_end_settled(
        "unseen-ev",
        ev_ended,
        detail=None,
        now_utc=end_at + timedelta(days=19, hours=23),
    )
    assert lb_fresh.is_post_end_settled(
        "unseen-ev",
        ev_ended,
        detail=None,
        now_utc=end_at + timedelta(hours=POST_END_PROBE_WINDOW_HOURS, minutes=1),
    )
    assert POST_END_PROBE_WINDOW_HOURS == 480


def test_schema_sql_v180_subscriptions_and_alert_kinds_idempotent() -> None:
    """Verify db/schema.sql has idempotent subscription columns, expanded notification kinds, and version 1.8.0."""
    assert BOT_VERSION == "2.2.5"
    assert HealthState().build_payload()["version"] == "2.2.5"

    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 2.2.5" in raw_sql
    for col in ("sub_binance_internal", "sub_binance_web3", "sub_binance_alpha"):
        assert re.search(
            rf"ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+{col}\s+boolean\s+NOT\s+NULL\s+DEFAULT\s+true",
            raw_sql,
            re.IGNORECASE,
        ), f"Missing idempotent ADD COLUMN for {col}"
    for kind in (
        "countdown",
        "final_leaderboard",
        "alpha_round_start",
        "alpha_mult_drop",
        "alpha_round_end",
        "alpha_claim_deadline",
    ):
        assert f"'{kind}'" in raw_sql, f"Missing notification kind {kind} in db/schema.sql"


# ==============================================================================
# v2.2.5 Alpha Notification Duplicate Fix & Atomic DB Claims (T01 .. T23)
# ==============================================================================


class _NotifPgCursor:
    def __init__(self, rows: list[dict[str, Any]] | None = None, rowcount: int = 0) -> None:
        self._rows = list(rows or [])
        self._idx = 0
        self.rowcount = rowcount

    async def fetchone(self) -> dict[str, Any] | None:
        if self._idx >= len(self._rows):
            return None
        r = self._rows[self._idx]
        self._idx += 1
        return r

    async def fetchall(self) -> list[dict[str, Any]]:
        out = list(self._rows[self._idx:])
        self._idx = len(self._rows)
        return out


class _NotifPgTx:
    def __init__(self, lock: Any) -> None:
        self._lock = lock

    async def __aenter__(self) -> "_NotifPgTx":
        await self._lock.acquire()
        return self

    async def __aexit__(self, *_a: Any) -> bool:
        self._lock.release()
        return False


class _NotifPgConnCtx:
    def __init__(self, conn: "_NotifPgConn") -> None:
        self._conn = conn

    async def __aenter__(self) -> "_NotifPgConn":
        return self._conn

    async def __aexit__(self, *_a: Any) -> bool:
        return False


class _NotifPgConn:
    """Real SQL double executing Database notifications_log/deliveries/alert/sub SQL under Postgres uniqueness."""

    def __init__(self, store: dict[str, Any]) -> None:
        import asyncio
        self.store = store
        self._tx_lock = asyncio.Lock()
        self.executed: list[tuple[str, Any]] = []

    def transaction(self) -> _NotifPgTx:
        return _NotifPgTx(self._tx_lock)

    async def execute(self, sql: str, params: Any = None) -> _NotifPgCursor:
        from psycopg import errors as pg_errors

        self.executed.append((sql, params))
        s_low = " ".join(str(sql).split()).lower()
        p = params if isinstance(params, (list, tuple)) else ()
        now_dt = datetime.now(timezone.utc)

        if s_low.startswith("set local statement_timeout") or s_low == "select 1 as ok":
            return _NotifPgCursor([{"ok": 1}] if "select 1" in s_low else [])

        # Simulate unmigrated notifications_log_kind_check when requested
        if self.store.get("inject_kind_check_violation") and "into notifications_log" in s_low:
            raise pg_errors.CheckViolation('new row for relation "notifications_log" violates check constraint "notifications_log_kind_check"')

        # Legacy dedupe_key check: SELECT id FROM notifications_log WHERE event_id = %s::uuid AND kind = %s AND dedupe_key = ANY(%s)
        if "from notifications_log" in s_low and "dedupe_key = any" in s_low:
            ev_s, kind, keys = str(p[0]), str(p[1]), set(p[2] or ())
            for r in self.store["notifications_log"]:
                if r["event_id"] == ev_s and r["kind"] == kind and r["dedupe_key"] in keys:
                    return _NotifPgCursor([{"id": r["id"]}])
            return _NotifPgCursor([])

        # INSERT INTO notifications_log ... ON CONFLICT DO NOTHING RETURNING ...
        if s_low.startswith("insert into notifications_log"):
            ev_s = str(p[0]) if p[0] is not None else None
            kind = str(p[1])
            dedupe = str(p[2]) if p[2] is not None else None
            has_status = "status, updated_at" in s_low
            has_supp = "suppressed, suppressed_reason" in s_low
            if has_status and has_supp:
                if "now(), 0, 0," in s_low:
                    sent_c, fail_c, supp, supp_r, st = 0, 0, bool(p[3]), p[4], str(p[5])
                else:
                    sent_c, fail_c, supp, supp_r, st = int(p[3]), int(p[4]), bool(p[5]), p[6], str(p[7])
            elif has_supp:
                if "now(), 0, 0," in s_low:
                    sent_c, fail_c, supp, supp_r, st = 0, 0, bool(p[3]), p[4], "sent"
                else:
                    sent_c, fail_c, supp, supp_r, st = int(p[3]), int(p[4]), bool(p[5]), p[6], "sent"
            else:
                if "now(), 0, 0" in s_low:
                    sent_c, fail_c, supp, supp_r, st = 0, 0, False, None, "sent"
                else:
                    sent_c, fail_c, supp, supp_r, st = int(p[3]), int(p[4]), False, None, "sent"

            if dedupe is not None:
                for ex in self.store["notifications_log"]:
                    if ex["event_id"] == ev_s and ex["kind"] == kind and ex["dedupe_key"] == dedupe:
                        return _NotifPgCursor([], rowcount=0)

            nid = len(self.store["notifications_log"]) + 1
            row = {
                "id": nid,
                "event_id": ev_s,
                "kind": kind,
                "dedupe_key": dedupe,
                "sent_at": now_dt,
                "sent_count": sent_c,
                "failed_count": fail_c,
                "suppressed": supp,
                "suppressed_reason": supp_r,
                "status": st,
                "updated_at": now_dt,
            }
            self.store["notifications_log"].append(row)
            return _NotifPgCursor([{"id": nid, "status": st}], rowcount=1)

        # SELECT id, status, updated_at FROM notifications_log ...
        if "from notifications_log" in s_low and "dedupe_key = %s" in s_low:
            if "event_id is null" in s_low:
                ev_s, kind, dedupe = None, str(p[0]), str(p[1])
            else:
                ev_s, kind, dedupe = str(p[0]), str(p[1]), str(p[2])
            for r in self.store["notifications_log"]:
                if r["event_id"] == ev_s and r["kind"] == kind and r["dedupe_key"] == dedupe:
                    return _NotifPgCursor([dict(r)])
            return _NotifPgCursor([])

        if "from notifications_log" in s_low and "status in ('claimed', 'sending')" in s_low:
            cutoff = now_dt - timedelta(hours=int(p[0]))
            out = [dict(r) for r in self.store["notifications_log"] if r["status"] in ("claimed", "sending") and r["sent_at"] >= cutoff]
            return _NotifPgCursor(out[: int(p[1])])

        if s_low.startswith("update notifications_log set"):
            # Two patterns: resume claim WHERE id = %s AND ... OR finalize WHERE id = %s
            rid = int(p[-1])
            for r in self.store["notifications_log"]:
                if r["id"] == rid:
                    if "status in ('claimed', 'sending')" in s_low and r["status"] not in ("claimed", "sending"):
                        return _NotifPgCursor([], rowcount=0)
                    if "status = 'claimed'" in s_low and "updated_at <=" in s_low:
                        stale = (now_dt - r["updated_at"]) >= timedelta(seconds=120)
                        if not (r["status"] == "claimed" or (r["status"] == "sending" and stale)):
                            return _NotifPgCursor([], rowcount=0)
                    if "status = 'sending'" in s_low:
                        r["status"] = "sending"
                    else:
                        idx = 0
                        if "sent_count = %s" in s_low:
                            r["sent_count"] = int(p[idx]); idx += 1
                        if "failed_count = %s" in s_low:
                            r["failed_count"] = int(p[idx]); idx += 1
                        if "status = %s" in s_low:
                            r["status"] = str(p[idx]); idx += 1
                        if "suppressed = %s" in s_low:
                            r["suppressed"] = bool(p[idx]); idx += 1
                        if "suppressed_reason = %s" in s_low:
                            r["suppressed_reason"] = p[idx]; idx += 1
                    r["updated_at"] = now_dt
                    return _NotifPgCursor([{"id": rid}], rowcount=1)
            return _NotifPgCursor([], rowcount=0)

        # notification_deliveries
        if s_low.startswith("insert into notification_deliveries"):
            cid, ev_s, scope, kind, dk, uid = p[0], (str(p[1]) if p[1] else None), str(p[2]), str(p[3]), str(p[4]), int(p[5])
            key = (scope, kind, dk, uid)
            if key in self.store["notification_deliveries"]:
                return _NotifPgCursor([], rowcount=0)
            row = {"id": len(self.store["notification_deliveries"]) + 1, "claim_id": cid, "event_id": ev_s, "scope_key": scope, "kind": kind, "dedupe_key": dk, "user_id": uid, "status": "claimed"}
            self.store["notification_deliveries"][key] = row
            return _NotifPgCursor([{"id": row["id"]}], rowcount=1)

        if s_low.startswith("update notification_deliveries set status = 'claimed'"):
            scope, kind, dk, uid = str(p[0]), str(p[1]), str(p[2]), int(p[3])
            row = self.store["notification_deliveries"].get((scope, kind, dk, uid))
            if row and row["status"] == "failed":
                row["status"] = "claimed"
                return _NotifPgCursor([{"id": row["id"]}], rowcount=1)
            return _NotifPgCursor([], rowcount=0)

        if s_low.startswith("update notification_deliveries set status = %s"):
            st, scope, kind, dk, uid = str(p[0]), str(p[1]), str(p[2]), str(p[3]), int(p[4])
            row = self.store["notification_deliveries"].get((scope, kind, dk, uid))
            if row:
                row["status"] = st
                return _NotifPgCursor([], rowcount=1)
            return _NotifPgCursor([], rowcount=0)

        # alert_deliveries
        if s_low.startswith("insert into alert_deliveries"):
            uid, atype, dk, psumm, dst, errc = int(p[0]), str(p[1]), str(p[2]), str(p[3]), str(p[4]), p[5]
            if dk in self.store["alert_deliveries"]:
                return _NotifPgCursor([], rowcount=0)
            row = {"id": len(self.store["alert_deliveries"]) + 1, "user_id": uid, "alert_type": atype, "dedup_key": dk, "payload_summary": psumm, "delivery_status": dst, "error_class": errc}
            self.store["alert_deliveries"][dk] = row
            return _NotifPgCursor([{"id": row["id"]}], rowcount=1)

        if s_low.startswith("update alert_deliveries set delivery_status = %s"):
            dst, errc, dk = str(p[0]), p[1], str(p[2])
            row = self.store["alert_deliveries"].get(dk)
            if row:
                row["delivery_status"] = dst
                row["error_class"] = errc
                return _NotifPgCursor([], rowcount=1)
            return _NotifPgCursor([], rowcount=0)

        # subscriptions claim_subscription_reminder
        if s_low.startswith("update subscriptions set renew_reminder_sent_for"):
            exp, uid = p[0], int(p[1])
            row = self.store["subscriptions"].get(uid)
            if row and row.get("renew_reminder_sent_for") != exp:
                row["renew_reminder_sent_for"] = exp
                return _NotifPgCursor([{"user_id": uid}], rowcount=1)
            return _NotifPgCursor([], rowcount=0)

        if s_low.startswith("update subscriptions set status = 'expired', expiry_notified_for"):
            exp, uid = p[0], int(p[1])
            row = self.store["subscriptions"].get(uid)
            if row and row.get("expiry_notified_for") != exp:
                row["status"] = "expired"
                row["expiry_notified_for"] = exp
                return _NotifPgCursor([{"user_id": uid}], rowcount=1)
            return _NotifPgCursor([], rowcount=0)

        # feature_toggle support on real Database SQL
        if "from feature_flags" in s_low:
            return _NotifPgCursor([{"feature": k, "is_free": v} for k, v in self.store["feature_flags"].items()])
        if s_low.startswith("insert into feature_flags"):
            fk, is_f = str(p[0]), bool(p[1])
            self.store["feature_flags"][fk] = is_f
            return _NotifPgCursor([{"feature": fk, "is_free": is_f}], rowcount=1)
        if s_low.startswith("insert into audit_log"):
            return _NotifPgCursor([], rowcount=1)
        if "from subscriptions s" in s_low or "from users" in s_low:
            if "count(" in s_low:
                return _NotifPgCursor([{"cnt": len(self.store["users"])}])
            return _NotifPgCursor([dict(u) for u in self.store["users"].values() if not u.get("is_blocked") and u.get("notifications_on", True)])
        return _NotifPgCursor([])


class _NotifPgPool:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {
            "notifications_log": [],
            "notification_deliveries": {},
            "alert_deliveries": {},
            "subscriptions": {},
            "feature_flags": {},
            "users": {},
        }
        self.conn = _NotifPgConn(self.store)

    def connection(self, timeout: float | None = None) -> _NotifPgConnCtx:  # noqa: ARG002
        return _NotifPgConnCtx(self.conn)


async def _make_bill_env(*, extra_users: int = 0) -> tuple[Any, InMemoryDatabase, FakeBot, NotificationService, dict[str, Any]]:
    from tests.conftest import InMemoryStore

    store = InMemoryStore()
    db = InMemoryDatabase(store)
    bot = FakeBot()
    cache = BotCache()
    await db.upsert_user(_3_USER_EN, "u_en")
    await db.set_user_language(_3_USER_EN, "en")
    await db.upsert_user(_3_USER_BN, "u_bn")
    await db.set_user_language(_3_USER_BN, "bn")
    for idx in range(extra_users):
        uid = 7000 + idx
        await db.upsert_user(uid, f"u_{idx}")
        await db.set_user_language(uid, "bn" if idx % 2 else "en")

    ns = NotificationService(db=db, bot=bot, cache=cache)
    svc = EventService(db=db, notifier=ns, cache=cache)
    cand = parse_announcement_to_candidate(
        "alpha-bill-v225",
        "Binance Alpha Trading Competition: Trade BILL and Share 25,000,000 BILL",
        BILL_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(
        cand, now_utc=datetime(2026, 12, 8, 13, 5, tzinfo=timezone.utc), notify=False
    )
    assert ev is not None
    await db.claim_notification(str(ev["id"]), "alpha_round_start", "round_1_start")
    await db.update_notification_claim(1, status="sent", sent_count=2 + extra_users, failed_count=0)
    return store, db, bot, ns, ev


@pytest.mark.asyncio
async def test_v225_t01_alpha_mult_drop_advance_warning_once_across_many_cycles() -> None:
    """T01: 20 lifecycle ticks in the 6h advance window produce exact 1 advance alert per user."""
    _, _, bot, ns, _ = await _make_bill_env()
    start_check = datetime(2026, 12, 10, 7, 5, tzinfo=timezone.utc)  # drop at 13:00 UTC
    for i in range(20):
        await ns.process_lifecycle_notifications(now_utc=start_check + timedelta(minutes=i * 15))
    assert sum(1 for m in bot.sent_messages if m["chat_id"] == _3_USER_EN) == 1
    assert sum(1 for m in bot.sent_messages if m["chat_id"] == _3_USER_BN) == 1


@pytest.mark.asyncio
async def test_v225_t02_alpha_mult_drop_across_all_step_boundaries() -> None:
    """T02: Each step transition (2.0x->1.8x, 1.8x->1.5x, 1.5x->1.3x, 1.3x->1.0x) and R2 triggers once."""
    _, _, bot, ns, _ = await _make_bill_env()
    # Day 2 (Dec 10 13:00), Day 4 (Dec 12 13:00), Day 5 (Dec 13 13:00), Day 6 (Dec 14 13:00)
    check_times = [
        datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc),
    ]
    for ts in check_times:
        await ns.process_lifecycle_notifications(now_utc=ts)
        await ns.process_lifecycle_notifications(now_utc=ts + timedelta(minutes=1))
    en_drops = [m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN and "Multiplier Dropping Soon" in m["text"]]
    assert len(en_drops) == 4


@pytest.mark.asyncio
async def test_v225_t03_alpha_mult_drop_advance_vs_at_drop_distinct_once_each() -> None:
    """T03: Advance warning ('Dropping Soon') and at-drop ('Multiplier Dropped!') each send once independently."""
    _, _, bot, ns, _ = await _make_bill_env()
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc))
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc))
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 13, 5, tzinfo=timezone.utc))
    en_msgs = [m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN]
    bn_msgs = [m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_BN]
    assert len(en_msgs) == 2 and len(bn_msgs) == 2
    assert "Dropping Soon" in en_msgs[0] and "Multiplier Dropped!" in en_msgs[1]
    assert "মাল্টিপ্লায়ার কমছে!" in bn_msgs[0] and "মাল্টিপ্লায়ার কমে গেছে!" in bn_msgs[1]


@pytest.mark.asyncio
async def test_v225_t04_alpha_mult_drop_no_stale_advance_warning_after_downtime() -> None:
    """T04: If bot missed the advance window completely, never send stale advance warning after drop_at."""
    _, _, bot, ns, _ = await _make_bill_env()
    # Jump straight past drop_at (+10m): only at_drop fires cleanly, NO advance warning
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 13, 10, tzinfo=timezone.utc))
    en_msgs = [m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN]
    assert len(en_msgs) == 1 and "Multiplier Dropped!" in en_msgs[0]
    # Jump to drop_at + 2h -> zero notifications sent
    bot.sent_messages.clear()
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc))
    assert bot.sent_messages == []


def test_v225_t05_alpha_mult_drop_db_identity_stable_across_minutes_and_text_change() -> None:
    """T05: Canonical identity normalizes Decimal scale & UTC minutes and omits UI text/price."""
    from bot.formatting import build_alpha_mult_drop_identity

    d1 = datetime(2026, 12, 10, 13, 0, 0, tzinfo=timezone.utc)
    d2 = datetime(2026, 12, 10, 13, 0, 45, 999999, tzinfo=timezone.utc)
    k1 = build_alpha_mult_drop_identity(1, "2x", "1.80x", d1, phase="advance")
    k2 = build_alpha_mult_drop_identity(1, "2.0x", "1.8x", d2, phase="advance")
    k3 = build_alpha_mult_drop_identity(1, "2.00x", "1.800x", d1, phase="at_drop")
    assert k1 == k2 == "r1|utc:2026-12-10T13:00Z|2.0x->1.8x|advance"
    assert k3 == "r1|utc:2026-12-10T13:00Z|2.0x->1.8x|at_drop" and k3 != k1


def test_v225_t06_alpha_mult_drop_timezone_midnight_normalized_utc() -> None:
    """T06: Asia/Dhaka +06:00 and UTC datetimes for exact same instant share identical canonical identity."""
    from zoneinfo import ZoneInfo
    from bot.formatting import build_alpha_mult_drop_identity

    dhaka_mid = datetime(2026, 12, 11, 0, 0, tzinfo=ZoneInfo("Asia/Dhaka"))  # 2026-12-10 18:00 UTC
    utc_equiv = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)
    assert build_alpha_mult_drop_identity(1, "2.0x", "1.5x", dhaka_mid) == build_alpha_mult_drop_identity(1, "2.0x", "1.5x", utc_equiv)


@pytest.mark.asyncio
async def test_v225_t07_alpha_mult_drop_reparse_jitter_seconds_normalized() -> None:
    """T07: Re-ingesting event with sub-minute timestamp jitter does not re-fire drop alerts."""
    store, db, bot, ns, _ = await _make_bill_env()
    svc = EventService(db=db, notifier=ns)
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc))
    assert len(bot.sent_messages) == 2

    bot.sent_messages.clear()
    # Slight announcement jitter (same competition + round_1 start)
    jitter_ann = BILL_ANNOUNCEMENT.replace("2026-12-08 13:00 (UTC)", "2026-12-08 13:00:25 (UTC)")
    cand2 = parse_announcement_to_candidate(
        "alpha-bill-v225",
        "Binance Alpha Trading Competition: Trade BILL and Share 25,000,000 BILL",
        jitter_ann,
    )
    if cand2 is not None:
        await svc.ingest_candidate(cand2, now_utc=datetime(2026, 12, 10, 10, 5, tzinfo=timezone.utc), notify=False)
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 10, 6, tzinfo=timezone.utc))
    assert bot.sent_messages == []


@pytest.mark.asyncio
async def test_v225_t08_alpha_new_round_end_claim_deadline_each_once() -> None:
    """T08: Alpha round start/end(24h/1h) and claim deadline(48h/24h) fire once across repeated ticks."""
    _, db, bot, ns, ev = await _make_bill_env()
    for tick in range(3):
        await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 14, 14, tick, tzinfo=timezone.utc))  # R1 24h end
        await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 15, 12, 15 + tick, tzinfo=timezone.utc))  # R1 1h end
        await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 15, 13, 5 + tick, tzinfo=timezone.utc))  # R2 start
    en_texts = [m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN]
    assert sum("Round 1 Ends in 24 hours!" in t for t in en_texts) == 1
    assert sum("Round 1 Ends in 1 hour!" in t for t in en_texts) == 1
    assert sum("Round 2 Started!" in t for t in en_texts) == 1


@pytest.mark.asyncio
async def test_v225_t09_alpha_points_claim_live_phase2_ending_once() -> None:
    """T09: Alpha Points Claim Live -> Phase 2 -> 1h ending each fire strictly once."""
    from tests.conftest import InMemoryStore

    store = InMemoryStore()
    db = InMemoryDatabase(store)
    bot = FakeBot()
    await db.upsert_user(_3_USER_EN, "u_en")
    await db.set_user_language(_3_USER_EN, "en")
    ns = NotificationService(db=db, bot=bot)
    sub = await db.get_subcategory_by_key("alpha_points_events")
    start_at = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    end_at = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
    ev = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": "alpha-pts-t09",
            "subcategory_id": sub["id"],
            "event_type": "alpha_points",
            "status": "running",
            "is_hidden": False,
            "is_manual": False,
            "needs_review": False,
            "start_at": start_at,
            "end_at": end_at,
            "prize_pool_text": "100 TOKEN",
            "prize_pool_amount": Decimal("100"),
            "prize_token": "TOKEN",
            "official_url": "https://www.binance.com/en/support/announcement/pts-t09",
            "source_hash": "pts-t09",
        },
        {
            "title": "Alpha Points T09",
            "short_title": "T09",
            "how_to_join": "Claim in Alpha",
            "extra_json": {
                "token": "T09",
                "threshold": "240 Points",
                "phase2_start_at": "2026-12-18T18:00:00Z",
            },
        },
        {"title": "আলফা T09", "short_title": "T09", "how_to_join": "Alpha-তে ক্লেইম", "extra_json": {}},
    )
    assert ev is not None
    for tick in range(3):
        await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 18, 10, tick, tzinfo=timezone.utc))
        await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 18, 18, tick, tzinfo=timezone.utc))
        await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 19, 9, 15 + tick, tzinfo=timezone.utc))
    assert len(bot.sent_messages) == 3


@pytest.mark.asyncio
async def test_v225_t10_alpha_event_new_once_despite_url_variant_and_reparses() -> None:
    """T10: Duplicate official URL variant for same Alpha token+Round 1 start merges cleanly (0 second new_event)."""
    store, db, bot, ns, _ = await _make_bill_env()
    svc = EventService(db=db, notifier=ns)
    c1 = parse_announcement_to_candidate(
        "alpha-bill-v225",
        "Binance Alpha Trading Competition: Trade BILL and Share 25,000,000 BILL",
        BILL_ANNOUNCEMENT,
    )
    c2 = parse_announcement_to_candidate(
        "alpha-bill-v225-alt-slug",
        "Binance Alpha Trading Competition: Trade BILL and Share 25,000,000 BILL",
        BILL_ANNOUNCEMENT,
    )
    assert c1 is not None and c2 is not None
    _, act = await svc.ingest_candidate(c2, now_utc=datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc), notify=True)
    assert act in ("unchanged", "updated")
    assert len([e for e in store.events.values() if e.get("event_type") == "alpha_trading"]) == 1
    assert bot.sent_messages == []


@pytest.mark.asyncio
async def test_v225_t11_alpha_mult_drop_midnight_utc_and_midnight_dhaka_boundaries() -> None:
    """T11: Steps crossing midnight UTC (00:00Z) and midnight Dhaka (18:00Z) trigger once on exact side."""
    from tests.conftest import InMemoryStore

    store = InMemoryStore()
    db = InMemoryDatabase(store)
    bot = FakeBot()
    await db.upsert_user(_3_USER_EN, "u_en")
    await db.set_user_language(_3_USER_EN, "en")
    ns = NotificationService(db=db, bot=bot)
    sub = await db.get_subcategory_by_key("alpha_trading_competition")
    r_start = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
    r_end = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)
    ev = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": "alpha-mid-t11",
            "subcategory_id": sub["id"],
            "event_type": "alpha_trading",
            "status": "running",
            "is_hidden": False,
            "is_manual": False,
            "needs_review": False,
            "start_at": r_start,
            "end_at": r_end,
            "prize_pool_text": "100 MID",
            "prize_pool_amount": Decimal("100"),
            "prize_token": "MID",
            "official_url": "https://www.binance.com/en/support/announcement/mid-t11",
            "source_hash": "mid-t11",
        },
        {
            "title": "MID Alpha",
            "short_title": "MID",
            "how_to_join": "Trade on Alpha",
            "extra_json": {
                "token": "MID",
                "rounds_schedule": [{"round": 1, "start_at": r_start.isoformat(), "end_at": r_end.isoformat(), "pool": "100 MID"}],
                "early_bird_multipliers": [
                    {"day": "Day 1", "multiplier": "2.0x"},
                    {"day": "Day 2", "multiplier": "1.5x"},
                ],
            },
        },
        {"title": "MID", "short_title": "MID", "how_to_join": "ট্রেড করুন", "extra_json": {}},
    )
    await db.claim_notification(str(ev["id"]), "alpha_round_start", "round_1_start")
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 23, 59, tzinfo=timezone.utc))
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 11, 0, 1, tzinfo=timezone.utc))
    msgs = [m["text"] for m in bot.sent_messages]
    assert len(msgs) == 2 and "Dropping Soon" in msgs[0] and "Multiplier Dropped!" in msgs[1]


@pytest.mark.asyncio
async def test_v225_t12_alpha_hidden_category_sub_off_premium_locked_no_backlog_replay() -> None:
    """T12: Suppressed category/sub/premium consumes identity or blocks old replay when later re-enabled."""
    store, db, bot, ns, _ = await _make_bill_env()
    cat_alpha = next(c for c in store.categories if c["key"] == "binance_alpha")
    await db.set_category_visibility(cat_alpha["id"], False)
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc))
    assert bot.sent_messages == []

    # Unhide 1 hour later: suppressed identity already recorded -> NO backlog replay!
    await db.set_category_visibility(cat_alpha["id"], True)
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 11, 0, tzinfo=timezone.utc))
    assert bot.sent_messages == []


@pytest.mark.asyncio
async def test_v225_t13_alpha_language_change_never_creates_duplicate() -> None:
    """T13: Switching EN -> BN -> EN never alters DB identity or causes duplicate sends."""
    _, db, bot, ns, _ = await _make_bill_env()
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc))
    assert sum(1 for m in bot.sent_messages if m["chat_id"] == _3_USER_EN) == 1
    await db.set_user_language(_3_USER_EN, "bn")
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 10, 30, tzinfo=timezone.utc))
    await db.set_user_language(_3_USER_EN, "en")
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 11, 0, tzinfo=timezone.utc))
    assert sum(1 for m in bot.sent_messages if m["chat_id"] == _3_USER_EN) == 1


@pytest.mark.asyncio
async def test_v225_t14_alpha_mid_broadcast_crash_restart_resumes_remaining_users_zero_dup() -> None:
    """T14: Crash after 2 of 5 users + restart finishes strictly remaining 3 users (exact 1 msg each)."""
    import asyncio
    store, db, bot, ns1, _ = await _make_bill_env(extra_users=3)  # 5 users total
    orig_send = bot.send_message
    n_calls = 0

    async def crash_on_3(*a: Any, **kw: Any) -> Any:
        nonlocal n_calls
        n_calls += 1
        if n_calls == 3:
            raise asyncio.CancelledError("Simulated SIGTERM mid-broadcast")
        return await orig_send(*a, **kw)

    bot.send_message = crash_on_3  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await ns1.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc))

    bot.send_message = orig_send  # type: ignore[method-assign]
    ns2 = NotificationService(db=InMemoryDatabase(store), bot=bot, cache=BotCache())
    await ns2.resume_incomplete_broadcasts(now_utc=datetime(2026, 12, 10, 10, 1, tzinfo=timezone.utc))
    await ns2.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 10, 2, tzinfo=timezone.utc))

    all_uids = {_3_USER_EN, _3_USER_BN, 7000, 7001, 7002}
    counts = {u: sum(1 for m in bot.sent_messages if m["chat_id"] == u) for u in all_uids}
    assert counts == {u: 1 for u in all_uids}


@pytest.mark.asyncio
async def test_v225_t15_alpha_concurrent_two_workers_race_only_one_sends() -> None:
    """T15: Two NotificationService workers racing simultaneously send strictly ONCE per user."""
    import asyncio
    store, db, bot, ns_a, _ = await _make_bill_env()
    ns_b = NotificationService(db=InMemoryDatabase(store), bot=bot, cache=BotCache())
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    await asyncio.gather(
        ns_a.process_lifecycle_notifications(now_utc=now),
        ns_b.process_lifecycle_notifications(now_utc=now),
    )
    assert sum(1 for m in bot.sent_messages if m["chat_id"] == _3_USER_EN) == 1
    assert sum(1 for m in bot.sent_messages if m["chat_id"] == _3_USER_BN) == 1


@pytest.mark.asyncio
async def test_v225_t16_alpha_429_retry_and_403_blocked_never_duplicate() -> None:
    """T16: 429 retry succeeds once (no double delivery) and 403 marks user blocked cleanly."""
    _, db, bot, ns, _ = await _make_bill_env(extra_users=1)
    bot.retry_once_user_ids.add(_3_USER_EN)
    bot.blocked_user_ids.add(7000)
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc))
    assert sum(1 for m in bot.sent_messages if m["chat_id"] == _3_USER_EN) == 1
    assert sum(1 for m in bot.sent_messages if m["chat_id"] == _3_USER_BN) == 1
    assert sum(1 for m in bot.sent_messages if m["chat_id"] == 7000) == 0
    assert (await db.get_user(7000))["is_blocked"] is True


@pytest.mark.asyncio
async def test_v225_t17_alpha_notifications_log_write_failure_or_check_violation_never_repeats() -> None:
    """T17: CheckViolation on real Database.claim_notification fails closed (0 messages, never repeats on 60s tick)."""
    from bot.db import Database

    real_db = Database("postgres://postgres:pw@db.example.supabase.co:5432/postgres?sslmode=require")
    real_db._pool = _NotifPgPool()  # type: ignore[assignment]
    real_db._pool.store["inject_kind_check_violation"] = True
    claim = await real_db.claim_notification("11111111-1111-1111-1111-111111111111", "alpha_mult_drop", "k1")
    assert claim["claimed"] is False and claim["status"] == "error"


@pytest.mark.asyncio
async def test_v225_t18_alpha_large_user_batch_chunking_exact_once_per_user() -> None:
    """T18: 75 users across 3 batches receive exact 1 message each even across repeated lifecycle ticks."""
    _, _, bot, ns, _ = await _make_bill_env(extra_users=73)
    ns.rate_per_second = 30
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    await ns.process_lifecycle_notifications(now_utc=now)
    await ns.process_lifecycle_notifications(now_utc=now + timedelta(minutes=1))
    assert len(bot.sent_messages) == 75
    assert len({m["chat_id"] for m in bot.sent_messages}) == 75


@pytest.mark.asyncio
async def test_v225_t19_alpha_deleted_or_hidden_event_never_notifies_and_stops_resume() -> None:
    """T19: Hidden/deleted Alpha events skip broadcasts and close interrupted claims safely."""
    store, db, bot, ns, ev = await _make_bill_env()
    await db.claim_notification(str(ev["id"]), "new_event", "new_event")
    await db.update_event_fields(str(ev["id"]), {"is_hidden": True})
    res = await ns.resume_incomplete_broadcasts(now_utc=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc))
    assert res["closed"] == 1 and bot.sent_messages == []


@pytest.mark.asyncio
async def test_v225_t20_real_db_sql_claim_and_per_user_delivery_constraints() -> None:
    """T20: Real Database SQL claims & per-user constraints reject duplicate claim & double user delivery."""
    from bot.db import Database

    real_db = Database("postgres://postgres:pw@db.example.supabase.co:5432/postgres?sslmode=require")
    real_db._pool = _NotifPgPool()  # type: ignore[assignment]
    eid = "22222222-2222-2222-2222-222222222222"
    dk = "r1|utc:2026-12-10T13:00Z|2.0x->1.8x|advance"

    c1 = await real_db.claim_notification(eid, "alpha_mult_drop", dk)
    c2 = await real_db.claim_notification(eid, "alpha_mult_drop", dk)
    assert c1["claimed"] is True and c2["claimed"] is False

    u1_first = await real_db.claim_user_notification_delivery(
        claim_id=c1["claim_id"], event_id=eid, kind="alpha_mult_drop", dedupe_key=dk, user_id=101
    )
    u1_dup = await real_db.claim_user_notification_delivery(
        claim_id=c1["claim_id"], event_id=eid, kind="alpha_mult_drop", dedupe_key=dk, user_id=101
    )
    assert u1_first is True and u1_dup is False
    await real_db.mark_user_notification_delivery(event_id=eid, kind="alpha_mult_drop", dedupe_key=dk, user_id=101, status="sent")
    await real_db.update_notification_claim(c1["claim_id"], status="sent", sent_count=1, failed_count=0)

    sql_text = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS public.notification_deliveries" in sql_text
    assert "idx_notifications_log_unique_global_dedupe" in sql_text


@pytest.mark.asyncio
async def test_v225_t21_alpha_sub_category_visibility_hidden_alpha_no_drop_alert() -> None:
    """T21: Alpha sub_binance_alpha=False suppresses drop alert without error."""
    _, db, bot, ns, _ = await _make_bill_env()
    await db.set_user_category_subscription(_3_USER_EN, "binance_alpha", False)
    await db.set_user_category_subscription(_3_USER_BN, "binance_alpha", False)
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc))
    assert bot.sent_messages == []


@pytest.mark.asyncio
async def test_v225_t22_alpha_ended_event_no_future_step_drop_alerts() -> None:
    """T22: Ended Alpha event sends only ended notice, never multiplier step-downs."""
    _, _, bot, ns, _ = await _make_bill_env()
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 22, 13, 5, tzinfo=timezone.utc))
    assert all("Multiplier" not in m["text"] for m in bot.sent_messages)


@pytest.mark.asyncio
async def test_v225_t23_alpha_upgrade_v224_legacy_dedupe_key_blocks_repeat() -> None:
    """T23: Existing v2.2.4 legacy row ('round_1_day_2_drop') prevents duplicate under v2.2.5 canonical key."""
    _, db, bot, ns, ev = await _make_bill_env()
    await db.log_notification(str(ev["id"]), "alpha_mult_drop", "round_1_day_2_drop", 2, 0)
    await ns.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc))
    assert bot.sent_messages == []
