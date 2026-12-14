"""Tests for v1.9.0 Binance Alpha Points Claim System (owner-locked 2026-12-13).

Covers:
1. CMS detection & deterministic parsing (Airdrop + TGE, pool/per-user/slots/threshold/cost/phases/window,
   never inventing missing values, flagging incomplete announcements as needs_review).
2. Two-stage notification (details found + claim live minute-precise + catch-up after sleep +
   dedupe across restarts) plus Phase 1 -> Phase 2 threshold drop & 1h claim-end warnings.
3. Locked BN + EN Alpha Points card, pure Decimal slot estimation, honest remaining-slot disclaimer,
   omission of unknown lines, stale price hiding, and absent -> listed automatic price update with zero spam.
4. Independent 🎁 Alpha Claim Alert / 🎁 আলফা ক্লেইম অ্যালার্ট subscription toggle (persisted, independent
   from Binance Alpha category toggle, while Admin category hide still suppresses everything).
5. Verified BN + EN Alpha Points Join Guide (all 7 verified rules).
6. Single idempotent db/schema.sql v1.9.0 audit & BOT_VERSION bump.
"""

from __future__ import annotations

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
async def test_alpha_points_locked_card_bn_en_and_price_absent_to_listed_no_spam() -> None:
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
    assert BOT_VERSION == "1.14.0"
    assert HealthState().build_payload()["version"] == "1.14.0"

    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 1.14.0" in raw_sql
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
