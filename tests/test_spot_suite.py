"""Consolidated Spot Tournament Card, Compact Hyperlink, Calculator, Notification Style, and Time/Countdown tests."""

from __future__ import annotations


# ===========================================================================
# Section 1: test_spot_short_card.py
# ===========================================================================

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


# ===========================================================================
# Section 2: test_spot_card_compact_hyperlink.py
# ===========================================================================

import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import pytest
from telegram.constants import ParseMode
from telegram.error import BadRequest

from bot.checkers.announcements import parse_announcement_to_candidate
from bot.checkers.leaderboard import LeaderboardChecker
from bot.config import BOT_VERSION
from bot.formatting import (
    format_dhaka_datetime_compact,
    render_event_detail,
    strip_html_to_plain_text,
)
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.handlers import start as start_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService
from bot.services.events import EventService
from bot.services.notify import NotificationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeMessage,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)
from tests.test_acceptance import NOW_REF, OWNER_ID, SEASON_16_ANNOUNCEMENT

RAW_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def _assert_no_raw_url_in_visible_text(html_text: str) -> None:
    visible = strip_html_to_plain_text(html_text)
    assert not RAW_URL_RE.search(visible), f"Raw URL leaked into visible text:\n{visible}"


async def _seed_season_16_with_stats(
    db: InMemoryDatabase,
    *,
    with_stats: bool = True,
    with_join_guide: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    svc = EventService(db=db, notifier=None)
    cand = parse_announcement_to_candidate(
        "spot-s16-compact",
        "Binance Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert ev is not None

    if with_join_guide:
        for lang_code, txt in (
            ("en", "1. Click Join Now.\n2. Trade at least 500 USD on ETH/USDC or SIGN/USDT."),
            ("bn", "১. Join Now ক্লিক করুন।\n২. ETH/USDC বা SIGN/USDT-এ কমপক্ষে 500 USD ট্রেড করুন।"),
        ):
            det = await db.get_event_detail(ev["id"], lang_code)
            extra = dict(det.get("extra_json") or {})
            extra["join_guide_text"] = txt
            await db.upsert_event_detail(ev["id"], lang_code, {**det, "extra_json": extra})

    snap = None
    if with_stats:
        lb = LeaderboardChecker(http_client=None, db=db, notifier=None)
        # 2026-12-13 00:59 UTC == 2026-12-13 06:59 Asia/Dhaka
        lb_ts = datetime(2026, 12, 13, 0, 59, tzinfo=timezone.utc)
        await lb.process_snapshot(
            ev,
            top_10=[
                {"rank": 1, "user_masked": "wh***1", "volume": "$5,000,000", "reward": "4 BNB"}
            ],
            total_participants=1474,
            after_1000_count=474,
            after_1000_total_volume=Decimal("254394.72"),
            binance_updated_at=lb_ts,
            received_at=lb_ts,
        )
        snap = await db.get_latest_leaderboard(ev["id"])
    return ev, snap


@pytest.mark.asyncio
async def test_exact_compact_spot_card_en_and_bn_shape_and_removed_fields() -> None:
    """Exact 7-line BN/EN compact Spot card matches spec, with zero blank lines and zero removed fields."""
    db = InMemoryDatabase()
    ev, snap = await _seed_season_16_with_stats(db, with_stats=True, with_join_guide=True)
    det_en = await db.get_event_detail(ev["id"], "en")
    det_bn = await db.get_event_detail(ev["id"], "bn")

    now_ref = datetime(2026, 12, 13, 1, 0, tzinfo=timezone.utc)
    en_html = render_event_detail(ev, det_en, "en", snapshot=snap, now_utc=now_ref)
    bn_html = render_event_detail(ev, det_bn, "bn", snapshot=snap, now_utc=now_ref)

    en_raw_lines = en_html.split("\n")
    bn_raw_lines = bn_html.split("\n")
    en_visible_lines = [strip_html_to_plain_text(line) for line in en_raw_lines]
    bn_visible_lines = [strip_html_to_plain_text(line) for line in bn_raw_lines]

    assert en_visible_lines == [
        "🏆 Spot Season 16",
        "💰 Prize: 400 BNB",
        "🟢 Running · Ends in 4d 9h 0m",
        "Ends: 17 Dec 16:00 Dhaka",
        "",
        "📊 Pairs: ETH/USDC · SIGN/USDT",
        "🎯 Minimum volume: 500 USD",
        "",
        "👥 After Top 1,000: 474 users",
        "📈 Total volume: $254,395",
        "🎁 Per 1,000 volume: ~0.3145 BNB",
        "🔒 Cap: 0.1 BNB",
        "",
        "🕐 Binance data: 06:59 Dhaka · Received 06:59",
        "📢 Official Binance Link",
    ]
    assert bn_visible_lines == [
        "🏆 Spot Season 16",
        "💰 Prize: 400 BNB",
        "🟢 চলছে · শেষ হতে বাকি ৪ দিন ৯ ঘণ্টা ০ মিনিট",
        "শেষ: ১৭ ডিসেম্বর বিকাল ৪:০০ Dhaka",
        "",
        "📊 Pair: ETH/USDC · SIGN/USDT",
        "🎯 সর্বনিম্ন volume: 500 USD",
        "",
        "👥 Top 1,000-এর পরে: ৪৭৪ জন",
        "📈 মোট volume: $254,395",
        "🎁 প্রতি 1,000 volume-এ: ~0.3145 BNB",
        "🔒 Cap: 0.1 BNB",
        "",
        "🕐 Binance data: 06:59 Dhaka · Update পেয়েছি 06:59-এ",
        "📢 অফিসিয়াল Binance লিংক",
    ]

    # Exact HTML hyperlink anchor present; zero raw URL in visible text
    expected_href = 'href="https://www.binance.com/en/support/announcement/detail/spot-s16-compact"'
    assert f'📢 <a {expected_href}>Official Binance Link</a>' == en_raw_lines[-1]
    assert f'📢 <a {expected_href}>অফিসিয়াল Binance লিংক</a>' == bn_raw_lines[-1]
    _assert_no_raw_url_in_visible_text(en_html)
    _assert_no_raw_url_in_visible_text(bn_html)

    # Removed fields MUST NOT appear
    for forbidden in (
        "Trade to Share Up to 400 BNB Token Vouchers",
        "Starts:",
        "Period:",
        "Prize Pool:",
        "ranked participants",
        "Their total volume",
        "তাদের মোট ভলিউম",
        "UTC",
        "Last Updated",
        "সর্বশেষ আপডেট",
        "Click Join Now",
        "Join Now ক্লিক করুন",
        "wh***1",
    ):
        assert forbidden not in en_html, f"Forbidden text in EN card: {forbidden}"
        assert forbidden not in bn_html, f"Forbidden text in BN card: {forbidden}"


@pytest.mark.asyncio
async def test_unavailable_after_1000_shows_one_short_honest_line() -> None:
    """When After Top 1,000 data is unavailable, Spot card stays 5 compact lines with one honest line."""
    db = InMemoryDatabase()
    ev, _ = await _seed_season_16_with_stats(db, with_stats=False)
    det_en = await db.get_event_detail(ev["id"], "en")
    det_bn = await db.get_event_detail(ev["id"], "bn")

    now_ref = datetime(2026, 12, 13, 1, 0, tzinfo=timezone.utc)
    en_html = render_event_detail(ev, det_en, "en", snapshot=None, now_utc=now_ref)
    bn_html = render_event_detail(ev, det_bn, "bn", snapshot=None, now_utc=now_ref)

    en_lines = [strip_html_to_plain_text(x) for x in en_html.split("\n")]
    bn_lines = [strip_html_to_plain_text(x) for x in bn_html.split("\n")]

    assert en_lines == [
        "🏆 Spot Season 16",
        "💰 Prize: 400 BNB",
        "🟢 Running · Ends in 4d 9h 0m",
        "Ends: 17 Dec 16:00 Dhaka",
        "",
        "📊 Pairs: ETH/USDC · SIGN/USDT",
        "🎯 Minimum volume: 500 USD",
        "",
        "👥 After Top 1,000: not published yet",
        "",
        "📢 Official Binance Link",
    ]
    assert bn_lines == [
        "🏆 Spot Season 16",
        "💰 Prize: 400 BNB",
        "🟢 চলছে · শেষ হতে বাকি ৪ দিন ৯ ঘণ্টা ০ মিনিট",
        "শেষ: ১৭ ডিসেম্বর বিকাল ৪:০০ Dhaka",
        "",
        "📊 Pair: ETH/USDC · SIGN/USDT",
        "🎯 সর্বনিম্ন volume: 500 USD",
        "",
        "👥 Top 1,000-এর পরে: এখনো প্রকাশিত হয়নি",
        "",
        "📢 অফিসিয়াল Binance লিংক",
    ]
    assert "0 users" not in en_html
    assert "$0" not in en_html
    _assert_no_raw_url_in_visible_text(en_html)
    _assert_no_raw_url_in_visible_text(bn_html)


@pytest.mark.asyncio
async def test_all_user_paths_and_admin_preview_never_show_raw_url_and_match_user_card() -> None:
    """Audit EVERY user path (browse, official button, join guide, search-free nav, notifications,
    admin manual-add preview, admin live card preview) — zero raw URLs, previews match user view.
    """
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(9101, "user_en")
    await db.set_user_language(9101, "en")
    await db.upsert_user(9102, "user_bn")
    await db.set_user_language(9102, "bn")

    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)
    ctx = FakeContext(bot, {"db": db, "event_service": svc, "notifier": notifier})

    ev, snap = await _seed_season_16_with_stats(db, with_stats=True, with_join_guide=True)
    ev_id = str(ev["id"])

    # 1. Search-free navigation -> Main Menu -> Binance Internal -> Spot Trading Tournament -> Event Detail
    await start_handlers.dispatch_text_message(FakeUpdate(9101, text="random search text"), ctx)
    r_cat = await tap_button(9101, "🏦 Binance Internal", ctx)
    assert r_cat["disable_web_page_preview"] is True
    r_sub = await tap_button(9101, "📌 Spot Trading Tournament", ctx)
    ev_btn = extract_button_texts(r_sub["reply_markup"])[0]
    r_det_en = await tap_button(9101, ev_btn, ctx)
    assert r_det_en["parse_mode"] == ParseMode.HTML
    assert r_det_en["disable_web_page_preview"] is True
    _assert_no_raw_url_in_visible_text(r_det_en["text"])
    assert ">Official Binance Link</a>" in r_det_en["text"]

    # 2. Browse Official Page button + Join Guide button (EN)
    r_off_en = await tap_button(9101, "📢 Official Page", ctx)
    assert r_off_en["disable_web_page_preview"] is True
    _assert_no_raw_url_in_visible_text(r_off_en["text"])
    assert ">Official Binance Link</a>" in r_off_en["text"]

    r_guide_en = await tap_button(9101, "📘 How to Join & Earn", ctx)
    assert r_guide_en["disable_web_page_preview"] is True
    _assert_no_raw_url_in_visible_text(r_guide_en["text"])
    assert "Click Join Now." in r_guide_en["text"]

    # 3. Browse in BN
    u_bn = FakeUpdate(9102, text="open")
    await browse_handlers.show_event_detail(u_bn, ctx, ev_id)
    bn_user_card = u_bn.effective_message.replies[0]["text"]
    assert u_bn.effective_message.replies[0]["disable_web_page_preview"] is True
    _assert_no_raw_url_in_visible_text(bn_user_card)
    assert ">অফিসিয়াল Binance লিংক</a>" in bn_user_card

    # 4. Notifications (new_event, leaderboard, ending_soon, ended) — zero raw URLs
    await notifier.notify_new_event(ev)
    await notifier.notify_leaderboard_update(ev, "hash-compact-audit", snap["top_10_json"])
    await notifier.notify_ending_soon(ev)
    await notifier.notify_event_ended(ev)
    assert len(bot.sent_messages) >= 8
    for msg in bot.sent_messages:
        assert msg["disable_web_page_preview"] is True
        _assert_no_raw_url_in_visible_text(msg["text"])

    # 5. Admin live user-card preview (EN + BN) MUST match exact user view!
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "📋 All Events", ctx)
    r_adm_list = await tap_button(OWNER_ID, "🟢 Running", ctx)
    adm_ev_btn = extract_button_texts(r_adm_list["reply_markup"])[0]
    await tap_button(OWNER_ID, adm_ev_btn, ctx)
    r_adm_prev_en = await tap_button(OWNER_ID, "👁️ Preview User Card", ctx)
    assert r_adm_prev_en["text"] == r_det_en["text"]
    assert r_adm_prev_en["disable_web_page_preview"] is True
    _assert_no_raw_url_in_visible_text(r_adm_prev_en["text"])

    r_adm_prev_bn = await tap_button(OWNER_ID, "🇧🇩 Preview Bengali", ctx)
    assert r_adm_prev_bn["text"] == bn_user_card
    _assert_no_raw_url_in_visible_text(r_adm_prev_bn["text"])

    # 6. Admin Manual-Add Wizard Step 13 preview MUST match user Spot card & never show raw URL!
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "➕ Add Event Manually", ctx)
    await tap_button(OWNER_ID, "Binance Internal", ctx)
    await tap_button(OWNER_ID, "Spot Trading Tournament", ctx)
    await tap_button(OWNER_ID, "Spot Trading Tournament", ctx)
    await tap_button(OWNER_ID, "Spot Trading Tournament Season 99", ctx)
    await tap_button(OWNER_ID, "Spot Trading Tournament Season 99", ctx)
    await tap_button(OWNER_ID, "2026-12-10 10:00 UTC", ctx)
    await tap_button(OWNER_ID, "2026-12-17 10:00 UTC", ctx)
    await tap_button(OWNER_ID, "250 BNB", ctx)
    await tap_button(
        OWNER_ID,
        "pairs: ETH/USDC, SIGN/USDT\nmin_volume: 500 USD\nranks:\n1st | 100 BNB\n2nd-10th | 150 BNB",
        ctx,
    )
    await tap_button(OWNER_ID, "১. Join Now ক্লিক করুন", ctx)
    await tap_button(OWNER_ID, "1. Click Join Now", ctx)
    r_wiz_bn = await tap_button(
        OWNER_ID,
        "https://www.binance.com/en/support/announcement/detail/spot-s99-wiz",
        ctx,
    )
    _assert_no_raw_url_in_visible_text(r_wiz_bn["text"])
    assert "🏆 <b>Spot Season 99</b>" in r_wiz_bn["text"]
    assert "💰 Prize: 250 BNB" in r_wiz_bn["text"]
    assert ">অফিসিয়াল Binance লিংক</a>" in r_wiz_bn["text"]
    assert "Starts:" not in r_wiz_bn["text"]
    assert "Last Updated" not in r_wiz_bn["text"]

    r_wiz_en = await tap_button(OWNER_ID, "🇬🇧 Preview English", ctx)
    _assert_no_raw_url_in_visible_text(r_wiz_en["text"])
    assert "🏆 <b>Spot Season 99</b>" in r_wiz_en["text"]
    assert "💰 Prize: 250 BNB" in r_wiz_en["text"]
    assert ">Official Binance Link</a>" in r_wiz_en["text"]


