"""Tests for v1.18.0: Alpha Trading FULL Multiplier Schedule, Active 👉 Marker, Unparsable Fallback, Join Guide & Calculator."""

from __future__ import annotations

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
# 5. Version Bump Verification (v1.18.0)
# ---------------------------------------------------------------------------


def test_version_bump_v1140_and_single_schema_sql() -> None:
    """Confirm BOT_VERSION, HealthState payload, and db/schema.sql are bumped to 1.18.0."""
    assert BOT_VERSION == "1.18.0"
    assert HealthState().build_payload()["version"] == "1.18.0"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 1.18.0" in raw_sql[:400]
