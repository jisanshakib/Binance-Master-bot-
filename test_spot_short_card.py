"""Tests for the short Spot Trading Tournament card (BN + EN) and After-Top-1,000 Decimal engine."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bot.checkers.announcements import parse_announcement_to_candidate
from bot.checkers.http_client import OfficialBinanceClient
from bot.checkers.leaderboard import (
    LeaderboardChecker,
    _AFTER_1000_COMPUTE_CACHE,
    calculate_after_1000_stats,
    get_cached_after_1000_stats,
)
from bot.formatting import (
    format_reward_estimate,
    format_usd_amount,
    render_event_detail,
)
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from tests.conftest import InMemoryDatabase
from tests.test_acceptance import NOW_REF, SEASON_16_ANNOUNCEMENT, STRN_ANNOUNCEMENT

SEASON_15_SENT_ANNOUNCEMENT = """
Spot Trading Tournament Season 15: Trade to Share Up to 8,000,000 SENT Token Vouchers
Promotion Period: 2026-12-09 10:00 (UTC) to 2026-12-16 10:00 (UTC)
Eligibility:
All verified new, regular users and Binance VIP 1-3 users can participate.
Trading pair(s): ALGO/USDC, STRK/USDC, SENT/USDT
Total Trading Volume reaches at least 500 USD equivalent in any of the eligible pair(s).
Main Reward Structure:
1st Place | 80,000 SENT |
2nd Place | 64,000 SENT |
3rd Place | 40,000 SENT |
4th Place | 32,000 SENT |
5th Place | 24,000 SENT |
6th - 20th Places | An equal split of 320,000 SENT |
21st - 50th Places | An equal split of 480,000 SENT |
51st - 200th Places | An equal split of 1,920,000 SENT |
201st - 1,000th Places | An equal split of 3,200,000 SENT |
All Remaining Eligible Participants | A proportional share* of 1,600,000 SENT, capped at 2,000 SENT per user |
Sprint Reward Structure:
Rankings | Round 1 Statistical Period: 2026-12-09 10:00 (UTC) to 2026-12-11 10:00 (UTC) | Round 2 Statistical Period: 2026-12-11 10:01 (UTC) to 2026-12-13 10:00 (UTC) |
1st Place | 40,000 SENT | 40,000 SENT |
2nd Place | 32,000 SENT | 32,000 SENT |
3rd Place | 24,000 SENT | 24,000 SENT |
4th Place | 16,000 SENT | 16,000 SENT |
5th Place | 8,000 SENT | 8,000 SENT |
Promotion Rules:
Token vouchers will be distributed by 2026-12-30 and expire within 21 days.
"""

SCI_NOTATION_RE = re.compile(r"\b\d+(?:\.\d+)?[eE][+-]\d+\b")

REMOVED_PHRASES_EN = [
    "Who Can Join",
    "How to Join",
    "Main Rank Table",
    "Sprint Rounds",
    "Live Leaderboard (Top 10)",
    "Proportional Pool Formula",
    "Reward Distribution & Expiry",
    "(equal split of)",
    "equal split of",
]

REMOVED_PHRASES_BN = [
    "কারা অংশ নিতে পারবে",
    "কীভাবে অংশ নেবেন",
    "মূল র‍্যাংক টেবিল",
    "স্প্রিন্ট রাউন্ড",
    "লাইভ লিডারবোর্ড (শীর্ষ ১০)",
    "প্রপোরশনাল পুল হিসাব",
    "রিওয়ার্ড বিতরণ ও মেয়াদ",
    "(equal split of)",
    "equal split of",
]


@pytest.mark.asyncio
async def test_short_spot_card_bn_and_en_no_leaderboard_shows_only_7_fields_and_no_removed_sections() -> None:
    """Spot card with no leaderboard data shows exact not-published line, zero removed sections, zero E+ notation."""
    db = InMemoryDatabase()
    svc = EventService(db=db)
    cand = parse_announcement_to_candidate(
        "spot-s15-short",
        "Spot Trading Tournament Season 15: Trade to Share Up to 8,000,000 SENT Token Vouchers",
        SEASON_15_SENT_ANNOUNCEMENT,
    )
    assert cand is not None
    # Verify no scientific notation like 4E+4 was stored in sprint rounds either!
    for sr in cand.detail_en["extra_json"]["sprint_rounds"]:
        assert not SCI_NOTATION_RE.search(str(sr.get("reward", ""))), sr
        assert not SCI_NOTATION_RE.search(str(sr.get("amount", ""))), sr

    ev, action = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert action == "created"
    assert ev is not None

    # Full data stays in DB for admin/calculations
    det_en = await db.get_event_detail(ev["id"], "en")
    det_bn = await db.get_event_detail(ev["id"], "bn")
    assert len(det_en["rank_table_json"]) == 10
    assert len(det_en["extra_json"]["sprint_rounds"]) == 2

    # EN locked Style 1 card
    en_card = render_event_detail(ev, det_en, "en", snapshot=None)
    assert "🏆 <b>Spot Season 15</b>" in en_card
    assert "💰 Prize: 8,000,000 SENT" in en_card
    assert "🟢 Running · Ends in " in en_card
    assert "Ends: 16 Dec 16:00 Dhaka" in en_card
    assert "📊 Pairs: ALGO/USDC · SENT/USDT · STRK/USDC" in en_card
    assert "🎯 Minimum volume: 500 USD" in en_card
    assert "👥 After Top 1,000: not published yet" in en_card
    assert 'href="https://www.binance.com/en/support/announcement/detail/spot-s15-short"' in en_card
    assert ">Official Binance Link</a>" in en_card
    assert "Last Updated" not in en_card
    assert "Starts:" not in en_card
    assert "Period:" not in en_card
    assert "Prize Pool:" not in en_card
    assert "UTC" not in en_card
    # No zeros / invented numbers
    assert "0 users" not in en_card
    assert "$0" not in en_card
    assert not SCI_NOTATION_RE.search(en_card)
    for forbidden in REMOVED_PHRASES_EN:
        assert forbidden not in en_card

    # BN locked Style 1 card
    bn_card = render_event_detail(ev, det_bn, "bn", snapshot=None)
    assert "🏆 <b>Spot Season 15</b>" in bn_card
    assert "💰 Prize: 8,000,000 SENT" in bn_card
    assert "🟢 চলছে · শেষ হতে বাকি " in bn_card
    assert "শেষ: ১৬ ডিসেম্বর বিকাল ৪:০০ Dhaka" in bn_card
    assert "📊 Pair: ALGO/USDC · SENT/USDT · STRK/USDC" in bn_card
    assert "🎯 সর্বনিম্ন volume: 500 USD" in bn_card
    assert "👥 Top 1,000-এর পরে: এখনো প্রকাশিত হয়নি" in bn_card
    assert ">অফিসিয়াল Binance লিংক</a>" in bn_card
    assert "সর্বশেষ আপডেট" not in bn_card
    assert "0 জন" not in bn_card
    assert "$0" not in bn_card
    assert not SCI_NOTATION_RE.search(bn_card)
    for forbidden in REMOVED_PHRASES_BN:
        assert forbidden not in bn_card


@pytest.mark.asyncio
async def test_short_spot_card_with_mock_after_1000_data_exact_decimal_math_and_cache() -> None:
    """With mock ranked entries >1,000: exact Decimal count, volume sum, per-1,000 reward, cap, timestamp, hash cache."""
    db = InMemoryDatabase()
    svc = EventService(db=db)
    cand = parse_announcement_to_candidate(
        "spot-s15-calc",
        "Spot Trading Tournament Season 15: Trade to Share Up to 8,000,000 SENT Token Vouchers",
        SEASON_15_SENT_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert ev is not None
    det_en = await db.get_event_detail(ev["id"], "en")
    det_bn = await db.get_event_detail(ev["id"], "bn")

    # Build 508 ranked entries after 1,000th whose exact combined volume is $267,000
    # Plus Top-10 entries that must be excluded from After Top 1,000 calculation AND hidden from card
    ranked_entries: list[dict[str, Any]] = [
        {"rank": 1, "user_masked": "wh***1", "volume": "$5,000,000"},
        {"rank": 1000, "user_masked": "ed***0", "volume": "$10,000"},
    ]
    # 500 users * $500 + 8 users * $2,125 = $250,000 + $17,000 = $267,000 exact!
    for i in range(500):
        ranked_entries.append({"rank": 1001 + i, "user_masked": f"u***{i}", "volume": "500"})
    for j in range(8):
        ranked_entries.append({"rank": 1501 + j, "user_masked": f"v***{j}", "volume": "$2,125"})

    direct_stats = calculate_after_1000_stats(
        ranked_entries,
        proportional_pool=Decimal("1600000"),
        token="SENT",
        cap_per_user=Decimal("2000"),
    )
    assert direct_stats is not None
    assert direct_stats["after_1000_count"] == 508
    assert direct_stats["after_1000_total_volume"] == Decimal("267000")
    # 1,600,000 / 267,000 * 1,000 = 5992.509363... -> ~5,993 SENT
    assert direct_stats["reward_per_1000"] == (Decimal("1600000") / Decimal("267000")) * Decimal("1000")
    assert format_reward_estimate(direct_stats["reward_per_1000"]) == "5,993"
    assert format_usd_amount(direct_stats["after_1000_total_volume"]) == "$267,000"

    lb_ts = datetime(2026, 12, 12, 14, 0, tzinfo=timezone.utc)
    lb = LeaderboardChecker(http_client=None, db=db, notifier=None)
    changed = await lb.process_snapshot(
        ev,
        top_10=[{"rank": 1, "user_masked": "wh***1", "volume": "$5,000,000", "reward": "80,000 SENT"}],
        total_participants=1508,
        ranked_entries=ranked_entries,
        binance_updated_at=lb_ts,
    )
    assert changed is True
    snap = await db.get_latest_leaderboard(ev["id"])
    assert snap is not None

    # Render EN locked Style 1 card
    en_card = render_event_detail(ev, det_en, "en", snapshot=snap)
    assert "👥 After Top 1,000: <b>508 users</b>" in en_card
    assert "📈 Total volume: <b>$267,000</b>" in en_card
    assert "🎁 Per 1,000 volume: <b>~5,993 SENT</b>" in en_card
    assert "🔒 Cap: 2,000 SENT" in en_card
    assert "🕐 Binance data:" in en_card and "20:00 Dhaka" in en_card and "Received" in en_card
    # Top 10 username MUST NOT appear in compact Spot card
    assert "wh***1" not in en_card
    assert not SCI_NOTATION_RE.search(en_card)

    # Render BN locked Style 1 card
    bn_card = render_event_detail(ev, det_bn, "bn", snapshot=snap)
    assert "👥 Top 1,000-এর পরে: <b>৫০৮ জন</b>" in bn_card
    assert "📈 মোট volume: <b>$267,000</b>" in bn_card
    assert "🎁 প্রতি 1,000 volume-এ: <b>~5,993 SENT</b>" in bn_card
    assert "🔒 Cap: 2,000 SENT" in bn_card
    assert "🕐 Binance data:" in bn_card and "20:00 Dhaka" in bn_card and "Update পেয়েছি" in bn_card
    assert "wh***1" not in bn_card

    # Verify per-snapshot-hash caching (cache key exists and hits without recomputing)
    cache_key = (snap["snapshot_hash"], "1600000", "SENT", "2000")
    assert cache_key in _AFTER_1000_COMPUTE_CACHE
    # Mutating snapshot without changing hash still returns cached result
    snap_same_hash = {**snap, "after_1000_count": 999999}
    cached_again = get_cached_after_1000_stats(snap_same_hash, det_en, ev)
    assert cached_again["after_1000_count"] == 508

    # Changing snapshot hash recomputes cleanly
    snap_new_hash = {
        **snap,
        "snapshot_hash": "newhash123",
        "after_1000_count": 600,
        "after_1000_total_volume": Decimal("400000"),
    }
    recomputed = get_cached_after_1000_stats(snap_new_hash, det_en, ev)
    assert recomputed["after_1000_count"] == 600
    assert format_reward_estimate(recomputed["reward_per_1000"]) == "4,000"


@pytest.mark.asyncio
async def test_failed_leaderboard_fetch_logs_error_and_card_shows_not_published() -> None:
    """When Binance leaderboard returns HTTP 202/404, error is logged and Spot card says not published."""
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    svc = EventService(db=db, error_log=err_log)

    cand = parse_announcement_to_candidate(
        "spot-s16-nolb",
        "Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    cand.leaderboard_url = "https://www.binance.com/bapi/growth/v1/public/activity/spot-tournament/leaderboard"
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert ev is not None
    await db.update_event_fields(ev["id"], {"status": "running"})

    def _mock_404(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    http_404 = OfficialBinanceClient()
    http_404._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_mock_404), follow_redirects=False
    )
    try:
        lb = LeaderboardChecker(http_404, db, notifier=None, error_log=err_log)
        await lb.run_once()
    finally:
        await http_404.close()

    # Error logged under component="leaderboard"
    assert any(e["component"] == "leaderboard" for e in db.store.error_logs)
    assert db.store.checker_state["leaderboard"]["consecutive_failures"] >= 1

    # Card displays honest not-published text, no zeros
    det_en = await db.get_event_detail(ev["id"], "en")
    snap = await db.get_latest_leaderboard(ev["id"])
    assert snap is None
    card = render_event_detail(ev, det_en, "en", snapshot=snap)
    assert "After Top 1,000: not published yet" in card
    assert "0 users" not in card
    assert "$0" not in card


@pytest.mark.asyncio
async def test_other_templates_alpha_defi_booster_unchanged() -> None:
    """Alpha Trading, Alpha Points, DeFi, and Booster templates keep their full original layout."""
    db = InMemoryDatabase()
    svc = EventService(db=db)

    # 1. Alpha Trading (STRN) — now uses its own locked compact Alpha Trading card
    strn_cand = parse_announcement_to_candidate(
        "alpha-strn-unchanged",
        "Binance Alpha STRN Trading Competition",
        STRN_ANNOUNCEMENT,
    )
    assert strn_cand is not None
    strn_ev, _ = await svc.ingest_candidate(strn_cand, now_utc=NOW_REF, notify=False)
    strn_card = render_event_detail(
        strn_ev, await db.get_event_detail(strn_ev["id"], "en"), "en", now_utc=NOW_REF
    )
    assert "🔺 <b>Alpha Trading — STRN</b>" in strn_card
    assert "⚖️ Volume count multiplier:" in strn_card
    assert "2.0x" in strn_card and "1.0x" in strn_card
    assert "Finish in Top 2,000 to win" in strn_card

    # 2. Alpha Points
    ap_ev, _ = await svc.ingest_candidate(
        EventCandidate(
            source="binance_alpha",
            source_event_id="ap-unchanged",
            event_type="alpha_points",
            start_at=NOW_REF - timedelta(hours=1),
            end_at=NOW_REF + timedelta(hours=12),
            prize_pool_text="60 CYS",
            official_url="https://www.binance.com/en/support/announcement/detail/ap-unchanged",
            detail_en={
                "title": "CYS Airdrop",
                "short_title": "CYS Airdrop",
                "how_to_join": "Claim in Alpha Events",
                "extra_json": {"threshold": 245, "cost_points": 15},
            },
        ),
        now_utc=NOW_REF,
        notify=False,
    )
    ap_card = render_event_detail(ap_ev, await db.get_event_detail(ap_ev["id"], "en"), "en")
    assert "Alpha Points Airdrop — CYS" in ap_card
    assert "245+ points" in ap_card

    # 3. DeFi Event
    defi_ev, _ = await svc.ingest_candidate(
        EventCandidate(
            source="binance_web3_defi",
            source_event_id="defi-unchanged",
            event_type="defi",
            start_at=NOW_REF - timedelta(days=1),
            end_at=NOW_REF + timedelta(days=20),
            prize_pool_text="50,000 BNB",
            official_url="https://web3.binance.com/en/earn/defi-unchanged",
            detail_en={
                "title": "Concrete USDT Vault",
                "short_title": "Concrete USDT",
                "how_to_join": "Subscribe in Discover > DeFi",
                "extra_json": {
                    "deposit_token": "USDT",
                    "min_deposit": "100 USDT",
                    "lock_period": "7-day redemption",
                },
            },
        ),
        now_utc=NOW_REF,
        notify=False,
    )
    defi_card = render_event_detail(defi_ev, await db.get_event_detail(defi_ev["id"], "en"), "en")
    assert "Principal is NOT protected" in defi_card
    assert "How to Subscribe" in defi_card

    # 4. Booster Campaign
    booster_ev, _ = await svc.ingest_candidate(
        EventCandidate(
            source="binance_web3_booster",
            source_event_id="booster-unchanged",
            event_type="booster",
            start_at=NOW_REF - timedelta(days=1),
            end_at=NOW_REF + timedelta(days=10),
            prize_pool_text="500,000 TKN",
            official_url="https://web3.binance.com/en/booster/booster-unchanged",
            detail_en={
                "title": "Project X Booster",
                "short_title": "Project X",
                "how_to_join": "Complete quests",
                "extra_json": {"quests": [{"action": "Swap $20", "verification": "On-chain"}]},
            },
        ),
        now_utc=NOW_REF,
        notify=False,
    )
    booster_card = render_event_detail(
        booster_ev, await db.get_event_detail(booster_ev["id"], "en"), "en"
    )
    assert "Task List" in booster_card
    assert "Swap $20" in booster_card
    assert "Personal progress in Binance Wallet only" in booster_card