@pytest.mark.asyncio
async def test_html_escaping_and_entity_error_plain_fallback_without_raw_url() -> None:
    """Dynamic text is HTML-escaped; on Telegram HTML entity error, show_screen falls back to
    plain text WITHOUT raw URL and logs TelegramHtmlEntityError.
    """
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    await db.upsert_user(9201, "esc_user")
    await db.set_user_language(9201, "en")

    ev, snap = await _seed_season_16_with_stats(db, with_stats=True)
    # Inject special HTML characters into pairs and min_volume
    det_en = await db.get_event_detail(ev["id"], "en")
    extra = dict(det_en.get("extra_json") or {})
    extra["pairs"] = ["A&B/USDT", "C<D>/USDC"]
    extra["min_volume"] = "500 USD & up"
    await db.upsert_event_detail(ev["id"], "en", {**det_en, "extra_json": extra})

    det_en = await db.get_event_detail(ev["id"], "en")
    rendered = render_event_detail(ev, det_en, "en", snapshot=snap)
    assert "A&amp;B/USDT · C&lt;D&gt;/USDC" in rendered
    assert "500 USD &amp; up" in rendered
    assert "<D>" not in rendered

    # Simulate Telegram BadRequest ("Can't parse entities") on first reply_text call
    class _EntityFailOnceMessage(FakeMessage):
        def __init__(self, text: str = "") -> None:
            super().__init__(text=text)
            self.fail_html = True

        async def reply_text(
            self,
            text: str,
            parse_mode: str | None = None,
            reply_markup: Any = None,
            disable_web_page_preview: bool = False,
        ) -> dict[str, Any]:
            if parse_mode == ParseMode.HTML and self.fail_html:
                self.fail_html = False
                raise BadRequest("Can't parse entities: unsupported start tag")
            return await super().reply_text(
                text=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                disable_web_page_preview=disable_web_page_preview,
            )

    bot = FakeBot()
    ctx = FakeContext(bot, {"db": db, "error_log": err_log})
    upd = FakeUpdate(9201, text="open")
    upd.effective_message = _EntityFailOnceMessage("open")

    await browse_handlers.show_event_detail(upd, ctx, str(ev["id"]))
    assert len(upd.effective_message.replies) == 1
    fallback = upd.effective_message.replies[0]
    assert fallback["parse_mode"] is None
    assert fallback["disable_web_page_preview"] is True
    assert "Official Binance Link" in fallback["text"]
    assert "https://www.binance.com" not in fallback["text"]
    assert "<a href" not in fallback["text"]
    assert any(
        e["error_type"] == "TelegramHtmlEntityError" and e["component"] == "telegram"
        for e in db.store.error_logs
    )


