"""Comprehensive tests for Alpha updates, Effective Volume Calculator, Per-Category Subscriptions, Spot Countdown, and Event Ended + Post-End Final Leaderboard probing."""

from __future__ import annotations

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
from tests.test_alpha_trading_card import BILL_ANNOUNCEMENT

USER_EN = 6001
USER_BN = 6002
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
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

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
    r1_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    r1_bn = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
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
    drop_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    drop_bn = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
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
    end24_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    assert "Round 1 Ends in 24 hours!" in end24_en

    # 4. Round 1 end warning at 1h remaining (Dec 15 12:15 UTC -> 45m left)
    bot.sent_messages.clear()
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2026, 12, 15, 12, 15, tzinfo=timezone.utc)
    )
    end1_bn = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
    assert "Round 1 শেষ হতে ১ ঘণ্টা বাকি!" in end1_bn

    # 5. Round 2 starts (Dec 15 13:05 UTC) -> Round 2 start notification fires!
    bot.sent_messages.clear()
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2026, 12, 15, 13, 5, tzinfo=timezone.utc)
    )
    r2_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    assert "Round 2 Started!" in r2_en

    # 6. Event ends after Round 2 (Dec 22 13:05 UTC) -> immediate ended notification
    bot.sent_messages.clear()
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2026, 12, 22, 13, 5, tzinfo=timezone.utc)
    )
    ended_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    assert "Alpha Trading — BILL Ended" in ended_en

    # 7. Claim deadline warnings AFTER event has ended (Jan 5 13:00 UTC -> 48h & 24h before!)
    bot.sent_messages.clear()
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2027, 1, 3, 15, 0, tzinfo=timezone.utc)
    )
    claim48_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    assert "Reward Claim Expires in 48 hours!" in claim48_en

    bot.sent_messages.clear()
    await notifier2.process_lifecycle_notifications(
        now_utc=datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc)
    )
    claim24_bn = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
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
    await db.upsert_user(USER_BN, "bn_trader")
    await db.set_user_language(USER_BN, "bn")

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
    u_det = FakeUpdate(USER_BN)
    await browse_handlers.show_event_detail(u_det, ctx, ev_row["id"])
    det_btns = extract_button_texts(u_det.effective_message.replies[0]["reply_markup"])
    assert "⚖️ ইফেক্টিভ ভলিউম ক্যালকুলেটর" in det_btns

    # Tap calculator -> enter Bengali digits "১,০০০" -> pick Day 1-2 (2x) -> tap Yes Rising Trader
    r_prompt = await tap_button(USER_BN, "⚖️ ইফেক্টিভ ভলিউম ক্যালকুলেটর", ctx)
    assert "আসল কেনার" in r_prompt["text"]
    r_days = await tap_button(USER_BN, "১,০০০", ctx)
    day_btns = extract_button_texts(r_days["reply_markup"])
    d12_btn = next(b for b in day_btns if "2.0x" in b)
    r_rising = await tap_button(USER_BN, d12_btn, ctx)
    assert "Rising Trader" in r_rising["text"]
    r_res = await tap_button(USER_BN, "✅ হ্যাঁ — Rising Trader", ctx)
    assert "$2,000 – $2,200" in r_res["text"]
    assert "Binance App" in r_res["text"]

    # Tapping Leaderboard on Alpha Trading clearly notes rank is only visible in Binance App
    u_lb = FakeUpdate(USER_BN)
    await browse_handlers.show_event_leaderboard(u_lb, ctx, ev_row["id"])
    assert "Binance App" in u_lb.effective_message.replies[0]["text"]


