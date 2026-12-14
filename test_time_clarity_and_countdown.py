"""Tests for v1.18.0: Leaderboard Time Clarity + Live Event Countdown Everywhere (BN + EN)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.cache import BotCache
from bot.checkers.leaderboard import (
    LeaderboardChecker,
    clear_after_1000_cache,
)
from bot.config import BOT_VERSION
from bot.formatting import (
    build_event_countdown_lines,
    format_countdown_duration,
    format_dhaka_event_datetime,
    format_leaderboard_time_clarity,
    render_event_detail,
    render_leaderboard_notification_short,
    strip_html_to_plain_text,
)
from bot.handlers import browse as browse_handlers
from bot.health import HealthState
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase

REPO_ROOT = Path(__file__).resolve().parent.parent
OFFICIAL_SPOT_URL = "https://www.binance.com/en/support/announcement/detail/spot-s16-tc"
OFFICIAL_ALPHA_URL = "https://www.binance.com/en/support/announcement/detail/alpha-bill-tc"
OFFICIAL_POINTS_URL = "https://www.binance.com/en/support/announcement/detail/alpha-pts-tc"
OFFICIAL_DEFI_URL = "https://www.binance.com/en/support/announcement/detail/defi-vault-tc"
OFFICIAL_BOOSTER_URL = "https://www.binance.com/en/support/announcement/detail/booster-tc"


def _spot_fixture(status: str = "running") -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    # Ends 2026-12-17 10:00 UTC == 17 Dec 16:00 Dhaka == ১৭ ডিসেম্বর বিকাল ৪:০০ Dhaka
    ev = {
        "id": "spot-tc-1",
        "source": "binance_announcement",
        "source_event_id": "spot-s16-tc",
        "subcategory_id": 1,
        "event_type": "spot_tournament",
        "status": status,
        "is_hidden": False,
        "needs_review": False,
        "start_at": datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc),
        "end_at": datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc),
        "prize_pool_text": "400 BNB",
        "prize_pool_amount": Decimal("400"),
        "prize_token": "BNB",
        "official_url": OFFICIAL_SPOT_URL,
        "locked_fields": [],
    }
    extra = {
        "season": "Season 16",
        "pairs": ["ETH/USDC", "SIGN/USDT"],
        "min_volume": "500 USD",
        "proportional_pool_amount": "80",
        "proportional_pool_token": "BNB",
        "proportional_cap_per_user": "0.1",
    }
    rank_table = [
        {"rank_range": "1-1000", "reward": "320 BNB", "amount": "320", "token": "BNB", "note": "fixed tiers"},
        {"rank_range": "Remaining", "reward": "80 BNB", "amount": "80", "token": "BNB", "note": "proportional, capped at 0.1 BNB"},
    ]
    det_en = {
        "title": "Spot Trading Tournament Season 16",
        "short_title": "Spot Season 16",
        "how_to_join": "Trade eligible pairs",
        "reward_text": "400 BNB",
        "rank_table_json": list(rank_table),
        "extra_json": dict(extra),
    }
    det_bn = {
        "title": "স্পট ট্রেডিং টুর্নামেন্ট Season 16",
        "short_title": "Spot Season 16",
        "how_to_join": "যোগ্য পেয়ারে ট্রেড করুন",
        "reward_text": "400 BNB",
        "rank_table_json": list(rank_table),
        "extra_json": dict(extra),
    }
    return ev, det_en, det_bn


# ---------------------------------------------------------------------------
# 1. Leaderboard Time Clarity (BN/EN, 15-min threshold, date-not-today, final)
# ---------------------------------------------------------------------------


def test_leaderboard_time_clarity_exact_bn_en_and_delay_threshold_and_not_today() -> None:
    """Verify exact owner-locked BN/EN lines, 15-min delay threshold, and date-when-not-today."""
    # 2026-12-14 04:59 UTC == 10:59 Dhaka; 06:01 UTC == 12:01 Dhaka (62 min delay >= 15 min)
    data_utc = datetime(2026, 12, 14, 4, 59, tzinfo=timezone.utc)
    recv_utc = datetime(2026, 12, 14, 6, 1, tzinfo=timezone.utc)
    now_same_day = datetime(2026, 12, 14, 6, 5, tzinfo=timezone.utc)

    bn_lines = format_leaderboard_time_clarity(data_utc, recv_utc, "bn", now_utc=now_same_day)
    en_lines = format_leaderboard_time_clarity(data_utc, recv_utc, "en", now_utc=now_same_day)

    assert bn_lines == [
        "🕐 Binance data: 10:59 Dhaka · Update পেয়েছি 12:01-এ",
        "ℹ️ Binance leaderboard প্রায় ১ ঘণ্টা দেরিতে প্রকাশ করে",
    ]
    assert en_lines == [
        "🕐 Binance data: 10:59 Dhaka · Received 12:01",
        "ℹ️ Binance publishes leaderboard data about 1 hour late",
    ]

    # Boundary: delay 14m 59s (< 15 min) -> ℹ️ omitted, data + received times ALWAYS shown
    recv_14m59s = data_utc + timedelta(minutes=14, seconds=59)
    bn_small = format_leaderboard_time_clarity(data_utc, recv_14m59s, "bn", now_utc=now_same_day)
    en_small = format_leaderboard_time_clarity(data_utc, recv_14m59s, "en", now_utc=now_same_day)
    assert bn_small == ["🕐 Binance data: 10:59 Dhaka · Update পেয়েছি 11:13-এ"]
    assert en_small == ["🕐 Binance data: 10:59 Dhaka · Received 11:13"]

    # Boundary: delay == 15m 0s (>= 15 min) -> ℹ️ shown
    recv_15m = data_utc + timedelta(minutes=15)
    bn_15m = format_leaderboard_time_clarity(data_utc, recv_15m, "bn", now_utc=now_same_day)
    en_15m = format_leaderboard_time_clarity(data_utc, recv_15m, "en", now_utc=now_same_day)
    assert len(bn_15m) == 2 and bn_15m[1].startswith("ℹ️ ")
    assert len(en_15m) == 2 and en_15m[1].startswith("ℹ️ ")

    # Not-today Dhaka calendar date: data on 14 Dec 23:59 Dhaka (17:59 UTC), received 15 Dec 01:02 Dhaka (19:02 UTC)
    data_prev = datetime(2026, 12, 14, 17, 59, tzinfo=timezone.utc)
    recv_next = datetime(2026, 12, 14, 19, 2, tzinfo=timezone.utc)
    now_next = datetime(2026, 12, 14, 19, 10, tzinfo=timezone.utc)  # 15 Dec 01:10 Dhaka
    en_cross = format_leaderboard_time_clarity(data_prev, recv_next, "en", now_utc=now_next)
    bn_cross = format_leaderboard_time_clarity(data_prev, recv_next, "bn", now_utc=now_next)
    assert en_cross[0] == "🕐 Binance data: 14 Dec 23:59 Dhaka · Received 01:02"
    assert bn_cross[0] == "🕐 Binance data: 14 Dec 23:59 Dhaka · Update পেয়েছি 01:02-এ"
    assert len(en_cross) == 2 and len(bn_cross) == 2

    # Both timestamps on a previous day (now is 16 Dec Dhaka)
    now_later = datetime(2026, 12, 16, 4, 0, tzinfo=timezone.utc)
    en_old = format_leaderboard_time_clarity(data_utc, recv_utc, "en", now_utc=now_later)
    assert en_old[0] == "🕐 Binance data: 14 Dec 10:59 Dhaka · Received 14 Dec 12:01"


@pytest.mark.asyncio
async def test_time_clarity_on_spot_card_regular_and_final_notifications_and_persisted_received_at() -> None:
    """Spot card + regular & final leaderboard notifications show persisted received_at and survive restarts."""
    clear_after_1000_cache()
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.upsert_user(7101, "bn_u")
    await db.set_user_language(7101, "bn")
    await db.upsert_user(7102, "en_u")
    await db.set_user_language(7102, "en")

    ev_raw, det_en_raw, det_bn_raw = _spot_fixture()
    svc = EventService(db=db)
    cand = EventCandidate(
        source=ev_raw["source"],
        source_event_id=ev_raw["source_event_id"],
        event_type="spot_tournament",
        start_at=ev_raw["start_at"],
        end_at=ev_raw["end_at"],
        prize_pool_text=ev_raw["prize_pool_text"],
        prize_pool_amount=ev_raw["prize_pool_amount"],
        prize_token=ev_raw["prize_token"],
        official_url=ev_raw["official_url"],
        detail_en=det_en_raw,
        detail_bn=det_bn_raw,
    )
    now_ref = datetime(2026, 12, 14, 6, 1, tzinfo=timezone.utc)  # 12:01 Dhaka
    data_stamp = datetime(2026, 12, 14, 4, 59, tzinfo=timezone.utc)  # 10:59 Dhaka
    ev, _ = await svc.ingest_candidate(cand, now_utc=now_ref, notify=False)
    assert ev is not None

    notifier = NotificationService(db=db, bot=bot)
    lb = LeaderboardChecker(http_client=None, db=db, notifier=notifier)
    changed = await lb.process_snapshot(
        ev,
        top_10=[{"rank": 1, "user_masked": "wh***1", "volume": "500000", "reward": "4"}],
        total_participants=1474,
        after_1000_count=474,
        after_1000_total_volume=Decimal("254395"),
        binance_updated_at=data_stamp,
        received_at=now_ref,
    )
    assert changed is True

    # Regular notification has exact time clarity lines (BN + EN)
    bn_notif = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7101)
    en_notif = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7102)
    assert "🕐 Binance data: 10:59 Dhaka · Update পেয়েছি 12:01-এ" in bn_notif
    assert "ℹ️ Binance leaderboard প্রায় ১ ঘণ্টা দেরিতে প্রকাশ করে" in bn_notif
    assert "🕐 Binance data: 10:59 Dhaka · Received 12:01" in en_notif
    assert "ℹ️ Binance publishes leaderboard data about 1 hour late" in en_notif

    # Re-polling SAME snapshot 20 minutes later does NOT overwrite persisted received_at!
    unchanged = await lb.process_snapshot(
        ev,
        top_10=[{"rank": 1, "user_masked": "wh***1", "volume": "500000", "reward": "4"}],
        total_participants=1474,
        after_1000_count=474,
        after_1000_total_volume=Decimal("254395"),
        binance_updated_at=data_stamp,
        received_at=now_ref + timedelta(minutes=20),
    )
    assert unchanged is False

    # Simulate worker restart: wipe all in-memory caches and render Spot card from DB
    clear_after_1000_cache()
    snap = await db.get_latest_leaderboard(ev["id"])
    det_bn = await db.get_event_detail(ev["id"], "bn")
    det_en = await db.get_event_detail(ev["id"], "en")
    assert snap is not None and snap["fetched_at"] == now_ref
    assert det_en["extra_json"]["leaderboard_after_1000"]["received_at"] == now_ref.isoformat()

    spot_bn = render_event_detail(ev, det_bn, "bn", snapshot=snap, now_utc=now_ref + timedelta(minutes=20))
    spot_en = render_event_detail(ev, det_en, "en", snapshot=snap, now_utc=now_ref + timedelta(minutes=20))
    assert "🕐 Binance data: 10:59 Dhaka · Update পেয়েছি 12:01-এ" in spot_bn
    assert "ℹ️ Binance leaderboard প্রায় ১ ঘণ্টা দেরিতে প্রকাশ করে" in spot_bn
    assert "🕐 Binance data: 10:59 Dhaka · Received 12:01" in spot_en
    assert "ℹ️ Binance publishes leaderboard data about 1 hour late" in spot_en

    # Final leaderboard notification also renders time clarity (BN + EN)
    final_bn = render_leaderboard_notification_short(
        ev, det_bn, "bn", snapshot=snap, is_final=True, now_utc=now_ref
    )
    final_en = render_leaderboard_notification_short(
        ev, det_en, "en", snapshot=snap, is_final=True, now_utc=now_ref
    )
    assert "Final Leaderboard Update" in final_bn and "🕐 Binance data: 10:59 Dhaka · Update পেয়েছি 12:01-এ" in final_bn
    assert "ℹ️ Binance leaderboard প্রায় ১ ঘণ্টা দেরিতে প্রকাশ করে" in final_bn
    assert "Final Leaderboard Update" in final_en and "🕐 Binance data: 10:59 Dhaka · Received 12:01" in final_en
    assert "ℹ️ Binance publishes leaderboard data about 1 hour late" in final_en


# ---------------------------------------------------------------------------
# 2. Event Countdown Formats, Boundaries, Upcoming / Running / Ended
# ---------------------------------------------------------------------------


def test_countdown_formats_boundaries_bn_en_and_status_states() -> None:
    """Verify >=1d, <1d, <1h, exact boundaries, BN/EN numerals, Bengali months, upcoming/running/ended."""
    # Exact spec example: 2d 5h 12m
    d_spec = timedelta(days=2, hours=5, minutes=12)
    assert format_countdown_duration(d_spec, "bn") == "২ দিন ৫ ঘণ্টা ১২ মিনিট"
    assert format_countdown_duration(d_spec, "en") == "2d 5h 12m"

    # Boundary: exact 1 day (24h 0m)
    assert format_countdown_duration(timedelta(hours=24), "bn") == "১ দিন ০ ঘণ্টা ০ মিনিট"
    assert format_countdown_duration(timedelta(hours=24), "en") == "1d 0h 0m"

    # Boundary: < 1 day (23h 59m)
    assert format_countdown_duration(timedelta(hours=23, minutes=59), "bn") == "২৩ ঘণ্টা ৫৯ মিনিট"
    assert format_countdown_duration(timedelta(hours=23, minutes=59), "en") == "23h 59m"

    # Boundary: exact 1 hour (60m)
    assert format_countdown_duration(timedelta(minutes=60), "bn") == "১ ঘণ্টা ০ মিনিট"
    assert format_countdown_duration(timedelta(minutes=60), "en") == "1h 0m"

    # Boundary: < 1 hour (59m)
    assert format_countdown_duration(timedelta(minutes=59), "bn") == "৫৯ মিনিট"
    assert format_countdown_duration(timedelta(minutes=59), "en") == "59m"

    # Boundary: < 1 minute (45s left while running -> clamps to 1m, never 0m)
    assert format_countdown_duration(timedelta(seconds=45), "bn") == "১ মিনিট"
    assert format_countdown_duration(timedelta(seconds=45), "en") == "1m"

    # Boundary: 0s
    assert format_countdown_duration(timedelta(seconds=0), "bn") == "০ মিনিট"
    assert format_countdown_duration(timedelta(seconds=0), "en") == "0m"

    # Exact Dhaka Bengali month & clock format from owner spec
    end_dt = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    assert format_dhaka_event_datetime(end_dt, "bn") == "১৭ ডিসেম্বর বিকাল ৪:০০ Dhaka"
    assert format_dhaka_event_datetime(end_dt, "en") == "17 Dec 16:00 Dhaka"

    # Running (exact spec lines!)
    now_run = end_dt - timedelta(days=2, hours=5, minutes=12)
    run_bn = build_event_countdown_lines("running", now_run - timedelta(days=1), end_dt, "bn", now_utc=now_run)
    run_en = build_event_countdown_lines("running", now_run - timedelta(days=1), end_dt, "en", now_utc=now_run)
    assert run_bn == [
        "🟢 চলছে · শেষ হতে বাকি ২ দিন ৫ ঘণ্টা ১২ মিনিট",
        "শেষ: ১৭ ডিসেম্বর বিকাল ৪:০০ Dhaka",
    ]
    assert run_en == [
        "🟢 Running · Ends in 2d 5h 12m",
        "Ends: 17 Dec 16:00 Dhaka",
    ]

    # Upcoming
    start_dt = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
    now_up = start_dt - timedelta(hours=3, minutes=25)
    up_bn = build_event_countdown_lines("upcoming", start_dt, end_dt, "bn", now_utc=now_up)
    up_en = build_event_countdown_lines("upcoming", start_dt, end_dt, "en", now_utc=now_up)
    assert up_bn == [
        "🟡 আসন্ন · শুরু হতে বাকি ৩ ঘণ্টা ২৫ মিনিট",
        "শুরু: ১৫ ডিসেম্বর বিকাল ৪:০০ Dhaka",
    ]
    assert up_en == [
        "🟡 Upcoming · Starts in 3h 25m",
        "Starts: 15 Dec 16:00 Dhaka",
    ]

    # Ended
    ended_bn = build_event_countdown_lines("ended", start_dt, end_dt, "bn", now_utc=end_dt + timedelta(hours=1))
    ended_en = build_event_countdown_lines("ended", start_dt, end_dt, "en", now_utc=end_dt + timedelta(hours=1))
    assert ended_bn == ["⚪ শেষ হয়ে গেছে", "শেষ: ১৭ ডিসেম্বর বিকাল ৪:০০ Dhaka"]
    assert ended_en == ["⚪ Ended", "Ends: 17 Dec 16:00 Dhaka"]


# ---------------------------------------------------------------------------
# 3. Fresh-at-Render Cache Invariant (NEVER frozen by BotCache!)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_countdown_computed_fresh_at_render_never_frozen_by_cache() -> None:
    """Two taps 5 minutes apart on a warm BotCache hit 0 DB queries on tap 2 AND update the countdown."""
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.upsert_user(7201, "fresh_bn")
    await db.set_user_language(7201, "bn")

    ev_raw, det_en, det_bn = _spot_fixture()
    svc = EventService(db=db, cache=cache)
    cand = EventCandidate(
        source=ev_raw["source"],
        source_event_id=ev_raw["source_event_id"],
        event_type="spot_tournament",
        start_at=ev_raw["start_at"],
        end_at=ev_raw["end_at"],
        prize_pool_text=ev_raw["prize_pool_text"],
        prize_pool_amount=ev_raw["prize_pool_amount"],
        prize_token=ev_raw["prize_token"],
        official_url=ev_raw["official_url"],
        detail_en=det_en,
        detail_bn=det_bn,
    )
    t0 = datetime(2026, 12, 15, 4, 48, tzinfo=timezone.utc)  # 2d 5h 12m before 17 Dec 10:00 UTC
    ev, _ = await svc.ingest_candidate(cand, now_utc=t0, notify=False)
    assert ev is not None

    # Count DB reads on get_event_with_detail
    orig_get = db.get_event_with_detail
    db_reads = {"count": 0}

    async def _counted_get(event_id: str, lang: str) -> Any:
        db_reads["count"] += 1
        return await orig_get(event_id, lang)

    db.get_event_with_detail = _counted_get  # type: ignore[method-assign]
    ctx = FakeContext(bot, {"db": db, "cache": cache})

    # Tap 1 at t0 -> populates cache (1 DB read)
    u1 = FakeUpdate(7201, text="open")
    await browse_handlers.show_event_detail(u1, ctx, ev["id"], now_utc=t0)
    assert db_reads["count"] == 1
    assert "🟢 চলছে · শেষ হতে বাকি ২ দিন ৫ ঘণ্টা ১২ মিনিট" in u1.effective_message.replies[-1]["text"]

    # Tap 2 at t0 + 5 minutes while cache is STILL warm -> 0 extra DB reads AND fresh countdown!
    t1 = t0 + timedelta(minutes=5)
    u2 = FakeUpdate(7201, text="open")
    await browse_handlers.show_event_detail(u2, ctx, ev["id"], now_utc=t1)
    assert db_reads["count"] == 1  # Warm cache hit!
    assert "🟢 চলছে · শেষ হতে বাকি ২ দিন ৫ ঘণ্টা ৭ মিনিট" in u2.effective_message.replies[-1]["text"]
    assert "১২ মিনিট" not in u2.effective_message.replies[-1]["text"]


# ---------------------------------------------------------------------------
# 4. All Categories (Internal, Alpha Trading, Alpha Points, Web3 DeFi & Booster) + Notifications
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_countdown_across_all_categories_and_notifications_and_unknown_omission() -> None:
    """Every category card + new-event/ending notifications show live countdown; DeFi/Booster omit when unknown."""
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.upsert_user(7301, "all_bn")
    await db.set_user_language(7301, "bn")
    await db.upsert_user(7302, "all_en")
    await db.set_user_language(7302, "en")
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)

    now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)  # 16:00 Dhaka

    # 1. Alpha Trading (rounds: Round 1 ends in 1d 3h 0m; Round 2 line preserved)
    alpha_ev = {
        "id": "alpha-tc-1",
        "event_type": "alpha_trading",
        "status": "running",
        "start_at": datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc),
        "end_at": datetime(2026, 12, 22, 13, 0, tzinfo=timezone.utc),
        "prize_pool_text": "25,000,000 BILL",
        "prize_token": "BILL",
        "official_url": OFFICIAL_ALPHA_URL,
    }
    alpha_det = {
        "title": "Alpha Trading — BILL",
        "extra_json": {
            "token": "BILL",
            "rounds_schedule": [
                {"round_number": 1, "start_at": "2026-12-08T13:00:00Z", "end_at": "2026-12-15T13:00:00Z"},
                {"round_number": 2, "start_at": "2026-12-15T13:00:00Z", "end_at": "2026-12-22T13:00:00Z"},
            ],
        },
    }
    a_bn = render_event_detail(alpha_ev, alpha_det, "bn", now_utc=now)
    a_en = render_event_detail(alpha_ev, alpha_det, "en", now_utc=now)
    assert "🟢 Round 1 চলছে · শেষ হতে বাকি ১ দিন ৩ ঘণ্টা ০ মিনিট" in a_bn
    assert "🔄 Round 2: 15–22 Dec" in a_bn
    assert "🟢 Round 1 running · Ends in 1d 3h 0m" in a_en
    assert "🔄 Round 2: 15–22 Dec" in a_en

    # 2. Alpha Points (Phase 1 ends in 4h 30m)
    ap_ev = {
        "id": "ap-tc-1",
        "event_type": "alpha_points",
        "status": "running",
        "start_at": now - timedelta(hours=1),
        "end_at": now + timedelta(hours=23),
        "prize_token": "XYZ",
        "official_url": OFFICIAL_POINTS_URL,
    }
    ap_det = {
        "title": "Alpha Points Airdrop — XYZ",
        "extra_json": {
            "token": "XYZ",
            "event_kind": "Airdrop",
            "phase1_threshold": 250,
            "phase1_end_at": (now + timedelta(hours=4, minutes=30)).isoformat(),
            "phase2_start_at": (now + timedelta(hours=4, minutes=30)).isoformat(),
            "phase2_threshold": 220,
            "cost_points": 15,
        },
    }
    ap_bn = render_event_detail(ap_ev, ap_det, "bn", now_utc=now)
    ap_en = render_event_detail(ap_ev, ap_det, "en", now_utc=now)
    assert "🟢 Phase 1 চলছে · শেষ হতে বাকি ৪ ঘণ্টা ৩০ মিনিট" in ap_bn
    assert "🟢 Phase 1 live · Ends in 4h 30m" in ap_en

    # 3. Web3 DeFi (known end -> countdown shown; dates_missing -> omitted honestly!)
    defi_ev = {
        "id": "defi-tc-1",
        "event_type": "defi",
        "status": "running",
        "start_at": now - timedelta(days=1),
        "end_at": now + timedelta(days=3, hours=2, minutes=15),
        "prize_pool_text": "$50,000 USDC",
        "official_url": OFFICIAL_DEFI_URL,
    }
    defi_det = {
        "title": "Venus USDC Vault",
        "short_title": "Venus USDC Vault",
        "how_to_join": "Deposit USDC via Binance Wallet",
        "reward_text": "$50,000 USDC",
        "rank_table_json": [],
        "extra_json": {
            "vault_name": "Venus",
            "protocol": "Venus",
            "deposit_token": "USDC",
            "min_deposit": "100 USDC",
            "lock_period": "7 days",
            "redemption_rules": "7-day wait",
        },
    }
    d_bn = render_event_detail(defi_ev, defi_det, "bn", now_utc=now)
    d_en = render_event_detail(defi_ev, defi_det, "en", now_utc=now)
    assert "🟢 চলছে · শেষ হতে বাকি ৩ দিন ২ ঘণ্টা ১৫ মিনিট" in d_bn
    assert "🟢 Running · Ends in 3d 2h 15m" in d_en

    defi_unknown_det = {
        "title": "Unknown Date Vault",
        "extra_json": {"vault_name": "X", "protocol": "X", "dates_missing": True},
    }
    d_unk_bn = render_event_detail({**defi_ev, "end_at": None}, defi_unknown_det, "bn", now_utc=now)
    d_unk_en = render_event_detail({**defi_ev, "end_at": None}, defi_unknown_det, "en", now_utc=now)
    assert "শেষ হতে বাকি" not in d_unk_bn
    assert "Ends in" not in d_unk_en

    # 4. Web3 Booster (known end -> countdown shown; unknown -> omitted honestly!)
    booster_ev = {
        "id": "booster-tc-1",
        "event_type": "booster",
        "status": "running",
        "start_at": now - timedelta(hours=5),
        "end_at": now + timedelta(minutes=42),
        "prize_pool_text": "1,000,000 BOOST",
        "prize_token": "BOOST",
        "official_url": OFFICIAL_BOOSTER_URL,
    }
    booster_det = {"title": "Booster Phase 1", "extra_json": {"project": "BoostProj"}}
    b_bn = render_event_detail(booster_ev, booster_det, "bn", now_utc=now)
    b_en = render_event_detail(booster_ev, booster_det, "en", now_utc=now)
    assert "🟢 চলছে · শেষ হতে বাকি ৪২ মিনিট" in b_bn
    assert "🟢 Running · Ends in 42m" in b_en

    b_unk_en = render_event_detail(
        {**booster_ev, "end_at": None},
        {"title": "Booster Unknown", "extra_json": {"project": "BoostProj", "dates_missing": True}},
        "en",
        now_utc=now,
    )
    assert "Ends in" not in b_unk_en

    # 5. New-event and ending-soon notifications (DeFi / Spot) include live countdown (BN + EN)
    defi_cand = EventCandidate(
        source="binance_web3",
        source_event_id="defi-notif-tc",
        event_type="defi",
        start_at=now - timedelta(hours=2),
        end_at=now + timedelta(hours=18, minutes=30),
        prize_pool_text="$50,000 USDC",
        prize_pool_amount=Decimal("50000"),
        prize_token="USDC",
        official_url=OFFICIAL_DEFI_URL,
        detail_en=defi_det,
        detail_bn=defi_det,
    )
    created_defi, _ = await svc.ingest_candidate(defi_cand, now_utc=now, notify=True)
    assert created_defi is not None
    bn_new = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7301)
    en_new = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7302)
    assert "🟢 চলছে · শেষ হতে বাকি ১৮ ঘণ্টা ৩০ মিনিট" in bn_new
    assert "🟢 Running · Ends in 18h 30m" in en_new
    assert "https://" not in strip_html_to_plain_text(bn_new)

    bot.sent_messages.clear()
    await notifier.notify_ending_soon(created_defi, now_utc=now + timedelta(minutes=10))
    bn_end_soon = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7301)
    en_end_soon = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7302)
    assert "🟢 চলছে · শেষ হতে বাকি ১৮ ঘণ্টা ২০ মিনিট" in bn_end_soon
    assert "🟢 Running · Ends in 18h 20m" in en_end_soon


# ---------------------------------------------------------------------------
# 5. Version Bump Verification (v1.18.0)
# ---------------------------------------------------------------------------


def test_version_bump_v1130_and_single_schema_sql() -> None:
    """Confirm BOT_VERSION, HealthState payload, and db/schema.sql are all bumped to 1.18.0."""
    assert BOT_VERSION == "1.18.0"
    assert HealthState().build_payload()["version"] == "1.18.0"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 1.18.0" in raw_sql[:400]