def test_version_bumped_and_dhaka_compact_time_formatting() -> None:
    """Verify BOT_VERSION bumped to 1.4.5 for deploy verification and exact BN/EN Dhaka formatting."""
    assert BOT_VERSION == "1.21.1"
    hs = HealthState()
    assert hs.build_payload()["version"] == "1.21.1"

    dt_afternoon = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    dt_morning = datetime(2026, 12, 13, 0, 59, tzinfo=timezone.utc)
    assert format_dhaka_datetime_compact(dt_afternoon, "en") == "2026-12-17 16:00 Dhaka"
    assert format_dhaka_datetime_compact(dt_afternoon, "bn") == "2026-12-17 বিকাল ৪:০০ Dhaka"
    assert format_dhaka_datetime_compact(dt_morning, "en") == "2026-12-13 06:59 Dhaka"
    assert format_dhaka_datetime_compact(dt_morning, "bn") == "2026-12-13 সকাল ৬:৫৯ Dhaka"


# ===========================================================================
# Section 3: test_spot_reward_calculator.py
# ===========================================================================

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
    assert BOT_VERSION == "1.21.1"
    assert HealthState().build_payload()["version"] == "1.21.1"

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


# ===========================================================================
# Section 4: test_locked_card_notification_style.py
# ===========================================================================

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from telegram.constants import ParseMode
from telegram.error import BadRequest