@pytest.mark.asyncio
async def test_per_category_notification_subscriptions_persistence_suppression_reon_and_admin_hide_wins() -> None:
    """Verify Profile/Settings 3 independent toggles, persistence across restart, suppression without affecting browsing, re-ON no backlog, and admin hide wins."""
    store = InMemoryStore()
    db = InMemoryDatabase(store)
    cache = BotCache()
    bot = FakeBot()
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

    ctx = FakeContext(bot, {"db": db, "cache": cache})

    # 1. Open Settings (EN) -> tap 🔔 Notification Subscription -> all 3 ON by default
    u_set = FakeUpdate(USER_EN)
    await settings_handlers.show_settings(u_set, ctx)
    set_btns = extract_button_texts(u_set.effective_message.replies[0]["reply_markup"])
    assert "🔔 Notification Subscription" in set_btns

    r_subs = await tap_button(USER_EN, "🔔 Notification Subscription", ctx)
    sub_btns = extract_button_texts(r_subs["reply_markup"])
    assert "🏦 Binance Internal 🟢 ON" in sub_btns
    assert "🌐 Binance Web3 🟢 ON" in sub_btns
    assert "🔺 Binance Alpha 🟢 ON" in sub_btns

    # Toggle Binance Alpha OFF for USER_EN -> confirmation + updated keyboard
    r_alpha_off = await tap_button(USER_EN, "🔺 Binance Alpha 🟢 ON", ctx)
    assert "OFF" in r_alpha_off["text"] and "browsing" in r_alpha_off["text"].lower()
    sub_btns2 = extract_button_texts(r_alpha_off["reply_markup"])
    assert "🏦 Binance Internal 🟢 ON" in sub_btns2
    assert "🌐 Binance Web3 🟢 ON" in sub_btns2
    assert "🔺 Binance Alpha 🔴 OFF" in sub_btns2

    # Open Settings (BN) -> tap 🔔 নোটিফিকেশন সাবস্ক্রিপশন -> toggle Internal OFF for USER_BN
    u_set_bn = FakeUpdate(USER_BN)
    await settings_handlers.show_settings(u_set_bn, ctx)
    assert "🔔 নোটিফিকেশন সাবস্ক্রিপশন" in extract_button_texts(
        u_set_bn.effective_message.replies[0]["reply_markup"]
    )
    await tap_button(USER_BN, "🔔 নোটিফিকেশন সাবস্ক্রিপশন", ctx)
    r_int_off_bn = await tap_button(USER_BN, "🏦 Binance Internal 🟢 ON", ctx)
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
    assert [m["chat_id"] for m in bot.sent_messages] == [USER_BN]

    # USER_EN can STILL browse the Alpha event normally!
    u_browse = FakeUpdate(USER_EN)
    await browse_handlers.show_event_detail(u_browse, ctx2, ev_alpha["id"])
    assert "Alpha Trading — BILL" in u_browse.effective_message.replies[0]["text"]

    # USER_EN turns Binance Alpha back ON -> confirmation, ZERO backlog for ev_alpha!
    bot.sent_messages.clear()
    await settings_handlers.show_notification_subscriptions(FakeUpdate(USER_EN), ctx2)
    r_alpha_on = await tap_button(USER_EN, "🔺 Binance Alpha 🔴 OFF", ctx2)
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
    assert {m["chat_id"] for m in bot.sent_messages} == {USER_EN, USER_BN}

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
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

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
        bn_msg = next(m["text"] for m in countdown_msgs if m["chat_id"] == USER_BN)
        en_msg = next(m["text"] for m in countdown_msgs if m["chat_id"] == USER_EN)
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
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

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
    en_end = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    bn_end = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
    assert "🏁 <b>Season 16 Has Ended</b>" in en_end
    assert "Final leaderboard may still update" in en_end
    assert "🏁 <b>Season 16 শেষ হয়ে গেছে</b>" in bn_end
    assert "চূড়ান্ত লিডারবোর্ড এখনো আপডেট হতে পারে" in bn_end

    # 2. Home Calculator now empty (running-only unchanged!), while Detail card + Detail calculator still work!
    ctx = FakeContext(bot, {"db": db, "cache": cache})
    u_calc_home = FakeUpdate(USER_EN)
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
    final_bn = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
    final_en = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    assert "🏆 <b>Season 16 Final Leaderboard Update</b>" in final_bn
    assert "👥 Top 1,000-এর পরে: <b>৫১০ জন</b>" in final_bn
    assert "🕐 Binance data:" in final_bn and "Update পেয়েছি" in final_bn
    assert "🏆 <b>Season 16 Final Leaderboard Update</b>" in final_en
    assert "👥 After Top 1,000: <b>510 users</b>" in final_en
    assert "🕐 Binance data:" in final_en and "Received" in final_en

    # Ended Spot card now shows ended status + final snapshot + time clarity
    det_en_after = await db.get_event_detail(ev["id"], "en")
    ended_card_en = render_event_detail(ev_ended, det_en_after, "en")
    assert "⚪ Ended" in ended_card_en
    assert "510 users" in ended_card_en
    assert "🕐 Binance data:" in ended_card_en and "Received" in ended_card_en

    # Detail calculator still works on ended event and labels output as Final snapshot
    await browse_handlers.start_spot_reward_calculator(
        FakeUpdate(USER_EN), ctx, ev["id"], origin="detail"
    )
    r_calc_final = await tap_button(USER_EN, "1000", ctx)
    assert "(Final snapshot)" in r_calc_final["text"]

    # Cycle 2 (20m after end): unchanged #1 after post-end change -> NOT settled yet
    bot.sent_messages.clear()
    s2 = await lb.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(minutes=20))
    assert s2["probed"] == 1 and s2["updated"] == 0
    assert bot.sent_messages == []

    # Cycle 3 (25m after end): unchanged #2 after post-end change -> SETTLED!
    s3 = await lb.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(minutes=25))
    assert s3["probed"] == 1
    assert lb.is_post_end_settled(ev["id"], ev_ended, await db.get_event_detail(ev["id"], "en"), now_utc=end_at + timedelta(minutes=25))

    # Cycle 4 (30m after end): settled -> ZERO probes executed!
    calls_before = probe_calls
    s4 = await lb.run_probe_cycle(stagger=False, now_utc=end_at + timedelta(minutes=30))
    assert s4["probed"] == 0 and probe_calls == calls_before

    # 4. Bounded 6h window stop rule: even without any post-end change, probing stops after 6h!
    lb_fresh = LeaderboardChecker(http_client=None, db=db, notifier=notifier, cache=cache)
    assert lb_fresh.is_post_end_settled(
        "unseen-ev",
        ev_ended,
        detail=None,
        now_utc=end_at + timedelta(hours=POST_END_PROBE_WINDOW_HOURS, minutes=1),
    )
    assert POST_END_PROBE_WINDOW_HOURS == 6
    assert POST_END_SETTLE_UNCHANGED_PROBES == 2


def test_schema_sql_v180_subscriptions_and_alert_kinds_idempotent() -> None:
    """Verify db/schema.sql has idempotent subscription columns, expanded notification kinds, and version 1.8.0."""
    assert BOT_VERSION == "1.18.0"
    assert HealthState().build_payload()["version"] == "1.18.0"

    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 1.18.0" in raw_sql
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
