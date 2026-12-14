"""Tests for locked Alpha Trading Competition card, parser, pricing, notifications, and admin preview parity."""

from __future__ import annotations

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
    assert BOT_VERSION == "1.18.0"
    assert HealthState().build_payload()["version"] == "1.18.0"