from bot.checkers.leaderboard import LeaderboardChecker, clear_after_1000_cache
from bot.config import BOT_VERSION
from bot.formatting import (
    render_event_detail,
    render_leaderboard_notification_short,
    strip_html_to_plain_text,
)
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from bot.services.prices import TokenPriceQuote, TokenPriceService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeMessage,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)

OWNER_ID = 945001
_3_USER_EN = 945010
_3_USER_BN = 945011
S15_URL = "https://www.binance.com/en/support/announcement/detail/spot-season-15-sent"
SCI_RE = re.compile(r"\b\d+(?:\.\d+)?[eE][+-]\d+\b")
_3_RAW_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def _season15_fixture(
    *,
    status: str = "running",
    official_url: str = S15_URL,
    pairs: list[str] | str | None = None,
    min_volume: str = "500 USD",
    prize_pool_text: str = "8,000,000 SENT",
    prize_pool_amount: Decimal = Decimal("8000000"),
    prize_token: str = "SENT",
    prop_pool: str = "1600000",
    prop_cap: str = "2000",
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    # End: 2026-12-16 10:00 UTC == 16 Dec, 16:00 Dhaka == 16 Dec, বিকাল ৪:০০
    end_utc = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    start_utc = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
    extra = {
        "season": "Season 15",
        "pairs": pairs if pairs is not None else ["ALGO/USDC", "SENT/USDT", "STRK/USDT"],
        "min_volume": min_volume,
        "proportional_pool_amount": prop_pool,
        "proportional_pool_token": prize_token,
        "proportional_cap_per_user": prop_cap,
    }
    ranks = [
        {"rank_range": "1st-1000th", "reward": f"6,400,000 {prize_token}"},
        {
            "rank_range": "All Remaining Eligible Participants",
            "reward": f"Proportional share of {prop_pool} {prize_token}, capped at {prop_cap} {prize_token} per user",
        },
    ]
    ev = {
        "id": "00000000-0000-0000-0000-000000001515",
        "event_type": "spot_tournament",
        "status": status,
        "start_at": start_utc,
        "end_at": end_utc,
        "prize_pool_text": prize_pool_text,
        "prize_pool_amount": prize_pool_amount,
        "prize_token": prize_token,
        "official_url": official_url,
        "updated_at": datetime(2026, 12, 13, 4, 0, tzinfo=timezone.utc),
    }
    det_en = {
        "title": "Spot Trading Tournament Season 15: Trade to Share 8,000,000 SENT",
        "short_title": "Spot Season 15",
        "how_to_join": "1. Join\n2. Trade",
        "rank_table_json": ranks,
        "extra_json": dict(extra),
    }
    det_bn = {
        "title": "স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৫",
        "short_title": "Spot Season 15",
        "how_to_join": "১. যোগ দিন\n২. ট্রেড করুন",
        "rank_table_json": ranks,
        "extra_json": dict(extra),
    }
    return ev, det_en, det_bn


def _season15_snapshot() -> dict[str, Any]:
    # 03:59 UTC == 09:59 Dhaka == সকাল ৯:৫৯
    lb_utc = datetime(2026, 12, 13, 3, 59, tzinfo=timezone.utc)
    return {
        "snapshot_hash": "hash-locked-s15-598",
        "top_10_json": [{"rank": 1, "user_masked": "wh***1", "volume": "$5,000,000", "reward": "80,000 SENT"}],
        "total_participants": 1598,
        "after_1000_count": 598,
        "after_1000_total_volume": Decimal("317472"),
        "binance_updated_at": lb_utc,
        "fetched_at": lb_utc,
    }


def _sent_price_quote(*, is_stale: bool = False) -> TokenPriceQuote:
    # 05:38 UTC == 11:38 Dhaka == সকাল ১১:৩৮
    # (1,600,000 / 317,472) * 1,000 = 5,039.8145348... -> rounds to 5,040 SENT
    # 5,039.8145348... * 0.02653 = 133.70627... -> $133.71
    # 2,000 * 0.02653 = 53.06 -> $53.06
    return TokenPriceQuote(
        token="SENT",
        symbol="SENTUSDT",
        price_usdt=Decimal("0.02653"),
        fetched_at=datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc),
        is_stable=False,
        is_stale=is_stale,
        source="okx",
    )


def test_exact_locked_spot_card_style1_bn_and_en() -> None:
    """Character-for-character verification of locked Spot Detail Card Style 1 (BN + EN)."""
    clear_after_1000_cache()
    ev, det_en, det_bn = _season15_fixture()
    snap = _season15_snapshot()
    quote = _sent_price_quote(is_stale=False)

    now_ref = datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc)
    bn_html = render_event_detail(
        ev, det_bn, "bn", snapshot=snap, price_quote=quote, now_utc=now_ref
    )
    expected_bn = (
        "🏆 <b>Spot Season 15</b>\n"
        "💰 Prize: 8,000,000 SENT\n"
        "🟢 চলছে · শেষ হতে বাকি ৩ দিন ৪ ঘণ্টা ২২ মিনিট\n"
        "শেষ: ১৬ ডিসেম্বর বিকাল ৪:০০ Dhaka\n"
        "\n"
        "📊 Pair: ALGO/USDC · SENT/USDT · STRK/USDT\n"
        "🎯 সর্বনিম্ন volume: 500 USD\n"
        "\n"
        "👥 Top 1,000-এর পরে: <b>৫৯৮ জন</b>\n"
        "📈 মোট volume: <b>$317,472</b>\n"
        "🎁 প্রতি 1,000 volume-এ: <b>~5,040 SENT ≈ $133.71</b>\n"
        "🔒 Cap: 2,000 SENT ≈ $53.06\n"
        "\n"
        "🕐 Binance data: 09:59 Dhaka · Update পেয়েছি 09:59-এ\n"
        f'📢 <a href="{S15_URL}">অফিসিয়াল Binance লিংক</a>'
    )
    assert bn_html == expected_bn

    en_html = render_event_detail(
        ev, det_en, "en", snapshot=snap, price_quote=quote, now_utc=now_ref
    )
    expected_en = (
        "🏆 <b>Spot Season 15</b>\n"
        "💰 Prize: 8,000,000 SENT\n"
        "🟢 Running · Ends in 3d 4h 22m\n"
        "Ends: 16 Dec 16:00 Dhaka\n"
        "\n"
        "📊 Pairs: ALGO/USDC · SENT/USDT · STRK/USDT\n"
        "🎯 Minimum volume: 500 USD\n"
        "\n"
        "👥 After Top 1,000: <b>598 users</b>\n"
        "📈 Total volume: <b>$317,472</b>\n"
        "🎁 Per 1,000 volume: <b>~5,040 SENT ≈ $133.71</b>\n"
        "🔒 Cap: 2,000 SENT ≈ $53.06\n"
        "\n"
        "🕐 Binance data: 09:59 Dhaka · Received 09:59\n"
        f'📢 <a href="{S15_URL}">Official Binance Link</a>'
    )
    assert en_html == expected_en

    # Zero raw URL in visible text, zero scientific notation
    assert not _3_RAW_URL_RE.search(strip_html_to_plain_text(bn_html))
    assert not _3_RAW_URL_RE.search(strip_html_to_plain_text(en_html))
    assert not SCI_RE.search(bn_html)
    assert not SCI_RE.search(en_html)


def test_exact_locked_leaderboard_notification_style_a_bn_and_en() -> None:
    """Character-for-character verification of locked Leaderboard Notification Style A (BN + EN)."""
    clear_after_1000_cache()
    ev, det_en, det_bn = _season15_fixture()
    snap = _season15_snapshot()
    quote = _sent_price_quote(is_stale=False)

    now_ref = datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc)
    bn_notif = render_leaderboard_notification_short(
        ev, det_bn, "bn", snapshot=snap, price_quote=quote, now_utc=now_ref
    )
    expected_bn = (
        "🏆 <b>Season 15 লিডারবোর্ড আপডেট</b>\n"
        "🟢 শেষ হতে বাকি ৩ দিন ৪ ঘণ্টা ২২ মিনিট · শেষ ১৬ ডিসেম্বর বিকাল ৪:০০\n"
        "\n"
        "👥 Top 1,000-এর পরে: <b>৫৯৮ জন</b>\n"
        "📈 মোট volume: <b>$317,472</b>\n"
        "🎁 প্রতি 1,000 volume-এ: <b>~5,040 SENT ≈ $133.71</b>\n"
        "🔒 Cap: 2,000 SENT ≈ $53.06\n"
        "\n"
        "🕐 Binance data: 09:59 Dhaka · Update পেয়েছি 09:59-এ\n"
        f'📢 <a href="{S15_URL}">অফিসিয়াল লিংক</a>'
    )
    assert bn_notif == expected_bn

    en_notif = render_leaderboard_notification_short(
        ev, det_en, "en", snapshot=snap, price_quote=quote, now_utc=now_ref
    )
    expected_en = (
        "🏆 <b>Season 15 Leaderboard Updated</b>\n"
        "🟢 Ends in 3d 4h 22m · Ends 16 Dec 16:00\n"
        "\n"
        "👥 After Top 1,000: <b>598 users</b>\n"
        "📈 Total volume: <b>$317,472</b>\n"
        "🎁 Per 1,000 volume: <b>~5,040 SENT ≈ $133.71</b>\n"
        "🔒 Cap: 2,000 SENT ≈ $53.06\n"
        "\n"
        "🕐 Binance data: 09:59 Dhaka · Received 09:59\n"
        f'📢 <a href="{S15_URL}">Official Link</a>'
    )
    assert en_notif == expected_en
    assert not _3_RAW_URL_RE.search(strip_html_to_plain_text(bn_notif))
    assert not _3_RAW_URL_RE.search(strip_html_to_plain_text(en_notif))


def test_status_variants_running_upcoming_ended_bn_and_en() -> None:
    """Status emoji & label reflect exact event state: 🟢 running, 🟡 upcoming, ⚪ ended."""
    clear_after_1000_cache()
    now_running = datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc)
    now_upcoming = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)
    cases = [
        ("running", now_running, "🟢 Running · Ends in 3d 4h 22m\nEnds: 16 Dec 16:00 Dhaka", "🟢 চলছে · শেষ হতে বাকি ৩ দিন ৪ ঘণ্টা ২২ মিনিট\nশেষ: ১৬ ডিসেম্বর বিকাল ৪:০০ Dhaka"),
        ("upcoming", now_upcoming, "🟡 Upcoming · Starts in 1d 5h 0m\nStarts: 9 Dec 16:00 Dhaka", "🟡 আসন্ন · শুরু হতে বাকি ১ দিন ৫ ঘণ্টা ০ মিনিট\nশুরু: ৯ ডিসেম্বর বিকাল ৪:০০ Dhaka"),
        ("ended", now_running, "⚪ Ended\nEnds: 16 Dec 16:00 Dhaka", "⚪ শেষ হয়ে গেছে\nশেষ: ১৬ ডিসেম্বর বিকাল ৪:০০ Dhaka"),
    ]
    for status, now_dt, exp_en, exp_bn in cases:
        ev, det_en, det_bn = _season15_fixture(status=status)
        en_card = render_event_detail(ev, det_en, "en", snapshot=None, now_utc=now_dt)
        bn_card = render_event_detail(ev, det_bn, "bn", snapshot=None, now_utc=now_dt)
        assert exp_en in en_card
        assert exp_bn in bn_card


def test_stale_price_hides_usd_and_drops_price_time_in_card_and_notification() -> None:
    """When price_quote.is_stale is True (or None): show token only, NO ≈ $, drop price-time."""
    clear_after_1000_cache()
    ev, det_en, det_bn = _season15_fixture()
    snap = _season15_snapshot()

    now_ref = datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc)
    for pq in (_sent_price_quote(is_stale=True), None):
        en_card = render_event_detail(ev, det_en, "en", snapshot=snap, price_quote=pq, now_utc=now_ref)
        bn_card = render_event_detail(ev, det_bn, "bn", snapshot=snap, price_quote=pq, now_utc=now_ref)

        assert "🎁 Per 1,000 volume: <b>~5,040 SENT</b>" in en_card
        assert "🔒 Cap: 2,000 SENT\n" in en_card
        assert "≈ $" not in en_card
        assert "Price:" not in en_card
        assert "🕐 Binance data: 09:59 Dhaka · Received 09:59\n" in en_card

        assert "🎁 প্রতি 1,000 volume-এ: <b>~5,040 SENT</b>" in bn_card
        assert "🔒 Cap: 2,000 SENT\n" in bn_card
        assert "≈ $" not in bn_card
        assert "দাম:" not in bn_card
        assert "🕐 Binance data: 09:59 Dhaka · Update পেয়েছি 09:59-এ\n" in bn_card

        en_notif = render_leaderboard_notification_short(ev, det_en, "en", snapshot=snap, price_quote=pq)
        bn_notif = render_leaderboard_notification_short(ev, det_bn, "bn", snapshot=snap, price_quote=pq)
        assert "🎁 Per 1,000 volume: <b>~5,040 SENT</b>" in en_notif
        assert "🔒 Cap: 2,000 SENT\n" in en_notif
        assert "≈ $" not in en_notif
        assert "🎁 প্রতি 1,000 volume-এ: <b>~5,040 SENT</b>" in bn_notif
        assert "🔒 Cap: 2,000 SENT\n" in bn_notif
        assert "≈ $" not in bn_notif


def test_stablecoin_and_unavailable_variants_bn_and_en() -> None:
    """Stablecoin reward shows $ only (no price-time); unavailable replaces stat block with 1 honest line."""
    clear_after_1000_cache()
    # 1. Stablecoin (USDC): pool 52,000 USDC / 10,000,000 vol * 1,000 = $5.20, cap $500
    ev_st, det_en_st, det_bn_st = _season15_fixture(
        prize_pool_text="100,000 USDC",
        prize_pool_amount=Decimal("100000"),
        prize_token="USDC",
        prop_pool="52000",
        prop_cap="500",
        pairs="ETH/USDC, BTC/USDC",  # comma string must still become dot-separated!
    )
    snap_st = {
        **_season15_snapshot(),
        "snapshot_hash": "hash-locked-usdc-stable",
        "after_1000_count": 1000,
        "after_1000_total_volume": Decimal("10000000"),
    }
    usdc_q = TokenPriceService(http_client=None).get_cached_quote("USDC")

    now_ref = datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc)
    en_st = render_event_detail(ev_st, det_en_st, "en", snapshot=snap_st, price_quote=usdc_q, now_utc=now_ref)
    bn_st = render_event_detail(ev_st, det_bn_st, "bn", snapshot=snap_st, price_quote=usdc_q, now_utc=now_ref)
    assert "📊 Pairs: ETH/USDC · BTC/USDC" in en_st
    assert "🎁 Per 1,000 volume: <b>~$5.20</b>" in en_st
    assert "🔒 Cap: $500\n" in en_st
    assert "≈" not in en_st and "Price:" not in en_st
    assert "🕐 Binance data: 09:59 Dhaka · Received 09:59\n" in en_st

    assert "📊 Pair: ETH/USDC · BTC/USDC" in bn_st
    assert "🎁 প্রতি 1,000 volume-এ: <b>~$5.20</b>" in bn_st
    assert "🔒 Cap: $500\n" in bn_st
    assert "≈" not in bn_st and "দাম:" not in bn_st

    en_st_n = render_leaderboard_notification_short(ev_st, det_en_st, "en", snapshot=snap_st, price_quote=usdc_q)
    assert "🎁 Per 1,000 volume: <b>~$5.20</b>" in en_st_n
    assert "🔒 Cap: $500\n" in en_st_n
    assert "≈" not in en_st_n

    # 2. Unavailable after-1,000 -> replaces 4-line block with 1 honest line, no 🕐 fake time
    ev_na, det_en_na, det_bn_na = _season15_fixture()
    en_na = render_event_detail(ev_na, det_en_na, "en", snapshot=None)
    bn_na = render_event_detail(ev_na, det_bn_na, "bn", snapshot=None)
    assert "\n\n👥 After Top 1,000: not published yet\n\n📢 " in en_na
    assert "\n\n👥 Top 1,000-এর পরে: এখনো প্রকাশিত হয়নি\n\n📢 " in bn_na
    assert "📈" not in en_na and "🎁" not in en_na and "🔒" not in en_na and "🕐" not in en_na


@pytest.mark.asyncio
async def test_escaping_fallback_and_admin_preview_matches_user_view_with_price() -> None:
    """Admin live preview & manual wizard preview match user Style 1 card byte-for-byte; HTML fallback hides raw URL."""
    clear_after_1000_cache()
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(_3_USER_EN, "u_en")
    await db.set_user_language(_3_USER_EN, "en")
    await db.upsert_user(_3_USER_BN, "u_bn")
    await db.set_user_language(_3_USER_BN, "bn")

    price_svc = TokenPriceService(http_client=None, ttl_seconds=7 * 86400, max_stale_seconds=7 * 86400)
    price_svc.set_quote(
        "SENT",
        Decimal("0.02653"),
        fetched_at=datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc),
        source="okx",
    )

    bot = FakeBot()
    err_log = ErrorLogService(db=db)
    notifier = NotificationService(db=db, bot=bot, error_log=err_log, price_service=price_svc)
    svc = EventService(db=db, notifier=notifier)

    ev_tpl, det_en, det_bn = _season15_fixture(pairs=["A&B/USDT", "C<D>/USDC"])
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s15-preview-parity",
        event_type="spot_tournament",
        start_at=ev_tpl["start_at"],
        end_at=ev_tpl["end_at"],
        prize_pool_text="8,000,000 SENT",
        prize_pool_amount=Decimal("8000000"),
        prize_token="SENT",
        official_url=S15_URL,
        detail_en=det_en,
        detail_bn=det_bn,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=datetime(2026, 12, 13, 4, 0, tzinfo=timezone.utc), notify=False)
    lb = LeaderboardChecker(http_client=None, db=db, notifier=None, price_service=price_svc)
    await lb.process_snapshot(
        ev,
        top_10=[{"rank": 1, "user_masked": "wh***1", "volume": "$5,000,000", "reward": "80,000 SENT"}],
        total_participants=1598,
        after_1000_count=598,
        after_1000_total_volume=Decimal("317472"),
        binance_updated_at=datetime(2026, 12, 13, 3, 59, tzinfo=timezone.utc),
    )

    ctx = FakeContext(
        bot,
        {
            "db": db,
            "event_service": svc,
            "notifier": notifier,
            "price_service": price_svc,
            "error_log": err_log,
        },
    )

    # User views (EN + BN)
    u_en = FakeUpdate(_3_USER_EN, text="open")
    await browse_handlers.show_event_detail(u_en, ctx, str(ev["id"]))
    user_en_card = u_en.effective_message.replies[0]["text"]
    assert "📊 Pairs: A&amp;B/USDT · C&lt;D&gt;/USDC" in user_en_card
    assert "🎁 Per 1,000 volume: <b>~5,040 SENT ≈ $133.71</b>" in user_en_card

    u_bn = FakeUpdate(_3_USER_BN, text="open")
    await browse_handlers.show_event_detail(u_bn, ctx, str(ev["id"]))
    user_bn_card = u_bn.effective_message.replies[0]["text"]

    # Admin live preview (EN + BN) MUST match user view byte-for-byte
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "📋 All Events", ctx)
    r_list = await tap_button(OWNER_ID, "🟢 Running", ctx)
    ev_btn = extract_button_texts(r_list["reply_markup"])[0]
    await tap_button(OWNER_ID, ev_btn, ctx)
    r_prev_en = await tap_button(OWNER_ID, "👁️ Preview User Card", ctx)
    assert r_prev_en["text"] == user_en_card
    r_prev_bn = await tap_button(OWNER_ID, "🇧🇩 Preview Bengali", ctx)
    assert r_prev_bn["text"] == user_bn_card

    # Plain-text fallback on HTML entity error strips tags and NEVER leaks raw URL
    class _FailHtmlMsg(FakeMessage):
        def __init__(self) -> None:
            super().__init__("open")
            self.failed_once = False

        async def reply_text(
            self,
            text: str,
            parse_mode: str | None = None,
            reply_markup: Any = None,
            disable_web_page_preview: bool = False,
        ) -> dict[str, Any]:
            if parse_mode == ParseMode.HTML and not self.failed_once:
                self.failed_once = True
                raise BadRequest("Can't parse entities: bad tag")
            return await super().reply_text(
                text=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                disable_web_page_preview=disable_web_page_preview,
            )

    upd_fb = FakeUpdate(_3_USER_EN, text="open")
    upd_fb.effective_message = _FailHtmlMsg()
    await browse_handlers.show_event_detail(upd_fb, ctx, str(ev["id"]))
    fb = upd_fb.effective_message.replies[0]
    assert fb["parse_mode"] is None
    assert fb["disable_web_page_preview"] is True
    assert "https://" not in fb["text"]
    assert "Official Binance Link" in fb["text"]
    assert "5,040 SENT ≈ $133.71" in fb["text"]


def test_other_four_event_templates_share_consistent_visual_language_and_version_145() -> None:
    """Alpha Trading, Alpha Points, DeFi, and Booster templates use consistent emoji + bold values + grouping."""
    assert BOT_VERSION == "1.21.1"
    assert HealthState().build_payload()["version"] == "1.21.1"

    now = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)
    base = {
        "status": "running",
        "start_at": now - timedelta(days=1),
        "end_at": now + timedelta(days=5),
        "official_url": "https://www.binance.com/en/support/announcement/detail/test-ev",
        "updated_at": now,
    }

    # Alpha Trading
    at_text = render_event_detail(
        {**base, "event_type": "alpha_trading", "prize_pool_text": "1,000,000 STRN", "prize_token": "STRN"},
        {
            "title": "STRN Alpha Trading Competition",
            "how_to_join": "1. Join\n2. Buy STRN",
            "extra_json": {
                "token": "STRN",
                "rounds": "2 rounds",
                "pool_per_round": "1,000,000 STRN",
                "per_winner": "500 STRN",
                "winners_count": "Top 2,000",
                "early_bird_multipliers": [{"day": "Day 1", "multiplier": "2.0x"}],
            },
        },
        "en",
    )
    assert "\n\n" in at_text
    assert "🔺 <b>Alpha Trading — STRN</b>" in at_text
    assert "💰 Prize: 1,000,000 STRN · 500 STRN each" in at_text
    assert "🟢 Running · Ends" in at_text
    assert "⚖️ Volume count multiplier:" in at_text
    assert "Day 1: 2.0x" in at_text or "Day 1: <b>2.0x</b>" in at_text
    assert "🏆 Finish in Top 2,000 to win" in at_text

    # Alpha Points
    ap_text = render_event_detail(
        {**base, "event_type": "alpha_points", "prize_pool_text": "60 CYS", "prize_token": "CYS"},
        {
            "title": "CYS Alpha Points Airdrop",
            "how_to_join": "1. Open Alpha Events\n2. Confirm",
            "extra_json": {
                "token": "CYS",
                "event_kind": "Airdrop",
                "threshold": "245 points",
                "cost_points": "15 points",
                "allocation": "60 CYS",
            },
        },
        "en",
    )
    assert "🔺 <b>Alpha Points Airdrop — CYS</b>" in ap_text
    assert "🎁 You get: 60 CYS" in ap_text
    assert "🎯 Needed: <b>245+ points</b> · Cost 15 points" in ap_text
    assert "⚠️ Binance does not publish remaining slots — check in the App" in ap_text

    # DeFi Event
    defi_text = render_event_detail(
        {**base, "event_type": "defi", "prize_pool_text": "$50,000 BNB"},
        {
            "title": "Plume nFXCF Vault",
            "how_to_join": "1. Open DeFi\n2. Subscribe",
            "reward_text": "$50,000 BNB equal share",
            "extra_json": {
                "vault_name": "Plume nFXCF",
                "protocol": "Plume",
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "apy": "~8.5% APY",
                "lock_period": "30 days",
                "redemption_rules": "Monthly redemption",
            },
        },
        "en",
    )
    assert "\n\n" in defi_text
    assert "🏦 <b>Plume nFXCF</b>" in defi_text
    assert "📈 APY: <b>~8.5% APY</b>" in defi_text
    assert "🔒 Hold / Lock Period: <b>30 days</b>" in defi_text
    assert "⚠️ Principal is NOT protected" in defi_text

    # Booster Campaign
    booster_text = render_event_detail(
        {**base, "event_type": "booster", "prize_pool_text": "1,000,000 BOOST", "prize_token": "BOOST"},
        {
            "title": "Boost Project Campaign",
            "how_to_join": "1. Claim manually in Booster tab",
            "extra_json": {
                "project": "BoostFi",
                "token": "BOOST",
                "stages": "Week 1",
                "alpha_threshold": "61 points (checked)",
                "quests": [{"action": "Swap $10", "verification": "on-chain"}],
                "vesting": "TGE unlock",
            },
        },
        "en",
    )
    assert "\n\n" in booster_text
    assert "🚀 <b>Booster Campaign — Boost Project Campaign</b>" in booster_text
    assert "🎯 61 points (checked)" in booster_text
    assert "🎁 Total reward: <b>1,000,000 BOOST</b>" in booster_text
    assert "Personal progress in Binance Wallet only" in booster_text


# ===========================================================================
# Section 5: test_time_clarity_and_countdown.py
# ===========================================================================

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
# 5. Spot Card v1.21.1 Fixes: No Price-Time Line + >2h Stale Badge (BN + EN)
# ---------------------------------------------------------------------------


def test_v1220_spot_card_no_price_time_line_keeps_usdt_and_shows_stale_badge_over_2h() -> None:
    """v1.21.1:
    1. Spot card BN + EN removes '💱 দাম: ...' / '💱 Price: ...' entirely while keeping per-1,000 & cap ≈ $...
    2. Running Spot card shows clear stale badge when Binance data is > 2 hours old (e.g. 14:59 vs 19:17 = 4h 18m),
       omits contradictory ~1h note when stale, and omits stale badge when <= 2h old or ended.
    """
    clear_after_1000_cache()
    ev, det_en, det_bn = _season15_fixture()
    quote = _sent_price_quote(is_stale=False)

    # Case A: Fresh (1h 02m old <= 2h) -> no 💱 line, per-1,000 & cap ≈ $ kept, normal ~1h note, NO stale badge
    data_fresh = datetime(2026, 12, 14, 4, 59, tzinfo=timezone.utc)  # 10:59 Dhaka
    recv_fresh = datetime(2026, 12, 14, 6, 1, tzinfo=timezone.utc)   # 12:01 Dhaka
    now_fresh = datetime(2026, 12, 14, 6, 5, tzinfo=timezone.utc)    # 12:05 Dhaka (1h 06m old)
    snap_fresh = _season15_snapshot()
    snap_fresh["binance_updated_at"] = data_fresh
    snap_fresh["received_at"] = recv_fresh
    snap_fresh["fetched_at"] = recv_fresh

    bn_fresh = render_event_detail(ev, det_bn, "bn", snapshot=snap_fresh, price_quote=quote, now_utc=now_fresh)
    en_fresh = render_event_detail(ev, det_en, "en", snapshot=snap_fresh, price_quote=quote, now_utc=now_fresh)
    for html_out in (bn_fresh, en_fresh):
        assert "💱" not in html_out
        assert "≈ $133.71" in html_out
        assert "≈ $53.06" in html_out
        assert "⚠️" not in html_out
    assert "ℹ️ Binance leaderboard প্রায় ১ ঘণ্টা দেরিতে প্রকাশ করে" in bn_fresh
    assert "ℹ️ Binance publishes leaderboard data about 1 hour late" in en_fresh

    # Case B: Exact owner report scenario (Binance data 14:59 Dhaka, Received 19:17 Dhaka = 4h 18m old > 2h)
    clear_after_1000_cache()
    data_stale = datetime(2026, 12, 14, 8, 59, tzinfo=timezone.utc)   # 14:59 Dhaka
    recv_stale = datetime(2026, 12, 14, 13, 17, tzinfo=timezone.utc)  # 19:17 Dhaka
    now_stale = datetime(2026, 12, 14, 13, 17, tzinfo=timezone.utc)   # 19:17 Dhaka (4h 18m old)
    snap_stale = _season15_snapshot()
    snap_stale["snapshot_hash"] = "stale-hash-v1220"
    snap_stale["binance_updated_at"] = data_stale
    snap_stale["received_at"] = recv_stale
    snap_stale["fetched_at"] = recv_stale

    bn_stale = render_event_detail(ev, det_bn, "bn", snapshot=snap_stale, price_quote=quote, now_utc=now_stale)
    en_stale = render_event_detail(ev, det_en, "en", snapshot=snap_stale, price_quote=quote, now_utc=now_stale)
    for html_out in (bn_stale, en_stale):
        assert "💱" not in html_out
        assert "≈ $133.71" in html_out
        assert "≈ $53.06" in html_out
    assert "🕐 Binance data: 14:59 Dhaka · Update পেয়েছি 19:17-এ" in bn_stale
    assert "⚠️ পুরনো ডেটা (&gt;২ ঘণ্টা: ৪ ঘণ্টা ১৮ মিনিট আগে)" in bn_stale
    assert "প্রায় ১ ঘণ্টা দেরিতে" not in bn_stale
    assert "🕐 Binance data: 14:59 Dhaka · Received 19:17" in en_stale
    assert "⚠️ Stale data (&gt;2h old: 4h 18m ago)" in en_stale
    assert "about 1 hour late" not in en_stale

    # Boundary: exactly 2h 00m 00s -> NOT stale; 2h 00m 01s -> stale
    at_2h = format_leaderboard_time_clarity(data_stale, recv_stale, "en", now_utc=data_stale + timedelta(hours=2))
    assert not any("Stale data" in line for line in at_2h)
    over_2h = format_leaderboard_time_clarity(
        data_stale, recv_stale, "en", now_utc=data_stale + timedelta(hours=2, seconds=1)
    )
    assert any("Stale data" in line for line in over_2h)

    # Ended Spot event -> finalized snapshot MUST NOT show misleading stale badge
    ev_ended = {**ev, "status": "ended"}
    en_ended = render_event_detail(ev_ended, det_en, "en", snapshot=snap_stale, price_quote=quote, now_utc=now_stale)
    assert "Stale data" not in en_ended


# ---------------------------------------------------------------------------
# 6. Version Bump Verification (v1.21.1)
# ---------------------------------------------------------------------------


def test_version_bump_v1130_and_single_schema_sql() -> None:
    """Confirm BOT_VERSION, HealthState payload, and db/schema.sql are all bumped to 1.21.1."""
    assert BOT_VERSION == "1.21.1"
    assert HealthState().build_payload()["version"] == "1.21.1"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 1.21.1" in raw_sql[:400]
