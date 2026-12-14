"""Consolidated DeFi Equal-Share, Real RWA Earn Fixture & Audit, Booster Live Participants, and Owner Role/DeFi tests."""

from __future__ import annotations


# ===========================================================================
# Section 1: test_defi_equal_share_and_lb_countdown.py
# ===========================================================================

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.checkers.announcements import (
    detect_defi_reward_mechanic,
    parse_announcement_to_candidate,
)
from bot.checkers.http_client import FetchError
from bot.checkers.onchain import OnChainChecker, TRANSFER_TOPIC, ZERO_ADDRESS_TOPIC
from bot.checkers.web3 import Web3Checker
from bot.config import BOT_VERSION
from bot.formatting import (
    format_leaderboard_countdown_line,
    get_defi_equal_share_sessions,
    is_defi_equal_share,
    render_defi_equal_share_notification,
    render_defi_event,
    render_event_button_label,
    render_event_detail,
    render_leaderboard_notification_short,
    strip_html_to_plain_text,
)
from bot.handlers import browse as browse_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from bot.services.scanner import FullScanService, format_scan_summary
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase, InMemoryStore

REPO_ROOT = Path(__file__).resolve().parents[1]
OWNER_ID = 980001
NOW_RWA = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)

RWA_EARN_REAL_ANNOUNCEMENT = """
Introducing RWA Earn: Explore Real-World Asset Yield Opportunities in Binance Wallet!
Activity Period: 2026-12-01 - 2027-01-29 (UTC)
Binance Wallet is excited to launch RWA Earn with a $1,000,000 total reward pool across three sessions!
Campaign page: https://web3.binance.com/en/earn/campaign?campaignId=rwa2026

Session 1: Ember + Bitwise
Stake at least 100 USDC to earn a boosted APR from the 300,000 USDC reward pool.
Lock period: 30 days. APY: 9.5% APY.

Session 2: Plume BlackOpal
Deposit >= 100 USDT to receive proportional rewards from $350,000 BNB based on deposit size.
Redemption: 14-day waiting period.

Session 3: Plume FALX
Deposit >= 100 USDC to equally share $50,000 BNB among all eligible users.
Receipt token: nFXCF. Redemption: 45-90 days waiting period.

Risk Warning: Principal is not protected. Digital asset prices can be volatile.
"""


# ---------------------------------------------------------------------------
# 1. RWA Earn Real Fixture: Dates, 3 Sessions, Live Status, BN/EN Card
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rwa_earn_real_fixture_dates_sessions_live_and_clean_card_bn_en() -> None:
    db = InMemoryDatabase()
    svc = EventService(db=db)

    cand = parse_announcement_to_candidate(
        "rwa-earn-2026-real",
        "RWA Earn — DeFi Event",
        RWA_EARN_REAL_ANNOUNCEMENT,
    )
    assert cand is not None
    assert cand.event_type == "defi"
    assert cand.start_at == datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    assert cand.end_at is not None and cand.end_at.year == 2027 and cand.end_at.month == 1 and cand.end_at.day == 29
    assert cand.prize_pool_amount == Decimal("1000000")

    extra = cand.detail_en["extra_json"]
    assert extra.get("campaign_id") == "rwa2026"
    sessions = extra.get("sessions") or []
    assert len(sessions) == 3

    assert "Ember" in sessions[0]["name"] and "Bitwise" in sessions[0]["name"]
    assert sessions[0]["min_deposit"] == "100 USDC"
    assert "300,000 USDC" in sessions[0]["reward_pool"]
    assert sessions[0]["is_equal_share"] is False

    assert "BlackOpal" in sessions[1]["name"]
    assert sessions[1]["min_deposit"] == "100 USDT"
    assert "350,000 BNB" in sessions[1]["reward_pool"]
    assert sessions[1]["is_equal_share"] is False

    assert "FALX" in sessions[2]["name"]
    assert sessions[2]["min_deposit"] == "100 USDC"
    assert "50,000 BNB" in sessions[2]["reward_pool"]
    assert sessions[2]["is_equal_share"] is True

    # Equal share is PER-SESSION (partial), NEVER whole-event!
    assert extra.get("equal_share_scope") == "partial"
    assert extra.get("is_equal_share") is False

    ev, action = await svc.ingest_candidate(cand, now_utc=NOW_RWA, notify=False)
    assert action == "created"
    assert ev is not None
    assert ev["status"] == "running"
    assert ev["needs_review"] is False

    det_en = await db.get_event_detail(ev["id"], "en")
    det_bn = await db.get_event_detail(ev["id"], "bn")
    assert det_en is not None and det_bn is not None

    scope, eq_sess = get_defi_equal_share_sessions(ev, det_en)
    assert scope == "partial" and len(eq_sess) == 1 and "FALX" in eq_sess[0]["name"]

    # List button label highlights equal-share session cleanly (BN + EN)
    lbl_bn = render_event_button_label(ev, det_bn, "bn")
    lbl_en = render_event_button_label(ev, det_en, "en")
    assert lbl_bn.startswith("⭐⭐ ") and "FALX সমান ভাগ" in lbl_bn
    assert lbl_en.startswith("⭐⭐ ") and "FALX Equal Share" in lbl_en

    card_bn = render_event_detail(ev, det_bn, "bn", now_utc=NOW_RWA)
    card_en = render_event_detail(ev, det_en, "en", now_utc=NOW_RWA)

    # BN minimal card: plain Ember/BlackOpal, unique divider+stars priority block ONLY on FALX!
    assert "🌐 <b>" in card_bn
    assert "🟢 চলছে · বাকি ৪৬ দিন" in card_bn
    assert "শেষ ৩০ জানু ২০২৭" in card_bn or "শেষ ২৯ জানু ২০২৭" in card_bn
    assert "💰 $1,000,000" in card_bn
    assert "1️⃣ Ember · 100 USDC+ · 300,000 USDC" in card_bn
    assert "⭐1️⃣" not in card_bn
    assert "2️⃣ BlackOpal · 100 USDT+" in card_bn
    assert "⭐2️⃣" not in card_bn
    assert "━━━━━━━━━━━━\n⭐⭐ <b>সমান ভাগের সুযোগ</b> ⭐⭐\n⭐3️⃣ FALX · 100 USDC+" in card_bn
    assert "👉 যোগ্য অংশগ্রহণকারীদের মধ্যে সমান ভাগ" in card_bn
    assert "সবার জন্য সমান ভাগ" not in card_bn
    assert "⚠️ মূলধন সুরক্ষিত নয়" in card_bn
    assert "অফিসিয়াল লিংক" in card_bn
    assert "Not published" not in card_bn
    assert "প্রকাশিত হয়নি" not in card_bn

    # EN minimal mirror: priority block ONLY on FALX, never promises 'everyone'!
    assert "🟢 Running · 46d left" in card_en
    assert "💰 $1,000,000" in card_en
    assert "1️⃣ Ember · 100 USDC+ · 300,000 USDC" in card_en
    assert "⭐1️⃣" not in card_en
    assert "2️⃣ BlackOpal · 100 USDT+" in card_en
    assert "⭐2️⃣" not in card_en
    assert "━━━━━━━━━━━━\n⭐⭐ <b>Equal-Share Opportunity</b> ⭐⭐\n⭐3️⃣ FALX · 100 USDC+" in card_en
    assert "👉 Split equally among eligible participants" in card_en
    assert "Equal Share for Everyone" not in card_en
    assert "⚠️ Principal is NOT protected" in card_en
    assert "Official Link" in card_en
    assert "Not published" not in card_en

    # Priority notification uses the exact priority block ONLY for FALX (never Ember / BlackOpal)!
    notif_bn = render_defi_equal_share_notification(ev, det_bn, "bn", now_utc=NOW_RWA)
    notif_en = render_defi_equal_share_notification(ev, det_en, "en", now_utc=NOW_RWA)
    assert "⭐⭐ <b>সমান ভাগের সুযোগ</b> ⭐⭐" in notif_bn and "⭐3️⃣ FALX" in notif_bn
    assert "👉 যোগ্য অংশগ্রহণকারীদের মধ্যে সমান ভাগ" in notif_bn
    assert "Ember" not in notif_bn and "BlackOpal" not in notif_bn
    assert "⭐⭐ <b>Equal-Share Opportunity</b> ⭐⭐" in notif_en and "⭐3️⃣ FALX" in notif_en
    assert "👉 Split equally among eligible participants" in notif_en
    assert "Ember" not in notif_en and "BlackOpal" not in notif_en


# ---------------------------------------------------------------------------
# 2. Implausible / Missing / Ended Dates -> Pending Review (NEVER Published)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_defi_implausible_1day_or_missing_or_ended_dates_go_to_pending_review() -> None:
    db = InMemoryDatabase()
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    await db.upsert_user(5001, "user1")
    svc = EventService(db=db, notifier=notifier)

    # Case A: 1-day synthetic duration (24h) -> Pending Review with clear review_reason
    one_day = EventCandidate(
        source="binance_announcement",
        source_event_id="rwa-1day-bug",
        event_type="defi",
        start_at=NOW_RWA,
        end_at=NOW_RWA + timedelta(hours=24),
        prize_pool_text="$1,000,000",
        official_url="https://www.binance.com/en/support/announcement/detail/rwa-1day-bug",
        detail_en={
            "title": "RWA Earn 1-Day Bug",
            "short_title": "RWA Earn",
            "how_to_join": "Deposit USDC",
            "extra_json": {
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "lock_period": "30 days",
            },
        },
    )
    ev_1d, act_1d = await svc.ingest_candidate(one_day, now_utc=NOW_RWA, notify=True)
    assert act_1d == "needs_review"
    assert ev_1d is not None and ev_1d["needs_review"] is True
    assert "Implausible DeFi campaign duration" in (ev_1d["review_reason"] or "")

    # Case B: Already-ended event before first seen -> SKIPPED completely (no DB row, no card, no notify)
    ended_bug = EventCandidate(
        source="binance_announcement",
        source_event_id="rwa-ended-bug",
        event_type="defi",
        start_at=NOW_RWA - timedelta(days=5),
        end_at=NOW_RWA - timedelta(hours=1),
        prize_pool_text="$1,000,000",
        official_url="https://www.binance.com/en/support/announcement/detail/rwa-ended-bug",
        detail_en={
            "title": "RWA Earn Ended Bug",
            "short_title": "RWA Ended",
            "how_to_join": "Deposit USDC",
            "extra_json": {
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "lock_period": "30 days",
            },
        },
    )
    ev_end, act_end = await svc.ingest_candidate(ended_bug, now_utc=NOW_RWA, notify=True)
    assert act_end == "skipped_ended_new"
    assert ev_end is None
    assert await db.get_event_by_source("binance_announcement", "rwa-ended-bug") is None

    # Case C: Missing dates -> Pending Review
    missing_dates = EventCandidate(
        source="binance_announcement",
        source_event_id="rwa-no-dates",
        event_type="defi",
        start_at=None,
        end_at=None,
        prize_pool_text="$1,000,000",
        official_url="https://www.binance.com/en/support/announcement/detail/rwa-no-dates",
        detail_en={
            "title": "RWA Earn Missing Dates",
            "short_title": "RWA Missing",
            "how_to_join": "Deposit USDC",
            "extra_json": {
                "dates_missing": True,
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "lock_period": "30 days",
            },
        },
    )
    ev_md, act_md = await svc.ingest_candidate(missing_dates, now_utc=NOW_RWA, notify=True)
    assert act_md == "needs_review"
    assert ev_md is not None and ev_md["needs_review"] is True
    assert "Start and end timestamps" in (ev_md["review_reason"] or "")

    # Zero user notifications sent for any of these broken candidates!
    assert len(bot.sent_messages) == 0


# ---------------------------------------------------------------------------
# 3. Multi-Source Detection Dedupe, Enrichment & Honest Dead Source Reporting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_defi_multi_source_dedupe_enrichment_notify_and_dead_source_report() -> None:
    db = InMemoryDatabase()
    bot = FakeBot()
    err_log = ErrorLogService(db=db)
    notifier = NotificationService(db=db, bot=bot)
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(6001, "user_en")
    await db.set_user_language(6001, "en")
    svc = EventService(db=db, notifier=notifier, error_log=err_log)

    # Step 1: CMS announcement has campaignId=camp777 but missing dates -> saved as needs_review
    cms_stub = EventCandidate(
        source="binance_announcement",
        source_event_id="cms-code-777",
        event_type="defi",
        start_at=None,
        end_at=None,
        prize_pool_text="$500,000",
        prize_pool_amount=Decimal("500000"),
        prize_token="USD",
        official_url="https://www.binance.com/en/support/announcement/detail/cms-code-777",
        detail_en={
            "title": "Binance Wallet RWA Earn Campaign",
            "short_title": "RWA Earn",
            "how_to_join": "Join via Binance Wallet",
            "extra_json": {
                "campaign_id": "camp777",
                "dates_missing": True,
            },
        },
    )
    ev1, act1 = await svc.ingest_candidate(cms_stub, now_utc=NOW_RWA, notify=True)
    assert act1 == "needs_review" and ev1 is not None
    # Normal user 6001 receives ZERO notifications for needs_review stub (only owner gets admin review alert)
    assert [m for m in bot.sent_messages if m["chat_id"] == 6001] == []
    bot.sent_messages.clear()

    # Step 2: Binance Wallet Discover returns live details for campaignId=camp777 ->
    # MUST dedupe into the SAME event row, promote to published, and notify!
    discover_rich = EventCandidate(
        source="binance_web3_defi",
        source_event_id="camp777",
        event_type="defi",
        start_at=NOW_RWA - timedelta(days=2),
        end_at=NOW_RWA + timedelta(days=30),
        prize_pool_text="500,000 USDC",
        prize_pool_amount=Decimal("500000"),
        prize_token="USDC",
        official_url="https://web3.binance.com/en/earn/campaign?campaignId=camp777",
        detail_en={
            "title": "Binance Wallet RWA Earn Campaign",
            "short_title": "RWA Earn",
            "how_to_join": "Deposit >= 100 USDC in Binance Wallet",
            "extra_json": {
                "campaign_id": "camp777",
                "dates_missing": False,
                "is_equal_share": True,
                "reward_mechanic": "equal_share",
                "sessions": [
                    {
                        "name": "Session 1: Ember",
                        "deposit_token": "USDC",
                        "min_deposit": "100 USDC",
                        "reward_pool": "500,000 USDC",
                        "is_equal_share": True,
                    }
                ],
            },
        },
    )

    class _FakeWeb3:
        last_source_status = {
            "web3_booster": {"ok": False, "status": "failed", "error": "HTTP 404 Booster endpoint dead"}
        }

        async def discover_defi_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            return [discover_rich]

        async def discover_booster_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            raise FetchError("HTTP 404 Booster API unavailable")

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={"web3": _FakeWeb3()},
        cooldown_seconds=0.0,
        error_log=err_log,
    )
    rep = await scanner.run_full_scan(owner_id=OWNER_ID, now_utc=NOW_RWA)

    # Deduplicated: STILL ONLY 1 DeFi event in DB, now promoted & live!
    assert len(db.store.events) == 1
    promoted = await db.get_event(ev1["id"])
    assert promoted is not None
    assert promoted["needs_review"] is False
    assert promoted["status"] == "running"
    assert len(bot.sent_messages) == 1
    assert "Equal-Share Opportunity" in bot.sent_messages[0]["text"]
    assert "Split equally among eligible participants" in bot.sent_messages[0]["text"]

    # Dead source reported honestly in ScanReport (failed != zero)
    assert len(rep.failed_sources) >= 1
    summary_en = format_scan_summary(rep, "en")
    assert "404" in summary_en

    # Step 3: Material enrichment (Session 2 added) -> updates in place & notifies on material change!
    discover_v2 = EventCandidate(
        source="binance_web3_defi",
        source_event_id="camp777",
        event_type="defi",
        start_at=NOW_RWA - timedelta(days=2),
        end_at=NOW_RWA + timedelta(days=30),
        prize_pool_text="800,000 USDC",
        prize_pool_amount=Decimal("800000"),
        prize_token="USDC",
        official_url="https://web3.binance.com/en/earn/campaign?campaignId=camp777",
        detail_en={
            "title": "Binance Wallet RWA Earn Campaign",
            "short_title": "RWA Earn",
            "how_to_join": "Deposit >= 100 USDC in Binance Wallet",
            "extra_json": {
                "campaign_id": "camp777",
                "dates_missing": False,
                "is_equal_share": True,
                "reward_mechanic": "equal_share",
                "sessions": [
                    {
                        "name": "Session 1: Ember",
                        "deposit_token": "USDC",
                        "min_deposit": "100 USDC",
                        "reward_pool": "500,000 USDC",
                        "is_equal_share": True,
                    },
                    {
                        "name": "Session 2: Plume",
                        "deposit_token": "USDT",
                        "min_deposit": "100 USDT",
                        "reward_pool": "300,000 USDT",
                        "is_equal_share": True,
                    },
                ],
            },
        },
    )
    ev_upd, act_upd = await svc.ingest_candidate(discover_v2, now_utc=NOW_RWA, notify=True)
    assert act_upd == "updated"
    assert len(db.store.events) == 1
    assert len(bot.sent_messages) == 2


# ---------------------------------------------------------------------------
# 4. Equal-Share Priority: Strict Detection, ⭐ List Pin, Card Highlight,
#    Priority Notification Order & Material-Change-Only On-Chain Updates
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_equal_share_strict_detect_list_pin_card_priority_notify_and_onchain_updates() -> None:
    # A. Strict reward-mechanic detection (never assumes equal share!)
    assert detect_defi_reward_mechanic("Eligible users will equally share 200,000 USDC")[0] is True
    assert detect_defi_reward_mechanic("Rewards distributed proportionally by deposit amount") == (
        False,
        "proportional",
    )
    assert detect_defi_reward_mechanic("Enjoy an extra 8% APR boost on your USDT stake") == (
        False,
        "apr_boost",
    )
    assert detect_defi_reward_mechanic("Stake USDC to earn vault rewards") == (False, "unknown")

    db = InMemoryDatabase()
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    await db.ensure_owner(OWNER_ID)

    # User 7001 (BN, web3 ON), User 7002 (EN, web3 ON), User 7003 (EN, web3 OFF -> must NOT receive!)
    await db.upsert_user(7001, "bn_sub")
    await db.set_user_language(7001, "bn")
    await db.upsert_user(7002, "en_sub")
    await db.set_user_language(7002, "en")
    await db.upsert_user(7003, "en_unsub")
    await db.set_user_language(7003, "en")
    await db.set_user_category_subscription(7003, "binance_web3", False)

    svc = EventService(db=db, notifier=notifier)

    normal_cand = EventCandidate(
        source="binance_web3_defi",
        source_event_id="normal-prop-vault",
        event_type="defi",
        start_at=NOW_RWA - timedelta(days=1),
        end_at=NOW_RWA + timedelta(days=10),
        prize_pool_text="100,000 USDT",
        prize_pool_amount=Decimal("100000"),
        prize_token="USDT",
        official_url="https://web3.binance.com/en/earn/normal-prop",
        detail_en={
            "title": "Aave Proportional Vault",
            "short_title": "Aave Proportional",
            "how_to_join": "Stake USDT",
            "extra_json": {
                "deposit_token": "USDT",
                "min_deposit": "100 USDT",
                "lock_period": "7 days",
                "is_equal_share": False,
                "reward_mechanic": "proportional",
            },
        },
    )
    eq_cand = EventCandidate(
        source="binance_web3_defi",
        source_event_id="equal-share-vault",
        event_type="defi",
        start_at=NOW_RWA - timedelta(days=1),
        end_at=NOW_RWA + timedelta(days=20),
        prize_pool_text="200,000 USDC",
        prize_pool_amount=Decimal("200000"),
        prize_token="USDC",
        official_url="https://web3.binance.com/en/earn/equal-vault",
        detail_en={
            "title": "Venus Equal Share Vault",
            "short_title": "Venus Equal Share",
            "how_to_join": "Deposit >= 50 USDC",
            "extra_json": {
                "deposit_token": "USDC",
                "min_deposit": "50 USDC",
                "lock_period": "14 days",
                "is_equal_share": True,
                "reward_mechanic": "equal_share",
                "receipt_token_symbol": "vUSDC",
            },
        },
        defi_vault={
            "chain_id": 56,
            "receipt_token": "0x1111111111111111111111111111111111111111",
            "receipt_decimals": 6,
            "deposit_token": "USDC",
            "min_deposit": Decimal("50"),
            "start_block": 1000,
            "last_scanned_block": 0,
            "prize_pool_usd": Decimal("200000"),
            "share_rule": "equal",
        },
    )

    # B. Priority notification order: pass normal BEFORE equal-share; scanner MUST notify equal-share FIRST!
    class _OrderedWeb3:
        async def discover_defi_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            return [normal_cand, eq_cand]

        async def discover_booster_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            return []

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={"web3": _OrderedWeb3()},
        cooldown_seconds=0.0,
    )
    await scanner.run_full_scan(owner_id=OWNER_ID, now_utc=NOW_RWA)

    # User 7003 opted out of binance_web3 -> 0 messages!
    assert all(m["chat_id"] != 7003 for m in bot.sent_messages)

    # First messages sent to 7001 & 7002 MUST be the priority Equal-Share alert!
    u7001_msgs = [m["text"] for m in bot.sent_messages if m["chat_id"] == 7001]
    u7002_msgs = [m["text"] for m in bot.sent_messages if m["chat_id"] == 7002]
    assert len(u7001_msgs) == 2 and len(u7002_msgs) == 2
    assert "⭐⭐" in u7001_msgs[0] and "সমান ভাগের সুযোগ" in u7001_msgs[0]
    assert "যোগ্য অংশগ্রহণকারীদের মধ্যে সমান ভাগ" in u7001_msgs[0]
    assert "⭐⭐" in u7002_msgs[0] and "Equal-Share Opportunity" in u7002_msgs[0]
    assert "eligible participants" in u7002_msgs[0].lower()
    # Second message is the normal DeFi event (NO equal-share star claim!)
    assert "Aave Proportional Vault" in u7002_msgs[1]
    assert "Equal-Share Opportunity" not in u7002_msgs[1]

    # C. Browse DeFi list pins equal-share event at TOP with ⭐ (even though normal ends sooner!)
    sub = await db.get_subcategory_by_key("defi_event")
    assert sub is not None
    ctx = FakeContext(bot=bot, bot_data={"db": db, "owner_id": OWNER_ID})
    upd = FakeUpdate(7002, text="DeFi")
    await browse_handlers.show_subcategory(upd, ctx, sub["id"])
    reply = upd.effective_message.replies[-1]
    kb = reply["reply_markup"]
    btn_labels = [btn.text for row in kb.keyboard for btn in row]
    assert btn_labels[0].startswith("⭐⭐ Venus Equal Share")
    assert btn_labels[1].startswith("🏆 Aave Proportional")

    # D. Card highlight + on-chain estimate participants + per-person reward (BN + EN)
    eq_ev = await db.get_event_by_source("binance_web3_defi", "equal-share-vault")
    assert eq_ev is not None
    vault = await db.get_defi_vault(eq_ev["id"])
    assert vault is not None

    # Fake RPC that serves mint logs in batches to test material-change-only updates
    rpc_state: dict[str, Any] = {"latest": 1050, "logs": []}

    def _make_log(idx: int, block: int) -> dict[str, Any]:
        addr = f"0x{idx:040x}"
        return {
            "transactionHash": f"0x{idx:064x}",
            "logIndex": hex(idx),
            "blockNumber": hex(block),
            "topics": [TRANSFER_TOPIC, ZERO_ADDRESS_TOPIC, "0x" + "0" * 24 + addr[2:]],
            "data": hex(100 * 10**6),
        }

    class _FakeRpc:
        async def get_latest_block(self, chain_id: int) -> int:
            return rpc_state["latest"]

        async def get_mint_logs(
            self, chain_id: int, token_address: str, from_block: int, to_block: int
        ) -> list[dict[str, Any]]:
            return list(rpc_state["logs"])

    bot.sent_messages.clear()
    onchain = OnChainChecker(rpc_pool=_FakeRpc(), db=db, reorg_safety=0, notifier=notifier)

    # First scan: 20 unique participants -> hits first milestone (>=10), notifies ONCE!
    rpc_state["logs"] = [_make_log(i, 1010) for i in range(1, 21)]
    stats1 = await onchain.scan_vault(vault, target_block=1050)
    assert stats1["unique_participants"] == 20
    assert stats1["estimated_reward_per_person"] == Decimal("10000")  # $200,000 / 20
    assert len(bot.sent_messages) == 2  # 7001 BN + 7002 EN (7003 unsubscribed!)
    bn_upd = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7001)
    en_upd = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7002)
    assert "সমান ভাগ আপডেট" in bn_upd and "অন-চেইন অনুমান" in bn_upd and "$10,000" in bn_upd
    assert "Equal Share Update" in en_upd and "On-chain estimate" in en_upd and "$10,000" in en_upd

    # Card itself displays ⭐ highlight, participants (labelled on-chain estimate), and per-person estimate
    eq_det_bn = await db.get_event_detail(eq_ev["id"], "bn")
    eq_det_en = await db.get_event_detail(eq_ev["id"], "en")
    eq_card_bn = render_defi_event(eq_ev, eq_det_bn, vault, stats1, "bn", now_utc=NOW_RWA)
    eq_card_en = render_defi_event(eq_ev, eq_det_en, vault, stats1, "en", now_utc=NOW_RWA)
    assert "⭐⭐ <b>সমান ভাগের সুযোগ</b> ⭐⭐" in eq_card_bn
    assert "যোগ্য অংশগ্রহণকারীদের মধ্যে সমান ভাগ" in eq_card_bn
    assert "অন-চেইন অনুমান" in eq_card_bn
    assert "$10,000" in eq_card_bn
    assert "⭐⭐ <b>Equal-Share Opportunity</b> ⭐⭐" in eq_card_en
    assert "Split equally among eligible participants" in eq_card_en
    assert "On-chain estimate" in eq_card_en
    assert "$10,000" in eq_card_en

    # Second scan: minor +1 participant (20 -> 21, 5% change) -> NO SPAM notification!
    bot.sent_messages.clear()
    vault_v2 = await db.get_defi_vault(eq_ev["id"])
    rpc_state["logs"] = [_make_log(21, 1060)]
    stats2 = await onchain.scan_vault(vault_v2, target_block=1100)
    assert stats2["unique_participants"] == 21
    assert len(bot.sent_messages) == 0

    # Third scan: material jump (+80 participants: 21 -> 101, per-person drops $10k -> ~$1,980) -> NOTIFIES!
    vault_v3 = await db.get_defi_vault(eq_ev["id"])
    rpc_state["logs"] = [_make_log(i, 1120) for i in range(22, 102)]
    stats3 = await onchain.scan_vault(vault_v3, target_block=1150)
    assert stats3["unique_participants"] == 101
    assert len(bot.sent_messages) == 2


# ---------------------------------------------------------------------------
# 5. Leaderboard Notification Live Countdown (Regular + Final, BN + EN)
# ---------------------------------------------------------------------------


def test_leaderboard_notification_live_countdown_regular_and_final_bn_en() -> None:
    """Regular & final leaderboard notifications compute fresh live countdown at send time."""
    # End time: 2026-12-17 10:00 UTC == 17 Dec 16:00 Dhaka (১৭ ডিসেম্বর বিকাল ৪:০০)
    end_utc = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    start_utc = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    # 2d 1h 59m before end -> 2026-12-15 08:01 UTC
    now_t1 = datetime(2026, 12, 15, 8, 1, tzinfo=timezone.utc)
    now_t2 = now_t1 + timedelta(minutes=10)  # 2d 1h 49m left

    ev = {
        "id": "spot-cd-1",
        "event_type": "spot_tournament",
        "status": "running",
        "start_at": start_utc,
        "end_at": end_utc,
        "prize_pool_text": "400 BNB",
        "prize_pool_amount": Decimal("400"),
        "prize_token": "BNB",
        "official_url": "https://www.binance.com/en/support/announcement/detail/spot-cd-1",
    }
    det = {
        "title": "Binance Spot Trading Tournament Season 16",
        "short_title": "Season 16",
        "extra_json": {
            "season": "Season 16",
            "proportional_pool_amount": "80",
            "proportional_pool_token": "BNB",
            "proportional_cap_per_user": "0.1",
        },
    }

    # Exact owner spec example at t1
    reg_bn_t1 = render_leaderboard_notification_short(
        ev,
        det,
        "bn",
        after_1000_count=480,
        after_1000_total_volume=Decimal("250000"),
        binance_updated_at=now_t1 - timedelta(hours=1),
        received_at=now_t1,
        now_utc=now_t1,
    )
    reg_en_t1 = render_leaderboard_notification_short(
        ev,
        det,
        "en",
        after_1000_count=480,
        after_1000_total_volume=Decimal("250000"),
        binance_updated_at=now_t1 - timedelta(hours=1),
        received_at=now_t1,
        now_utc=now_t1,
    )
    assert "🟢 শেষ হতে বাকি ২ দিন ১ ঘণ্টা ৫৯ মিনিট · শেষ ১৭ ডিসেম্বর বিকাল ৪:০০" in reg_bn_t1
    assert "🟢 Ends in 2d 1h 59m · Ends 17 Dec 16:00" in reg_en_t1

    # Fresh computation 10 minutes later at t2
    reg_bn_t2 = render_leaderboard_notification_short(
        ev,
        det,
        "bn",
        after_1000_count=490,
        after_1000_total_volume=Decimal("260000"),
        binance_updated_at=now_t2 - timedelta(hours=1),
        received_at=now_t2,
        now_utc=now_t2,
    )
    reg_en_t2 = render_leaderboard_notification_short(
        ev,
        det,
        "en",
        after_1000_count=490,
        after_1000_total_volume=Decimal("260000"),
        binance_updated_at=now_t2 - timedelta(hours=1),
        received_at=now_t2,
        now_utc=now_t2,
    )
    assert "🟢 শেষ হতে বাকি ২ দিন ১ ঘণ্টা ৪৯ মিনিট · শেষ ১৭ ডিসেম্বর বিকাল ৪:০০" in reg_bn_t2
    assert "🟢 Ends in 2d 1h 49m · Ends 17 Dec 16:00" in reg_en_t2

    # Final leaderboard notification includes ended countdown status line (BN + EN)
    final_bn = render_leaderboard_notification_short(
        {**ev, "status": "ended"},
        det,
        "bn",
        after_1000_count=510,
        after_1000_total_volume=Decimal("300000"),
        binance_updated_at=end_utc,
        received_at=end_utc + timedelta(hours=1),
        is_final=True,
        now_utc=end_utc + timedelta(hours=1),
    )
    final_en = render_leaderboard_notification_short(
        {**ev, "status": "ended"},
        det,
        "en",
        after_1000_count=510,
        after_1000_total_volume=Decimal("300000"),
        binance_updated_at=end_utc,
        received_at=end_utc + timedelta(hours=1),
        is_final=True,
        now_utc=end_utc + timedelta(hours=1),
    )
    assert "Final Leaderboard Update" in final_bn
    assert "⚪ শেষ হয়ে গেছে · শেষ ১৭ ডিসেম্বর বিকাল ৪:০০" in final_bn
    assert "শেষ হতে বাকি" not in final_bn
    assert "-" not in format_leaderboard_countdown_line(ev, "bn", now_utc=end_utc + timedelta(hours=3), is_final=True)
    assert "Final Leaderboard Update" in final_en
    assert "⚪ Ended · Ended 17 Dec 16:00" in final_en
    assert "Ends in" not in final_en
    assert "-" not in format_leaderboard_countdown_line(ev, "en", now_utc=end_utc + timedelta(hours=3), is_final=True)
    assert "https://" not in strip_html_to_plain_text(final_bn)

    # Even if is_final=True is rendered BEFORE end_at or regular snapshot arrives AFTER end_at:
    # NEVER negative, ALWAYS shows Ended / শেষ হয়ে গেছে!
    early_final_bn = format_leaderboard_countdown_line(ev, "bn", now_utc=end_utc - timedelta(minutes=20), is_final=True)
    early_final_en = format_leaderboard_countdown_line(ev, "en", now_utc=end_utc - timedelta(minutes=20), is_final=True)
    late_reg_bn = format_leaderboard_countdown_line(ev, "bn", now_utc=end_utc + timedelta(hours=2), is_final=False)
    late_reg_en = format_leaderboard_countdown_line(ev, "en", now_utc=end_utc + timedelta(hours=2), is_final=False)
    assert early_final_bn is not None and early_final_bn.startswith("⚪ শেষ হয়ে গেছে") and "-" not in early_final_bn
    assert early_final_en is not None and early_final_en.startswith("⚪ Ended") and "-" not in early_final_en
    assert late_reg_bn is not None and late_reg_bn.startswith("⚪ শেষ হয়ে গেছে") and "-" not in late_reg_bn
    assert late_reg_en is not None and late_reg_en.startswith("⚪ Ended") and "-" not in late_reg_en


# ---------------------------------------------------------------------------
# 6. Repair Existing Wrong RWA Earn Row IN PLACE (No Duplicate, No Spam)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repair_existing_broken_1day_ended_rwa_earn_row_in_place_no_duplicate_no_spam() -> None:
    """Pre-existing broken 1-day ended RWA Earn row is repaired in place with zero duplicates & zero spam."""
    db = InMemoryDatabase()
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    await db.upsert_user(8001, "user_bn")
    await db.set_user_language(8001, "bn")
    await db.upsert_user(8002, "user_en")
    await db.set_user_language(8002, "en")

    sub = await db.get_subcategory_by_key("defi_event")
    assert sub is not None
    # Seed the exact broken 1-day ended RWA Earn row that existed before v1.15.0/v1.21.0
    broken_row = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": "a083ee130bf34f3cb36d00364a8e3351",
            "subcategory_id": sub["id"],
            "event_type": "defi",
            "status": "ended",
            "is_hidden": False,
            "is_manual": False,
            "start_at": datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
            "end_at": datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc),  # 1-day ended bug!
            "prize_pool_text": "Not published",
            "prize_pool_amount": None,
            "prize_token": None,
            "official_url": "https://www.binance.com/en/support/announcement/detail/a083ee130bf34f3cb36d00364a8e3351",
            "source_hash": "old-broken-hash",
            "locked_fields": [],
            "needs_review": False,
            "review_reason": None,
            "notify_on_change": False,
            "leaderboard_url": None,
        },
        {
            "title": "RWA Earn — DeFi Event",
            "short_title": "RWA Earn",
            "how_to_join": "Not published",
            "reward_text": "Not published",
            "rank_table_json": [],
            "extra_json": {"dates_missing": True},
        },
        {
            "title": "RWA Earn — DeFi Event",
            "short_title": "RWA Earn",
            "how_to_join": "Not published",
            "reward_text": "Not published",
            "rank_table_json": [],
            "extra_json": {"dates_missing": True},
        },
    )
    orig_id = broken_row["id"]
    assert EventService.is_broken_defi_row(broken_row, await db.get_event_detail(orig_id, "en")) is True

    class _FakeAnnChecker:
        async def fetch_article_detail(self, code: str) -> dict[str, Any]:
            assert code == "a083ee130bf34f3cb36d00364a8e3351"
            return {
                "code": code,
                "title": "RWA Earn — DeFi Event",
                "body": RWA_EARN_REAL_ANNOUNCEMENT,
            }

    svc = EventService(db=db, notifier=notifier)
    rep_summary = await svc.repair_broken_defi_events(
        ann_checker=_FakeAnnChecker(), now_utc=NOW_RWA
    )
    assert rep_summary["checked"] == 1
    assert rep_summary["repaired"] == 1
    assert rep_summary["failed"] == 0

    # Zero duplicates: STILL ONLY 1 event in DB, with the EXACT same ID!
    assert len(db.store.events) == 1
    repaired = await db.get_event(orig_id)
    assert repaired is not None
    assert repaired["status"] == "running"
    assert repaired["needs_review"] is False
    assert repaired["start_at"] == datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    assert repaired["end_at"].year == 2027 and repaired["end_at"].month == 1 and repaired["end_at"].day == 29
    assert repaired["prize_pool_amount"] == Decimal("1000000")

    det_en = await db.get_event_detail(orig_id, "en")
    assert det_en is not None
    ex = det_en["extra_json"]
    assert ex.get("dates_missing") is False
    assert ex.get("equal_share_scope") == "partial"
    assert len(ex.get("sessions") or []) == 3
    # Startup repair is silent -> ZERO spam notifications!
    assert len(bot.sent_messages) == 0

    # Running repair a second time is a clean no-op (row is no longer broken)
    rep_summary2 = await svc.repair_broken_defi_events(
        ann_checker=_FakeAnnChecker(), now_utc=NOW_RWA
    )
    assert rep_summary2["checked"] == 0 and rep_summary2["repaired"] == 0
    assert len(bot.sent_messages) == 0


# ---------------------------------------------------------------------------
# 7. Version Bump (v1.21.0) & Single Idempotent db/schema.sql
# ---------------------------------------------------------------------------


def test_version_bump_v1160_and_single_schema_sql_defi_kind() -> None:
    assert BOT_VERSION == "1.23.1"
    assert HealthState().build_payload()["version"] == "1.23.1"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 1.23.1" in raw_sql[:400]
    assert raw_sql.count("'defi_equal_share_update'") == 2


# ===========================================================================
# Section 2: test_defi_rwa_real_fixture_and_audit.py
# ===========================================================================

import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.checkers.announcements import (
    AnnouncementChecker,
    _extract_body_text,
    _extract_landing_url,
    _is_garbage_redemption_or_lock,
    classify_announcement,
    detect_defi_reward_mechanic,
    parse_announcement_to_candidate,
)
from bot.checkers.http_client import FetchError
from bot.checkers.web3 import Web3Checker
from bot.config import BOT_VERSION
from bot.formatting import (
    format_utc_dhaka,
    render_event_button_label,
    render_event_detail,
)
from bot.health import HealthState
from bot.services.events import (
    EventCandidate,
    EventService,
    validate_event_candidate,
)
from bot.services.notify import NotificationService
from bot.services.scanner import FullScanService, format_scan_summary
from tests.conftest import FakeBot, InMemoryDatabase

REPO_ROOT = Path(__file__).resolve().parents[1]
_1_OWNER_ID = 981801
NOW_AUDIT = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)

# Exact live-captured CMS article a083ee130bf34f3cb36d00364a8e3351 structure (2026-12-14)
REAL_RWA_CMS_CODE = "a083ee130bf34f3cb36d00364a8e3351"
REAL_RWA_CMS_TITLE = "Introducing RWA Earn: Explore Real-World Asset Yield Opportunities in Binance Wallet"
REAL_RWA_CAMPAIGN_URL = "https://www.binance.com/en/events/rwa-season-defi"

REAL_RWA_CMS_AST = {
    "node": "root",
    "child": [
        {
            "node": "element",
            "tag": "p",
            "child": [
                {
                    "node": "text",
                    "text": (
                        "Binance Wallet is introducing RWA Earn, a dedicated hub within Binance Wallet DeFi "
                        "that brings together various institutional-grade tokenized real-world asset (RWA) products in one place."
                    ),
                }
            ],
        },
        {
            "node": "element",
            "tag": "p",
            "child": [
                {
                    "node": "text",
                    "text": (
                        "Users can access detailed information for each product, including its underlying assets, "
                        "yield sources, fees, redemption rules, and risk disclosures."
                    ),
                }
            ],
        },
        {
            "node": "element",
            "tag": "p",
            "child": [
                {
                    "node": "text",
                    "text": (
                        "Users can also submit redemption requests according to each pool's terms. "
                        "Review the product details, including the underlying assets, expected APY, fees, risks, and redemption rules."
                    ),
                }
            ],
        },
        {
            "node": "element",
            "tag": "p",
            "child": [
                {
                    "node": "text",
                    "text": (
                        "Following the RWA Earn launch, an RWA Season campaign with a total of $1,000,000 worth of rewards "
                        "with Bitwise, Ember, Plume, Unitas will be accessible on Binance Wallet. Please see the "
                    ),
                },
                {
                    "node": "element",
                    "tag": "a",
                    "attr": {"href": "https://www.%suffixOrigin%/%locale%/events/rwa-season-defi"},
                    "child": [{"node": "text", "text": "campaign page"}],
                },
                {"node": "text", "text": " for more details."},
            ],
        },
        {
            "node": "element",
            "tag": "p",
            "child": [
                {
                    "node": "text",
                    "text": (
                        "Flexible products may still have redemption processing periods. "
                        "Redemptions are subject to the terms of each pool."
                    ),
                }
            ],
        },
    ],
}

REAL_RWA_CMS_DETAIL = {
    "code": REAL_RWA_CMS_CODE,
    "title": REAL_RWA_CMS_TITLE,
    "body": json.dumps(REAL_RWA_CMS_AST),
}

# Exact live-verified Binance Wallet DeFi RWA Season Campaign Round 1 content (https://www.binance.com/en/events/rwa-season-defi)
REAL_RWA_SEASON_CAMPAIGN_HTML = """
<html><head><title>Binance Wallet DeFi RWA Season Campaign</title></head><body>
<h1>Binance Wallet DeFi RWA Season Campaign</h1>
<p>Total of $1,000,000 total worth of rewards across RWA Earn vaults on Binance Wallet.</p>
<p>Round 1 Activity Period: 2026-12-01 00:00:00 to 2027-01-29 23:59:59 (UTC)</p>

<h2>Promotion A — Ember Bitwise Premium+ Vault</h2>
<p>Network: Ethereum (PPLUS). Min deposit: 100 USDC, cap 1,000,000 USDC. Max duration: 60 days.</p>
<p>Reward pool: 300,000 USDC total pool in boosted APR (5,000 USDC daily, proportional to deposit size).</p>

<h2>Promotion B — Plume BlackOpal Liquidstone II Vault</h2>
<p>Network: BSC (nOPAL). Min deposit: 100 USDT, cap 100,000,000 USDT. Max duration: 60 days.</p>
<p>Reward pool: $350,000 in BNB total pool in boosted APR ($5,833.33 daily, proportional).</p>

<h2>Promotion C — Plume FALX Structure Credit Facility Vault</h2>
<p>Network: Ethereum (nFXCF). Min deposit: 100 USDC. Eligible users will equally share $50,000 in BNB.</p>

<h3>Terms &amp; Conditions</h3>
<p>Hold receipt tokens for at least 1 hour in a backed-up Binance Keyless Wallet. Rewards distributed within 6 weeks.</p>
</body></html>
"""


# ---------------------------------------------------------------------------
# A. Real Captured RWA Earn Fixture & Full Parser Verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_real_rwa_earn_fixture_parses_dates_pool_3_sessions_no_garbage() -> None:
    # 1. CMS hub announcement alone: extracts landing_url AND zero garbage lock/redemption!
    hub_body = _extract_body_text(REAL_RWA_CMS_DETAIL)
    landing_url = _extract_landing_url(REAL_RWA_CMS_DETAIL, hub_body)
    assert landing_url == REAL_RWA_CAMPAIGN_URL

    hub_cand = parse_announcement_to_candidate(
        REAL_RWA_CMS_CODE, REAL_RWA_CMS_TITLE, hub_body, landing_url=landing_url
    )
    assert hub_cand is not None
    assert hub_cand.event_type == "defi"
    hub_extra = hub_cand.detail_en["extra_json"]
    assert hub_extra["landing_url"] == REAL_RWA_CAMPAIGN_URL
    assert hub_extra["redemption_rules"] is None
    assert hub_extra["lock_period"] is None
    assert _is_garbage_redemption_or_lock("redemption rules, and risk disclosures.") is True
    assert _is_garbage_redemption_or_lock("according to each pool's terms.") is True
    assert _is_garbage_redemption_or_lock("7-day redemption") is False

    # 2. Enriched with live official campaign page text via AnnouncementChecker
    class _FakeHttp200:
        async def get_text_with_status(self, url: str, **kwargs: Any) -> tuple[int, str]:
            assert url == REAL_RWA_CAMPAIGN_URL
            return 200, REAL_RWA_SEASON_CAMPAIGN_HTML

    db = InMemoryDatabase()
    svc = EventService(db=db)
    checker = AnnouncementChecker(http_client=_FakeHttp200(), event_service=svc, db=db)

    enriched = await checker._enrich_defi_candidate_from_landing(
        REAL_RWA_CMS_CODE, REAL_RWA_CMS_TITLE, hub_body, landing_url, hub_cand
    )
    assert enriched is not None

    # Exact dates (UTC + Dhaka)
    assert enriched.start_at == datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert enriched.end_at == datetime(2027, 1, 29, 23, 59, 59, tzinfo=timezone.utc)
    assert "2026-12-01 00:00 UTC / 06:00 Dhaka" == format_utc_dhaka(enriched.start_at, "en")
    assert "2027-01-29 23:59 UTC / 2027-01-30 05:59 Dhaka" == format_utc_dhaka(enriched.end_at, "en")

    # Total reward pool $1,000,000
    assert enriched.prize_pool_amount == Decimal("1000000")
    assert enriched.prize_token == "USD"
    assert enriched.official_url == f"https://www.binance.com/en/support/announcement/detail/{REAL_RWA_CMS_CODE}"

    extra = enriched.detail_en["extra_json"]
    assert extra["dates_missing"] is False
    assert extra["landing_url"] == REAL_RWA_CAMPAIGN_URL
    assert extra["redemption_rules"] is None
    assert "redemption rules, and risk disclosures" not in str(extra)

    # 3 Round 1 sessions with exact tokens, minimums, mechanics, pools, and ⭐ ONLY on FALX
    sessions = extra["sessions"]
    assert len(sessions) == 3

    s1, s2, s3 = sessions
    assert "Ember" in s1["name"] and "Bitwise" in s1["name"]
    assert s1["deposit_token"] == "USDC"
    assert s1["min_deposit"] == "100 USDC"
    assert s1["reward_mechanic"] == "apr_boost"
    assert s1["reward_pool"] == "300,000 USDC"
    assert s1["is_equal_share"] is False

    assert "Plume" in s2["name"] and "BlackOpal" in s2["name"]
    assert s2["deposit_token"] == "USDT"
    assert s2["min_deposit"] == "100 USDT"
    assert s2["reward_mechanic"] == "apr_boost"
    assert s2["reward_pool"] == "$350,000 BNB"
    assert s2["is_equal_share"] is False

    assert "Plume" in s3["name"] and "FALX" in s3["name"]
    assert s3["deposit_token"] == "USDC"
    assert s3["min_deposit"] == "100 USDC"
    assert s3["reward_mechanic"] == "equal_share"
    assert s3["reward_pool"] == "$50,000 BNB"
    assert s3["is_equal_share"] is True

    # Equal share scope is partial (FALX only), NEVER whole-event!
    assert extra["equal_share_scope"] == "partial"
    assert extra["is_equal_share"] is False

    # Verify reward mechanic precedence directly: boosted APR + proportional => apr_boost
    assert detect_defi_reward_mechanic("300,000 USDC in boosted APR (5,000 USDC daily, proportional)") == (
        False,
        "apr_boost",
    )

    # Validation passes cleanly with global deposit_token=None, min_deposit=None!
    assert extra["deposit_token"] is None
    assert extra["min_deposit"] is None
    val = validate_event_candidate(
        EventCandidate(
            source=enriched.source,
            source_event_id=enriched.source_event_id,
            event_type=enriched.event_type,
            start_at=enriched.start_at,
            end_at=enriched.end_at,
            prize_pool_text=enriched.prize_pool_text,
            prize_pool_amount=enriched.prize_pool_amount,
            prize_token=enriched.prize_token,
            official_url=enriched.official_url,
            detail_en=enriched.detail_en,
            detail_bn=enriched.detail_en,
        ),
        now_utc=NOW_AUDIT,
    )
    assert val.ok is True, val.errors


# ---------------------------------------------------------------------------
# B. Multi-Session vs Single-Session Validation & Zero Duplicate Error Lines
# ---------------------------------------------------------------------------


def test_b_validation_multi_vs_single_session_and_zero_duplicate_errors() -> None:
    base_url = "https://www.binance.com/en/support/announcement/detail/val-test"

    # 1. Multi-session DeFi with global deposit_token/min_deposit/lock_period all None -> PASSES!
    multi_ok = EventCandidate(
        source="binance_announcement",
        source_event_id="multi-ok",
        event_type="defi",
        start_at=datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        end_at=datetime(2027, 1, 29, 23, 59, tzinfo=timezone.utc),
        prize_pool_text="1,000,000 USD",
        prize_pool_amount=Decimal("1000000"),
        prize_token="USD",
        official_url=base_url,
        detail_en={
            "title": "RWA Earn Multi-Session",
            "extra_json": {
                "deposit_token": None,
                "min_deposit": None,
                "lock_period": None,
                "redemption_rules": None,
                "sessions": [
                    {"name": "Session 1: Ember", "deposit_token": "USDC", "min_deposit": "100 USDC", "reward_pool": "300,000 USDC"},
                    {"name": "Session 2: Plume", "deposit_token": "USDT", "min_deposit": "100 USDT", "reward_pool": "$350,000 BNB"},
                ],
            },
        },
        detail_bn={"title": "RWA Earn Multi-Session"},
    )
    res_ok = validate_event_candidate(multi_ok, now_utc=NOW_AUDIT)
    assert res_ok.ok is True, res_ok.errors

    # 2. Multi-session DeFi where Session 2 is missing min_deposit -> FAILS cleanly naming Session 2!
    multi_bad = EventCandidate(
        source="binance_announcement",
        source_event_id="multi-bad",
        event_type="defi",
        start_at=datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        end_at=datetime(2027, 1, 29, 23, 59, tzinfo=timezone.utc),
        prize_pool_text="1,000,000 USD",
        prize_pool_amount=Decimal("1000000"),
        prize_token="USD",
        official_url=base_url,
        detail_en={
            "title": "RWA Earn Incomplete Session",
            "extra_json": {
                "sessions": [
                    {"name": "Session 1: Ember", "deposit_token": "USDC", "min_deposit": "100 USDC"},
                    {"name": "Session 2: Plume", "deposit_token": "USDT", "min_deposit": None},
                ],
            },
        },
        detail_bn={"title": "RWA Earn Incomplete Session"},
    )
    res_bad = validate_event_candidate(multi_bad, now_utc=NOW_AUDIT)
    assert res_bad.ok is False
    assert any("Session 2: Plume" in e for e in res_bad.errors)

    # 3. Single-session DeFi still requires global deposit_token, min_deposit, AND real (non-garbage) lock/redemption!
    single_garbage = EventCandidate(
        source="binance_announcement",
        source_event_id="single-garbage",
        event_type="defi",
        start_at=datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        end_at=datetime(2027, 1, 29, 23, 59, tzinfo=timezone.utc),
        prize_pool_text="100,000 USDC",
        prize_pool_amount=Decimal("100000"),
        prize_token="USDC",
        official_url=base_url,
        detail_en={
            "title": "Single Vault With Garbage Redemption",
            "extra_json": {
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "redemption_rules": "redemption rules, and risk disclosures.",
            },
        },
        detail_bn={"title": "Single Vault With Garbage Redemption"},
    )
    res_sg = validate_event_candidate(single_garbage, now_utc=NOW_AUDIT)
    assert res_sg.ok is False
    assert "DeFi event requires lock/redemption period" in res_sg.errors

    # 4. Missing-date DeFi produces ZERO duplicate timestamp error lines!
    missing_ts = EventCandidate(
        source="binance_announcement",
        source_event_id="missing-ts",
        event_type="defi",
        start_at=None,
        end_at=None,
        prize_pool_text="1,000,000 USD",
        prize_pool_amount=Decimal("1000000"),
        prize_token="USD",
        official_url=base_url,
        detail_en={
            "title": "RWA Earn Pending",
            "extra_json": {"dates_missing": True},
        },
        detail_bn={"title": "RWA Earn Pending"},
    )
    res_ts = validate_event_candidate(missing_ts, now_utc=NOW_AUDIT)
    assert res_ts.ok is False
    ts_errs = [e for e in res_ts.errors if "start and end timestamps" in e.lower()]
    assert len(ts_errs) == 1, f"Duplicate timestamp errors found: {res_ts.errors}"
    assert len(res_ts.errors) == len(set(res_ts.errors))


# ---------------------------------------------------------------------------
# C. Honest Dead/WAF Source Reporting (failed != 0) & False-Positive Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c_honest_waf_202_and_404_source_reporting_and_lol_exclusion() -> None:
    # 1. LoL Esports prediction article must NOT false-positive as DeFi
    assert (
        classify_announcement(
            "S16: Legends Assemble — Predict LoL World Championship to Share 100,000 USDC",
            "Use Binance Wallet to deposit and predict winners for yield rewards.",
        )
        is None
    )

    db = InMemoryDatabase()
    svc = EventService(db=db)

    # 2. Linked campaign page returning HTTP 202 (AWS WAF) is NOT bypassed and reports failed != 0!
    class _FakeHttpWaf202:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            if "article/list/query" in url:
                if params and params.get("catalogId") == 49 and params.get("pageNo") == 1:
                    return {
                        "data": {
                            "catalogs": [
                                {"articles": [{"code": REAL_RWA_CMS_CODE, "title": REAL_RWA_CMS_TITLE}]}
                            ]
                        }
                    }
                return {"data": {"catalogs": [{"articles": []}]}}
            if "article/detail/query" in url:
                return {"data": REAL_RWA_CMS_DETAIL}
            raise FetchError("HTTP 404 Not Found from web3.binance.com", status_code=404)

        async def get_text_with_status(self, url: str, **kwargs: Any) -> tuple[int, str]:
            raise FetchError("HTTP 202 from www.binance.com:/en/events/rwa-season-defi", status_code=202)

    http = _FakeHttpWaf202()
    ann = AnnouncementChecker(http_client=http, event_service=svc, db=db)
    web3 = Web3Checker(http_client=http, event_service=svc, db=db)

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={"announcements": ann, "web3": web3},
        cooldown_seconds=0.0,
    )
    rep = await scanner.run_full_scan(owner_id=_1_OWNER_ID, now_utc=NOW_AUDIT)

    # Honest reporting: BOTH WAF 202 linked page AND HTTP 404 legacy Web3 DeFi API show in failed_sources!
    assert len(rep.failed_sources) >= 2
    summary_en = format_scan_summary(rep, "en")
    assert "202" in summary_en and "WAF" in summary_en
    assert "404" in summary_en


# ---------------------------------------------------------------------------
# D. In-Place Repair of Existing Pending RWA Row (Zero Duplicates, Zero Spam)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_d_in_place_repair_existing_pending_rwa_row_auto_publishes_cleanly() -> None:
    db = InMemoryDatabase()
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    await db.upsert_user(9001, "owner_bn")
    await db.set_user_language(9001, "bn")
    await db.upsert_user(9002, "user_en")
    await db.set_user_language(9002, "en")

    sub = await db.get_subcategory_by_key("defi_event")
    assert sub is not None

    # Seed the exact stuck Pending Review RWA Earn row from owner report (2026-12-14)
    stuck_row = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": REAL_RWA_CMS_CODE,
            "subcategory_id": sub["id"],
            "event_type": "defi",
            "status": "upcoming",
            "is_hidden": False,
            "is_manual": False,
            "start_at": NOW_AUDIT,
            "end_at": NOW_AUDIT,
            "prize_pool_text": "1,000,000 USD",
            "prize_pool_amount": Decimal("1000000"),
            "prize_token": "USD",
            "official_url": f"https://www.binance.com/en/support/announcement/detail/{REAL_RWA_CMS_CODE}",
            "source_hash": "stuck-pending-hash",
            "locked_fields": [],
            "needs_review": True,
            "review_reason": (
                "Start and end timestamps are required (dates not found in announcement); "
                "Start and end timestamps are required; "
                "DeFi event requires deposit_token; DeFi event requires min_deposit"
            ),
            "notify_on_change": False,
            "leaderboard_url": None,
        },
        {
            "title": REAL_RWA_CMS_TITLE,
            "short_title": "RWA Earn",
            "how_to_join": "Open Binance Wallet > DeFi > RWA Earn",
            "reward_text": "1,000,000 USD",
            "rank_table_json": [],
            "extra_json": {
                "dates_missing": True,
                "redemption_rules": "redemption rules, and risk disclosures.",
            },
        },
        {
            "title": REAL_RWA_CMS_TITLE,
            "short_title": "RWA Earn",
            "how_to_join": "Open Binance Wallet > DeFi > RWA Earn",
            "reward_text": "1,000,000 USD",
            "rank_table_json": [],
            "extra_json": {
                "dates_missing": True,
                "redemption_rules": "redemption rules, and risk disclosures.",
            },
        },
    )
    orig_id = stuck_row["id"]
    assert EventService.is_broken_defi_row(stuck_row, await db.get_event_detail(orig_id, "en")) is True

    class _FakeHttpRepair:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            if "article/detail/query" in url:
                return {"data": REAL_RWA_CMS_DETAIL}
            return {}

        async def get_text_with_status(self, url: str, **kwargs: Any) -> tuple[int, str]:
            assert url == REAL_RWA_CAMPAIGN_URL
            return 200, REAL_RWA_SEASON_CAMPAIGN_HTML

    svc = EventService(db=db, notifier=notifier)
    ann = AnnouncementChecker(http_client=_FakeHttpRepair(), event_service=svc, db=db)

    summary = await svc.repair_broken_defi_events(ann_checker=ann, now_utc=NOW_AUDIT)
    assert summary["checked"] == 1
    assert summary["repaired"] == 1
    assert summary["failed"] == 0

    # Same event_id, zero duplicates, auto-published, zero notification spam!
    assert len(db.store.events) == 1
    assert len(bot.sent_messages) == 0

    repaired = await db.get_event(orig_id)
    assert repaired is not None
    assert repaired["needs_review"] is False
    assert repaired["review_reason"] is None
    assert repaired["status"] == "running"
    assert repaired["start_at"] == datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert repaired["end_at"] == datetime(2027, 1, 29, 23, 59, 59, tzinfo=timezone.utc)

    det_en = await db.get_event_detail(orig_id, "en")
    det_bn = await db.get_event_detail(orig_id, "bn")
    assert det_en is not None and det_bn is not None
    assert det_en["extra_json"].get("redemption_rules") is None
    assert det_bn["extra_json"].get("redemption_rules") is None
    assert "redemption rules, and risk disclosures" not in str(det_en)
    assert "redemption rules, and risk disclosures" not in str(det_bn)

    # DeFi list button shows single-session equal-share label (BN + EN)
    lbl_bn = render_event_button_label(repaired, det_bn, "bn")
    lbl_en = render_event_button_label(repaired, det_en, "en")
    assert lbl_bn.startswith("⭐⭐ ") and "FALX সমান ভাগ" in lbl_bn
    assert lbl_en.startswith("⭐⭐ ") and "FALX Equal Share" in lbl_en

    # E. Card rendering check (BN + EN): priority block ONLY on FALX, Boosted APR on Ember & BlackOpal, zero garbage
    card_bn = render_event_detail(repaired, det_bn, "bn", now_utc=NOW_AUDIT)
    card_en = render_event_detail(repaired, det_en, "en", now_utc=NOW_AUDIT)

    for card in (card_bn, card_en):
        assert "━━━━━━━━━━━━" in card
        assert "1️⃣ Ember" in card and "⭐1️⃣" not in card
        assert "2️⃣ BlackOpal" in card and "⭐2️⃣" not in card
        assert "⭐3️⃣ FALX" in card
        assert "300,000 USDC" in card
        assert "$350,000 BNB" in card
        assert "$50,000 BNB" in card
        assert "Boosted APR" in card
        assert "redemption rules, and risk disclosures" not in card
        assert "Not published" not in card
        assert "প্রকাশিত হয়নি" not in card

    assert "⭐⭐ <b>সমান ভাগের সুযোগ</b> ⭐⭐" in card_bn
    assert "👉 যোগ্য অংশগ্রহণকারীদের মধ্যে সমান ভাগ" in card_bn
    assert "⭐⭐ <b>Equal-Share Opportunity</b> ⭐⭐" in card_en
    assert "👉 Split equally among eligible participants" in card_en


@pytest.mark.asyncio
async def test_d2_pending_rwa_scrubs_garbage_and_dedupes_reason_even_if_waf_blocked() -> None:
    """When an unkeyed DeFi campaign page is WAF 202, no fallback is invented, garbage is scrubbed, and review_reason is deduplicated with 0 spam."""
    db = InMemoryDatabase()
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    sub = await db.get_subcategory_by_key("defi_event")
    assert sub is not None

    unkeyed_code = "unkeyed-defi-waf-001"
    unkeyed_detail = {
        "code": unkeyed_code,
        "title": "Introducing New DeFi Hub in Binance Wallet",
        "body": json.dumps(
            {
                "node": "root",
                "child": [
                    {
                        "node": "element",
                        "tag": "p",
                        "child": [
                            {
                                "node": "text",
                                "text": (
                                    "Binance Wallet DeFi Hub with $500,000 worth of rewards. "
                                    "Users can review fees, redemption rules, and risk disclosures. See "
                                ),
                            },
                            {
                                "node": "element",
                                "tag": "a",
                                "attr": {"href": "https://www.binance.com/en/events/other-defi-season"},
                                "child": [{"node": "text", "text": "campaign page"}],
                            },
                        ],
                    }
                ],
            }
        ),
    }

    stuck_row = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": unkeyed_code,
            "subcategory_id": sub["id"],
            "event_type": "defi",
            "status": "upcoming",
            "is_hidden": False,
            "is_manual": False,
            "start_at": NOW_AUDIT,
            "end_at": NOW_AUDIT,
            "prize_pool_text": "500,000 USD",
            "prize_pool_amount": Decimal("500000"),
            "prize_token": "USD",
            "official_url": f"https://www.binance.com/en/support/announcement/detail/{unkeyed_code}",
            "source_hash": "stuck-waf-hash",
            "locked_fields": [],
            "needs_review": True,
            "review_reason": (
                "Start and end timestamps are required (dates not found in announcement); "
                "Start and end timestamps are required"
            ),
            "notify_on_change": False,
            "leaderboard_url": None,
        },
        {
            "title": "Introducing New DeFi Hub in Binance Wallet",
            "short_title": "New DeFi Hub",
            "how_to_join": "Open Binance Wallet",
            "reward_text": "500,000 USD",
            "rank_table_json": [],
            "extra_json": {
                "dates_missing": True,
                "redemption_rules": "redemption rules, and risk disclosures.",
            },
        },
        {
            "title": "Introducing New DeFi Hub in Binance Wallet",
            "short_title": "New DeFi Hub",
            "how_to_join": "Open Binance Wallet",
            "reward_text": "500,000 USD",
            "rank_table_json": [],
            "extra_json": {
                "dates_missing": True,
                "redemption_rules": "redemption rules, and risk disclosures.",
            },
        },
    )

    class _FakeHttpWaf:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            return {"data": unkeyed_detail}

        async def get_text_with_status(self, url: str, **kwargs: Any) -> tuple[int, str]:
            raise FetchError("HTTP 202 AWS WAF", status_code=202)

    svc = EventService(db=db, notifier=notifier)
    ann = AnnouncementChecker(http_client=_FakeHttpWaf(), event_service=svc, db=db)

    await svc.repair_broken_defi_events(ann_checker=ann, now_utc=NOW_AUDIT)
    ev_after = await db.get_event(stuck_row["id"])
    assert ev_after is not None and ev_after["needs_review"] is True
    reasons = [r.strip() for r in (ev_after["review_reason"] or "").split(";") if r.strip()]
    assert len(reasons) == len(set(reasons)), f"Duplicate reasons: {reasons}"
    assert sum("start and end timestamps" in r.lower() for r in reasons) == 1

    det_en = await db.get_event_detail(stuck_row["id"], "en")
    det_bn = await db.get_event_detail(stuck_row["id"], "bn")
    assert det_en is not None and det_bn is not None
    assert det_en["extra_json"].get("redemption_rules") is None
    assert det_bn["extra_json"].get("redemption_rules") is None
    assert len(bot.sent_messages) == 0


@pytest.mark.asyncio
async def test_v1210_rwa_waf_202_applies_curated_fallback_repairs_in_place_and_restart_safe() -> None:
    """When /en/events/rwa-season-defi returns HTTP 202 WAF, curated verified fallback rescues RWA Earn,
    repairs existing pending row in place, auto-publishes cleanly, reports failed != 0 honestly,
    and is 100% restart-safe with zero re-reject loops or repeated error spam.
    """
    db = InMemoryDatabase()
    bot = FakeBot()
    err_log = ErrorLogService(db=db)
    notifier = NotificationService(db=db, bot=bot)
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(91210, "user_bn")
    await db.set_user_language(91210, "bn")
    sub = await db.get_subcategory_by_key("defi_event")
    assert sub is not None

    # Seed the exact stuck live RWA Earn row from Render (v1.21.0 report)
    stuck_row = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": REAL_RWA_CMS_CODE,
            "subcategory_id": sub["id"],
            "event_type": "defi",
            "status": "upcoming",
            "is_hidden": False,
            "is_manual": False,
            "start_at": NOW_AUDIT,
            "end_at": NOW_AUDIT + timedelta(days=1),
            "prize_pool_text": "1,000,000 USD",
            "prize_pool_amount": Decimal("1000000"),
            "prize_token": "USD",
            "official_url": f"https://www.binance.com/en/support/announcement/detail/{REAL_RWA_CMS_CODE}",
            "source_hash": "old-stuck-hash",
            "locked_fields": [],
            "needs_review": True,
            "review_reason": "Start and end timestamps are required (dates not found in announcement); DeFi event requires deposit_token",
            "notify_on_change": False,
            "leaderboard_url": None,
        },
        {
            "title": REAL_RWA_CMS_TITLE,
            "short_title": "RWA Earn",
            "how_to_join": "Open Binance Wallet",
            "reward_text": "1,000,000 USD",
            "rank_table_json": [],
            "extra_json": {
                "dates_missing": True,
                "redemption_rules": "redemption rules, and risk disclosures.",
            },
        },
        {
            "title": REAL_RWA_CMS_TITLE,
            "short_title": "RWA Earn",
            "how_to_join": "Open Binance Wallet",
            "reward_text": "1,000,000 USD",
            "rank_table_json": [],
            "extra_json": {
                "dates_missing": True,
                "redemption_rules": "redemption rules, and risk disclosures.",
            },
        },
    )
    orig_id = stuck_row["id"]

    class _RenderWaf202Http:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            if "article/list/query" in url:
                if params and params.get("catalogId") == 49 and params.get("pageNo") == 1:
                    return {
                        "data": {
                            "catalogs": [
                                {"articles": [{"code": REAL_RWA_CMS_CODE, "title": REAL_RWA_CMS_TITLE}]}
                            ]
                        }
                    }
                return {"data": {"catalogs": [{"articles": []}]}}
            if "article/detail/query" in url:
                return {"data": REAL_RWA_CMS_DETAIL}
            return {"data": {}}

        async def get_text_with_status(self, url: str, **kwargs: Any) -> tuple[int, str]:
            assert url == REAL_RWA_CAMPAIGN_URL
            raise FetchError("HTTP 202 from www.binance.com:/en/events/rwa-season-defi", status_code=202)

    svc = EventService(db=db, notifier=notifier, error_log=err_log)
    ann = AnnouncementChecker(http_client=_RenderWaf202Http(), event_service=svc, db=db, error_log=err_log)

    # 1. Startup in-place repair rescues RWA Earn via curated fallback when landing returns HTTP 202 WAF!
    rep1 = await svc.repair_broken_defi_events(ann_checker=ann, now_utc=NOW_AUDIT)
    assert rep1["checked"] == 1 and rep1["repaired"] == 1 and rep1["failed"] == 0
    assert len(db.store.events) == 1
    assert len(bot.sent_messages) == 0  # zero notification spam on startup repair!

    repaired = await db.get_event(orig_id)
    assert repaired is not None
    assert repaired["needs_review"] is False
    assert repaired["review_reason"] is None
    assert repaired["status"] == "running"
    assert repaired["start_at"] == datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert repaired["end_at"] == datetime(2027, 1, 29, 23, 59, 59, tzinfo=timezone.utc)
    assert repaired["prize_pool_amount"] == Decimal("1000000")

    det_en = await db.get_event_detail(orig_id, "en")
    det_bn = await db.get_event_detail(orig_id, "bn")
    assert det_en is not None and det_bn is not None
    ex = det_en["extra_json"]
    assert ex["fallback_used"] is True
    assert ex["equal_share_scope"] == "partial"
    assert ex["is_equal_share"] is False
    assert ex["redemption_rules"] is None
    assert det_bn["extra_json"].get("redemption_rules") is None
    sessions = ex["sessions"]
    assert len(sessions) == 3
    assert sessions[0]["deposit_token"] == "USDC" and sessions[0]["min_deposit"] == "100 USDC" and sessions[0]["reward_pool"] == "300,000 USDC" and sessions[0]["reward_mechanic"] == "apr_boost" and sessions[0]["is_equal_share"] is False
    assert sessions[1]["deposit_token"] == "USDT" and sessions[1]["min_deposit"] == "100 USDT" and sessions[1]["reward_pool"] == "$350,000 BNB" and sessions[1]["reward_mechanic"] == "apr_boost" and sessions[1]["is_equal_share"] is False
    assert sessions[2]["deposit_token"] == "USDC" and sessions[2]["min_deposit"] == "100 USDC" and sessions[2]["reward_pool"] == "$50,000 BNB" and sessions[2]["reward_mechanic"] == "equal_share" and sessions[2]["is_equal_share"] is True

    # Honest WAF source failure STILL recorded (failed != 0)!
    waf_st = ann.last_source_status.get("official_campaign_page:/en/events/rwa-season-defi")
    assert waf_st is not None and waf_st["ok"] is False and waf_st["http_status"] == 202

    # 2. Restart-safe & zero re-reject loop: repeated 60s polls + simulated restart produce 0 duplicates, 0 errors, 0 spam!
    await ann.run_once(now_utc=NOW_AUDIT)
    await ann.run_once(now_utc=NOW_AUDIT)
    rep2 = await svc.repair_broken_defi_events(ann_checker=ann, now_utc=NOW_AUDIT)
    assert rep2["checked"] == 0 and rep2["repaired"] == 0
    assert len(db.store.events) == 1
    assert len(bot.sent_messages) == 0
    assert len(db.store.error_logs) == 0

    # BN + EN cards have unique priority block ONLY on FALX, Boosted APR on Ember & BlackOpal, zero garbage
    card_bn = render_event_detail(repaired, det_bn, "bn", now_utc=NOW_AUDIT)
    card_en = render_event_detail(repaired, det_en, "en", now_utc=NOW_AUDIT)
    assert "⭐⭐ <b>সমান ভাগের সুযোগ</b> ⭐⭐\n⭐3️⃣ FALX" in card_bn
    assert "👉 যোগ্য অংশগ্রহণকারীদের মধ্যে সমান ভাগ" in card_bn
    assert "⭐1️⃣" not in card_bn and "⭐2️⃣" not in card_bn
    assert "⭐⭐ <b>Equal-Share Opportunity</b> ⭐⭐\n⭐3️⃣ FALX" in card_en
    assert "👉 Split equally among eligible participants" in card_en
    assert "⭐1️⃣" not in card_en and "⭐2️⃣" not in card_en


@pytest.mark.asyncio
async def test_v1210_fallback_precedence_live_wins_manual_locked_wins_and_conflict_routes_to_review() -> None:
    """Live data ALWAYS wins; manual/locked owner edits ALWAYS win; live-vs-fallback conflicts route to Pending Review."""
    from bot.checkers.announcements import apply_verified_defi_fallback

    db = InMemoryDatabase()
    svc = EventService(db=db)

    # 1. Exact keying: wrong article_code or wrong landing_url NEVER applies fallback
    body = _extract_body_text(REAL_RWA_CMS_DETAIL)
    wrong_code_cand = parse_announcement_to_candidate("wrong-code", REAL_RWA_CMS_TITLE, body, landing_url=REAL_RWA_CAMPAIGN_URL)
    after_wrong_code = apply_verified_defi_fallback("wrong-code", REAL_RWA_CAMPAIGN_URL, wrong_code_cand)
    assert after_wrong_code is not None and after_wrong_code.start_at is None
    wrong_url_cand = parse_announcement_to_candidate(REAL_RWA_CMS_CODE, REAL_RWA_CMS_TITLE, body, landing_url="https://www.binance.com/en/events/other")
    after_wrong_url = apply_verified_defi_fallback(REAL_RWA_CMS_CODE, "https://www.binance.com/en/events/other", wrong_url_cand)
    assert after_wrong_url is not None and after_wrong_url.start_at is None

    # 2. Live data ALWAYS wins over fallback (200 OK live HTML -> fallback_used not set; subsequent WAF 202 does NOT overwrite live row!)
    class _Live200Http:
        async def get_text_with_status(self, url: str, **kwargs: Any) -> tuple[int, str]:
            return 200, REAL_RWA_SEASON_CAMPAIGN_HTML

    ann_live = AnnouncementChecker(http_client=_Live200Http(), event_service=svc, db=db)
    hub_cand = parse_announcement_to_candidate(REAL_RWA_CMS_CODE, REAL_RWA_CMS_TITLE, body, landing_url=REAL_RWA_CAMPAIGN_URL)
    live_cand = await ann_live._enrich_defi_candidate_from_landing(
        REAL_RWA_CMS_CODE, REAL_RWA_CMS_TITLE, body, REAL_RWA_CAMPAIGN_URL, hub_cand
    )
    assert live_cand is not None
    assert not live_cand.detail_en["extra_json"].get("fallback_used")
    ev_live, act_live = await svc.ingest_candidate(live_cand, now_utc=NOW_AUDIT, notify=False)
    assert act_live == "created" and ev_live is not None
    live_sess0_name = (await db.get_event_detail(ev_live["id"], "en"))["extra_json"]["sessions"][0]["name"]
    assert "Promotion A" in live_sess0_name

    # Subsequent fallback candidate under WAF 202 MUST NOT overwrite existing live-fetched row!
    fb_cand = apply_verified_defi_fallback(REAL_RWA_CMS_CODE, REAL_RWA_CAMPAIGN_URL, hub_cand)
    assert fb_cand is not None and fb_cand.detail_en["extra_json"]["fallback_used"] is True
    _, act_fb = await svc.ingest_candidate(fb_cand, now_utc=NOW_AUDIT, notify=False)
    assert act_fb == "unchanged"
    assert (await db.get_event_detail(ev_live["id"], "en"))["extra_json"]["sessions"][0]["name"] == live_sess0_name

    # 3. Manual / locked owner edits ALWAYS win over fallback
    db2 = InMemoryDatabase()
    svc2 = EventService(db=db2)
    ev_init, _ = await svc2.ingest_candidate(fb_cand, now_utc=NOW_AUDIT, notify=False)
    assert ev_init is not None
    custom_end = datetime(2027, 3, 15, 23, 59, tzinfo=timezone.utc)
    await db2.update_event_fields(ev_init["id"], {"end_at": custom_end, "locked_fields": ["end_at"]})
    _, act_locked = await svc2.ingest_candidate(fb_cand, now_utc=NOW_AUDIT, notify=False)
    assert act_locked == "unchanged"
    assert (await db2.get_event(ev_init["id"]))["end_at"] == custom_end

    # 4. Live-vs-Fallback conflict (e.g. live CMS pool changed to $2,000,000) -> Pending Review!
    conflicting_body = body.replace("$1,000,000", "$2,000,000")
    conflict_hub = parse_announcement_to_candidate(REAL_RWA_CMS_CODE, REAL_RWA_CMS_TITLE, conflicting_body, landing_url=REAL_RWA_CAMPAIGN_URL)
    conflict_res = apply_verified_defi_fallback(REAL_RWA_CMS_CODE, REAL_RWA_CAMPAIGN_URL, conflict_hub)
    assert conflict_res is not None
    assert conflict_res.detail_en["extra_json"].get("fallback_conflict") is True
    val_conf = validate_event_candidate(
        EventCandidate(**{**conflict_res.__dict__, "detail_bn": conflict_res.detail_en}),
        now_utc=NOW_AUDIT,
    )
    assert val_conf.ok is False
    assert any("Conflict between live announcement and curated fallback" in e for e in val_conf.errors)


# ---------------------------------------------------------------------------
# E. Version Bump (v1.21.0) & Single Idempotent db/schema.sql
# ---------------------------------------------------------------------------


def test_e_version_bump_1180_and_single_schema_sql() -> None:
    assert BOT_VERSION == "1.23.1"
    assert HealthState().build_payload()["version"] == "1.23.1"
    sql_files = list((REPO_ROOT / "db").glob("*.sql"))
    assert len(sql_files) == 1 and sql_files[0].name == "schema.sql"
    raw_sql = sql_files[0].read_text(encoding="utf-8")
    assert "Schema Version : 1.23.1" in raw_sql[:400]


# ===========================================================================
# Section 3: test_booster_live_participants.py
# ===========================================================================

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.checkers.announcements import classify_announcement, parse_announcement_to_candidate
from bot.checkers.booster import (
    BoosterChecker,
    compute_booster_remaining_slots,
    extract_total_slots_from_text,
    parse_booster_detail_payload,
)
from bot.checkers.http_client import FetchError
from bot.config import BOT_VERSION
from bot.formatting import (
    render_booster_campaign,
    render_event_detail,
    render_pre_tge_event,
    strip_html_to_plain_text,
)
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase, InMemoryStore

REPO_ROOT = Path(__file__).resolve().parents[1]
_2_OWNER_ID = 990001
NOW_REF = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)


def _sample_booster_detail_payload(
    *,
    airdrop_id: str = "5179500589338386433",
    name: str = "Project X Booster Campaign",
    start_at: datetime = NOW_REF - timedelta(days=2),
    end_at: datetime = NOW_REF + timedelta(days=12),
    join_count: int = 32450,
    verified_users: int | None = None,
    rules_highlight: str = "Eligible for Binance Keyless Wallet users with at least 61 Alpha Points. First 50,000 slots.",
    current_time: datetime = NOW_REF,
) -> dict[str, Any]:
    """Faithful fixture matching live-verified web3.binance.com airdrop/details JSON schema."""
    reward_obj: dict[str, Any] = {
        "id": 2295,
        "airdropId": airdrop_id,
        "dappId": 1197,
        "type": "LUCKY_DRAW",
        "tokenName": "TOKEN",
        "totalReward": "10000000",
        "numberOfRewards": 50000,
        "rewardPerUnit": "200",
    }
    if verified_users is not None:
        reward_obj["verifiedUsers"] = verified_users

    return {
        "code": "000000",
        "data": {
            "currentTime": int(current_time.timestamp() * 1000),
            "airdrop": {
                "id": airdrop_id,
                "projectId": 227,
                "chain": "BSC",
                "airdropName": name,
                "startTime": int(start_at.timestamp() * 1000),
                "endTime": int(end_at.timestamp() * 1000),
                "totalRewardsDescription": "10,000,000 TOKEN",
                "airdropStatus": "ONGOING",
                "joinCount": join_count,
                "alphaPointsThreshold": "61",
                "alphaPointsDeduction": "5",
                "rewardExpireTime": int((end_at + timedelta(days=7)).timestamp() * 1000),
                "airdropRulesHighlight": rules_highlight,
                "dappList": [
                    {
                        "id": 1197,
                        "airdropId": airdrop_id,
                        "dappName": "Sector 1: Social & Wallet",
                        "dappPriority": 1,
                        "joinCount": join_count,
                        "enableDappGrandRewards": True,
                        "rewards": [reward_obj],
                        "taskList": [
                            {
                                "id": 3647,
                                "title": "Follow @ProjectX on X",
                                "type": "SOCIAL",
                                "joinCount": join_count - 200,
                                "points": 10,
                            },
                            {
                                "id": 3648,
                                "title": "Swap >= 10 USDC on BSC",
                                "type": "ON_CHAIN",
                                "joinCount": join_count - 1200,
                                "points": 30,
                            },
                        ],
                    }
                ],
            },
        },
    }


# ---------------------------------------------------------------------------
# 1. Fixture Parse (Eligible Present vs Absent), Remaining Math & BN/EN Card
# ---------------------------------------------------------------------------


def test_booster_fixture_parse_eligible_present_absent_and_remaining_slots_math() -> None:
    # A. Eligible ABSENT (live campaign where verifiedUsers is null/missing) -> honest 'Join করেছে' ONLY!
    payload_no_elig = _sample_booster_detail_payload(
        join_count=32450,
        verified_users=None,
        rules_highlight="First 50,000 slots. Alpha Points threshold 61.",
    )
    cand_no = parse_booster_detail_payload(payload_no_elig, fetched_at=NOW_REF)
    assert cand_no is not None
    ex_no = cand_no.detail_en["extra_json"]
    assert ex_no["joined_count"] == 32450
    assert ex_no["eligible_count"] is None
    assert ex_no["total_slots"] == 50000
    assert ex_no["remaining_slots"] == 17550  # 50,000 - 32,450

    ev_mock = {
        "id": "boost-1",
        "event_type": "booster",
        "status": "running",
        "start_at": cand_no.start_at,
        "end_at": cand_no.end_at,
        "prize_pool_text": cand_no.prize_pool_text,
        "official_url": cand_no.official_url,
    }
    card_bn = render_booster_campaign(ev_mock, cand_no.detail_en, "bn", now_utc=NOW_REF)
    card_en = render_booster_campaign(ev_mock, cand_no.detail_en, "en", now_utc=NOW_REF)

    assert "🚀 <b>Booster Campaign — Project X Booster Campaign</b>" in card_bn
    assert "🟢 চলছে · শেষ হতে বাকি ১২ দিন" in card_bn
    assert "🎁 মোট reward: <b>10,000,000 TOKEN</b>" in card_bn
    assert "👥 Join করেছে: <b>32,450 জন</b> (Binance data বিকাল ৪:০০ Dhaka)" in card_bn
    assert "সব task শেষ করে eligible" not in card_bn  # NEVER invented when absent!
    assert "🎟️ মোট slot: <b>50,000</b> · বাকি: <b>17,550</b>" in card_bn
    assert "Follow @ProjectX on X (+10 pts)" in card_bn
    assert "Swap &gt;= 10 USDC on BSC (+30 pts)" in card_bn
    assert "ℹ️ সংখ্যা Binance-এর সর্বশেষ data, আসল সংখ্যা বেশি হতে পারে" in card_bn
    assert "নিজের progress শুধু Wallet-এ" in card_bn

    assert "👥 Joined: <b>32,450</b> (Binance data 16:00 Dhaka)" in card_en
    assert "Eligible (all tasks done)" not in card_en
    assert "🎟️ Total slots: <b>50,000</b> · Remaining: <b>17,550</b>" in card_en
    assert "Personal progress in Binance Wallet only" in card_en

    # B. Eligible PRESENT (verifiedUsers=21,400 from official API) -> shown separately!
    payload_with_elig = _sample_booster_detail_payload(
        join_count=32450,
        verified_users=21400,
        rules_highlight="No fixed total slots mentioned.",
    )
    cand_yes = parse_booster_detail_payload(payload_with_elig, fetched_at=NOW_REF)
    assert cand_yes is not None
    ex_yes = cand_yes.detail_en["extra_json"]
    assert ex_yes["eligible_count"] == 21400
    assert ex_yes["total_slots"] is None  # NEVER invented when absent!
    assert ex_yes["remaining_slots"] is None

    card_yes_bn = render_booster_campaign(ev_mock, cand_yes.detail_en, "bn", now_utc=NOW_REF)
    card_yes_en = render_booster_campaign(ev_mock, cand_yes.detail_en, "en", now_utc=NOW_REF)
    assert "✅ সব task শেষ করে eligible: <b>21,400 জন</b>" in card_yes_bn
    assert "🎟️ মোট slot" not in card_yes_bn  # omitted honestly!
    assert "✅ Eligible (all tasks done): <b>21,400</b>" in card_yes_en
    assert "Total slots" not in card_yes_en

    # C. Remaining slots math edge cases (never negative!)
    assert compute_booster_remaining_slots(50000, 32450) == 17550
    assert compute_booster_remaining_slots(50000, 50000) == 0
    assert compute_booster_remaining_slots(50000, 55000) == 0
    assert compute_booster_remaining_slots(None, 1000) is None
    assert extract_total_slots_from_text("Limited to 50,000 slots only") == 50000
    assert extract_total_slots_from_text("Open to all users") is None


# ---------------------------------------------------------------------------
# 2. Slot-Low / Slots-Full Alerts Dedupe, Subscription & Hide Respect,
#    Decrease/Failure Stale Guard & Frequency Telemetry in Admin Stats
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_booster_live_alerts_dedupe_stale_decrease_guard_and_admin_stats() -> None:
    db = InMemoryDatabase()
    bot = FakeBot()
    err_log = ErrorLogService(db=db)
    notifier = NotificationService(db=db, bot=bot, error_log=err_log)
    await db.ensure_owner(_2_OWNER_ID)

    # 9001 (BN, web3 ON), 9002 (EN, web3 ON), 9003 (EN, web3 OFF -> must NOT get Booster alerts!)
    await db.upsert_user(9001, "bn_user")
    await db.set_user_language(9001, "bn")
    await db.upsert_user(9002, "en_user")
    await db.set_user_language(9002, "en")
    await db.upsert_user(9003, "unsub_user")
    await db.set_user_language(9003, "en")
    await db.set_user_category_subscription(9003, "binance_web3", False)

    svc = EventService(db=db, notifier=notifier, error_log=err_log)
    cand = parse_booster_detail_payload(
        _sample_booster_detail_payload(join_count=32450), fetched_at=NOW_REF
    )
    assert cand is not None
    ev, act = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=True)
    assert act == "created" and ev is not None

    # New Booster campaign notification sent ONLY to subscribed users (9001, 9002; NOT 9003!)
    assert {m["chat_id"] for m in bot.sent_messages} == {9001, 9002}
    bot.sent_messages.clear()

    checker = BoosterChecker(http_client=None, event_service=svc, db=db, notifier=notifier, error_log=err_log)

    # Poll 1 (t + 5m): joined 40,000 / 50,000 (remaining 10,000 > 10% and > 1,000) -> NO slot alert
    t1 = NOW_REF + timedelta(minutes=5)
    r1 = await checker.process_live_detail_update(
        ev, _sample_booster_detail_payload(join_count=40000, current_time=t1), now_utc=t1
    )
    assert r1["status"] == "ok" and r1["remaining_slots"] == 10000 and r1["alerts_sent"] == []
    assert len(bot.sent_messages) == 0

    # Poll 2 (t + 10m): joined 45,500 / 50,000 (remaining 4,500 <= 10%) -> fires slots_low_10pct ONCE!
    t2 = NOW_REF + timedelta(minutes=10)
    r2 = await checker.process_live_detail_update(
        ev, _sample_booster_detail_payload(join_count=45500, current_time=t2), now_utc=t2
    )
    assert r2["alerts_sent"] == ["slots_low_10pct"]
    assert {m["chat_id"] for m in bot.sent_messages} == {9001, 9002}
    bn_low = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 9001)
    en_low = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 9002)
    assert "Booster Slot প্রায় শেষ" in bn_low and "4,500" in bn_low
    assert "Booster Slots Running Low" in en_low and "4,500" in en_low
    bot.sent_messages.clear()

    # Poll 3 (t + 15m): joined 46,000 (still <= 10%, > 1,000) -> deduped, ZERO duplicate alert!
    t3 = NOW_REF + timedelta(minutes=15)
    r3 = await checker.process_live_detail_update(
        ev, _sample_booster_detail_payload(join_count=46000, current_time=t3), now_utc=t3
    )
    assert r3["alerts_sent"] == [] and len(bot.sent_messages) == 0

    # Poll 4 (t + 20m): joined 49,200 (remaining 800 <= 1,000) -> fires slots_low_1000 ONCE!
    t4 = NOW_REF + timedelta(minutes=20)
    r4 = await checker.process_live_detail_update(
        ev, _sample_booster_detail_payload(join_count=49200, current_time=t4), now_utc=t4
    )
    assert r4["alerts_sent"] == ["slots_low_1000"] and len(bot.sent_messages) == 2
    bot.sent_messages.clear()

    # Poll 5 (t + 25m): DECREASE anomaly (49,200 -> 47,000) -> MUST keep 49,200, mark stale, failed_checks > 0!
    t5 = NOW_REF + timedelta(minutes=25)
    r5 = await checker.process_live_detail_update(
        ev, _sample_booster_detail_payload(join_count=47000, current_time=t5), now_utc=t5
    )
    assert r5["status"] == "stale_decrease" and r5["kept_joined"] == 49200
    assert checker.get_stats()["failed_checks"] == 1
    det_bn_stale = await db.get_event_detail(ev["id"], "bn")
    det_en_stale = await db.get_event_detail(ev["id"], "en")
    assert det_en_stale["extra_json"]["joined_count"] == 49200
    assert det_en_stale["extra_json"]["booster_stale"] is True
    assert "ডেটা পুরোনো" in render_booster_campaign(ev, det_bn_stale, "bn", now_utc=t5)
    assert "Stale data" in render_booster_campaign(ev, det_en_stale, "en", now_utc=t5)

    # Poll 6 (t + 30m): joined 50,000 (remaining 0) -> recovers stale, fires slots_full ONCE!
    t6 = NOW_REF + timedelta(minutes=30)
    r6 = await checker.process_live_detail_update(
        ev, _sample_booster_detail_payload(join_count=50000, current_time=t6), now_utc=t6
    )
    assert r6["alerts_sent"] == ["slots_full"] and r6["remaining_slots"] == 0
    bn_full = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 9001)
    en_full = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 9002)
    assert "Slot পূর্ণ হয়ে গেছে" in bn_full
    assert "Booster Slots Are Full" in en_full

    # Update frequency telemetry measured & surfaced in Admin Stats!
    stats = checker.get_stats()
    assert stats["sample_count"] >= 3
    assert stats["avg_interval_seconds"] is not None and stats["avg_interval_seconds"] > 0
    assert stats["failed_checks"] == 1

    ctx = FakeContext(bot=bot, bot_data={"db": db, "owner_id": _2_OWNER_ID, "checkers": {"booster": checker}})
    upd_adm = FakeUpdate(_2_OWNER_ID, text="Stats")
    await admin_handlers._show_admin_stats(upd_adm, ctx)
    stats_text = upd_adm.effective_message.replies[-1]["text"]
    assert "Booster poller:" in stats_text and "failed checks: <b>1</b>" in stats_text

    # Category hide suppresses Booster alerts completely
    bot.sent_messages.clear()
    web3_cat = await db.get_category_by_key("binance_web3")
    assert web3_cat is not None
    await db.set_category_visibility(web3_cat["id"], False)
    s_hidden, _ = await notifier.notify_booster_claim_ending(
        ev, claim_deadline_at=t6 + timedelta(hours=12), now_utc=t6
    )
    assert s_hidden == 0 and len(bot.sent_messages) == 0


# ---------------------------------------------------------------------------
# 3. Web3 Booster / Pre-TGE Separation, In-Place Migration & Pending Review Gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_web3_booster_pre_tge_separation_migration_and_pending_review() -> None:
    # A. Strict classification: Booster vs Pre-TGE never mix!
    assert classify_announcement(
        "Join TermMax Booster Campaign on Binance Wallet",
        "Complete tasks in Binance Wallet Booster to share 2,000,000 TMX",
    ) == "booster"
    assert classify_announcement(
        "Exclusive Pre-TGE Event: Project Z on Binance Wallet",
        "Subscribe BNB in Binance Wallet Web3 Pre-TGE to receive Project Z tokens at TGE.",
    ) == "pre_tge"

    db = InMemoryDatabase()
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    await db.upsert_user(9101, "user_en")
    await db.set_user_language(9101, "en")
    svc = EventService(db=db, notifier=notifier)

    # B. Web3 Category UI exposes all 3 separate options: DeFi Event / Booster Campaign / Pre-TGE
    web3_cat = await db.get_category_by_key("binance_web3")
    assert web3_cat is not None
    ctx = FakeContext(bot=bot, bot_data={"db": db, "owner_id": _2_OWNER_ID})
    upd = FakeUpdate(9101, text="Binance Web3")
    await browse_handlers.show_category(upd, ctx, web3_cat["id"])
    kb = upd.effective_message.replies[-1]["reply_markup"]
    sub_labels = [btn.text for row in kb.keyboard for btn in row]
    assert any("DeFi Event" in x for x in sub_labels)
    assert any("Booster Campaign" in x for x in sub_labels)
    assert any("Pre-TGE" in x for x in sub_labels)

    # C. In-place migration: legacy pure Pre-TGE row sitting inside booster_campaign moves to pre_tge
    #    with ZERO duplicates and ZERO spam notifications; Booster row stays in booster_campaign!
    booster_sub = await db.get_subcategory_by_key("booster_campaign")
    pre_tge_sub = await db.get_subcategory_by_key("pre_tge")
    assert booster_sub is not None and pre_tge_sub is not None

    legacy_pretge = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": "legacy-pretge-1",
            "subcategory_id": booster_sub["id"],
            "event_type": "booster",
            "status": "running",
            "is_hidden": False,
            "is_manual": False,
            "start_at": NOW_REF - timedelta(days=1),
            "end_at": NOW_REF + timedelta(days=5),
            "prize_pool_text": "5,000,000 ZZZ",
            "prize_pool_amount": Decimal("5000000"),
            "prize_token": "ZZZ",
            "official_url": "https://www.binance.com/en/support/announcement/detail/legacy-pretge-1",
            "source_hash": "h-pretge",
            "locked_fields": [],
            "needs_review": False,
            "review_reason": None,
            "notify_on_change": False,
            "leaderboard_url": None,
        },
        {
            "title": "Project Z Exclusive Pre-TGE in Binance Wallet",
            "short_title": "Project Z Pre-TGE",
            "how_to_join": "Subscribe BNB in Wallet",
            "reward_text": "5,000,000 ZZZ",
            "rank_table_json": [],
            "extra_json": {"token": "ZZZ", "tge_date": "2026-12-25"},
        },
        {
            "title": "Project Z Exclusive Pre-TGE in Binance Wallet",
            "short_title": "Project Z Pre-TGE",
            "how_to_join": "Subscribe BNB in Wallet",
            "reward_text": "5,000,000 ZZZ",
            "rank_table_json": [],
            "extra_json": {"token": "ZZZ", "tge_date": "2026-12-25"},
        },
    )
    bot.sent_messages.clear()
    mig = await svc.migrate_booster_and_pre_tge_rows(now_utc=NOW_REF)
    assert mig["migrated_to_pre_tge"] == 1
    assert len(db.store.events) == 1  # zero duplicates
    assert len(bot.sent_messages) == 0  # zero spam notifications on migration
    moved = await db.get_event(legacy_pretge["id"])
    assert moved is not None
    assert moved["event_type"] == "pre_tge"
    assert moved["subcategory_id"] == pre_tge_sub["id"]

    # Dedicated Pre-TGE card renders cleanly in BN + EN
    det_p = await db.get_event_detail(moved["id"], "en")
    assert "🌱 <b>Pre-TGE — Project Z (ZZZ)</b>" in render_event_detail(moved, det_p, "en", now_utc=NOW_REF)
    assert "🌱 <b>Pre-TGE — Project Z (ZZZ)</b>" in render_event_detail(moved, det_p, "bn", now_utc=NOW_REF)

    # D. Missing critical Booster fields (dates / reward / tasks) -> Pending Review (NEVER published!)
    broken_booster = EventCandidate(
        source="binance_web3_booster",
        source_event_id="broken-booster-1",
        event_type="booster",
        start_at=None,
        end_at=None,
        prize_pool_text="",
        official_url="https://web3.binance.com/en/booster/999/broken-booster-1",
        detail_en={
            "title": "Incomplete Booster Campaign",
            "short_title": "Incomplete Booster",
            "how_to_join": "Join",
            "extra_json": {"dates_missing": True, "quests": []},
        },
    )
    ev_br, act_br = await svc.ingest_candidate(broken_booster, now_utc=NOW_REF, notify=True)
    assert act_br == "needs_review" and ev_br is not None and ev_br["needs_review"] is True
    reason = ev_br["review_reason"] or ""
    assert "timestamps" in reason.lower()
    assert "reward pool" in reason.lower()
    assert "quest/task" in reason.lower()
    assert [m for m in bot.sent_messages if m["chat_id"] == 9101] == []


# ---------------------------------------------------------------------------
# 4. Version Bump (v1.21.0) & Single Idempotent db/schema.sql
# ---------------------------------------------------------------------------


def test_version_bump_v1170_and_single_schema_sql_booster_and_pre_tge() -> None:
    assert BOT_VERSION == "1.23.1"
    assert HealthState().build_payload()["version"] == "1.23.1"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 1.23.1" in raw_sql[:400]
    assert raw_sql.count("'pre_tge'") >= 3
    assert raw_sql.count("'booster_slots_low'") == 2
    assert raw_sql.count("'booster_slots_full'") == 2
    assert raw_sql.count("'booster_claim_ending'") == 2
    assert raw_sql.count("'booster'") >= 4


# ===========================================================================
# Section 4: test_owner_role_and_defi.py
# ===========================================================================

from datetime import datetime, timezone
from typing import Any

import pytest

from bot.cache import BotCache
from bot.checkers.announcements import classify_announcement, parse_announcement_to_candidate
from bot.checkers.http_client import FetchError
from bot.config import Settings, load_settings, parse_owner_telegram_id
from bot.handlers import admin as admin_handlers
from bot.handlers import start as start_handlers
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.scanner import FullScanService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)
from tests.test_acceptance import NOW_REF as NOW_REF_OWNER

TEST_BOT_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
TEST_DB_URL = (
    "postgresql://postgres.projref:SuperSecretPw"
    "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
)
TEST_OWNER_ID = 777001
TEST_ADMIN_ID = 777002
TEST_PUBLIC_ID = 777003

NFXCF_DEFI_ANNOUNCEMENT = """
Binance Wallet RWA Earn: Plume FALX Structured Credit Facility (nFXCF) — Share $50,000 in BNB!
Promotion Period: 2026-12-01 00:00 (UTC) to 2027-01-29 23:59 (UTC)
Subscribe at least 100 USDC into the Plume NestVault FALX Structured Credit Facility via Binance Wallet > Discover > DeFi to receive nFXCF receipt tokens.
Estimated yield: ~11.5% APY (changes dynamically).
Hold period: hold the receipt token nFXCF throughout the promotion period.
Redemption rules: Regular redemption is monthly and funds may take 45-90 days; instant redemption if available carries a 0.15% fee.
Reward pool: $50,000 in BNB equally shared by eligible 100+ USDC subscribers.
"""

INCOMPLETE_RWA_ANNOUNCEMENT = """
Introducing RWA Earn: Explore Real-World Asset Yield Opportunities in Binance Wallet
Binance Wallet is introducing RWA Earn, a dedicated hub within Binance Wallet DeFi that brings together institutional-grade tokenized real-world asset (RWA) products in one place.
Following the RWA Earn launch, an RWA Season campaign with a total of $1,000,000 worth of rewards with Bitwise, Ember, Plume, Unitas will be accessible on Binance Wallet.
Flexible products may still have redemption processing periods. Expected APY is not guaranteed and may fluctuate.
"""


def _make_settings(owner_raw: Any = TEST_OWNER_ID) -> Settings:
    return Settings(
        bot_token=TEST_BOT_TOKEN,
        owner_telegram_id=owner_raw,
        database_url=TEST_DB_URL,
    )


def test_owner_env_parsing_handles_whitespace_quotes_and_rejects_invalid_secret_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert parse_owner_telegram_id(TEST_OWNER_ID) == TEST_OWNER_ID
    assert parse_owner_telegram_id(f"  {TEST_OWNER_ID}  ") == TEST_OWNER_ID
    assert parse_owner_telegram_id(f'"{TEST_OWNER_ID}"') == TEST_OWNER_ID
    assert parse_owner_telegram_id(f" '{TEST_OWNER_ID}' ") == TEST_OWNER_ID

    cfg = _make_settings(f'  "{TEST_OWNER_ID}"  ')
    assert cfg.owner_telegram_id == TEST_OWNER_ID
    assert isinstance(cfg.owner_telegram_id, int)

    for bad in ("", "   ", "not_a_number", "0", "-55", "@owner_handle", "123abc"):
        with pytest.raises(ValueError) as exc_info:
            parse_owner_telegram_id(bad)
        # Never echoes the raw invalid value
        if bad.strip():
            assert bad.strip() not in str(exc_info.value)

    # Missing OWNER_TELEGRAM_ID fails load_settings clearly without leaking secrets
    monkeypatch.setenv("BOT_TOKEN", TEST_BOT_TOKEN)
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.delenv("OWNER_TELEGRAM_ID", raising=False)
    with pytest.raises(RuntimeError, match="OWNER_TELEGRAM_ID"):
        load_settings(env_file=None)


@pytest.mark.asyncio
async def test_owner_start_and_menu_open_owner_panel_directly_bn_and_en_without_db_row() -> None:
    """Env OWNER_TELEGRAM_ID works even when DB admins table is EMPTY; opens Owner Panel on /start & /menu."""
    db = InMemoryDatabase()  # Notice: ensure_owner() is NOT called!
    cache = BotCache()
    settings = _make_settings(f' "{TEST_OWNER_ID}" ')
    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache, "settings": settings})

    # First /start -> language prompt
    u1 = FakeUpdate(TEST_OWNER_ID, username="boss", text="/start")
    await start_handlers.start_command(u1, ctx)
    assert extract_button_texts(u1.effective_message.replies[0]["reply_markup"]) == ["বাংলা", "English"]

    # Choose বাংলা -> goes STRAIGHT to Owner Panel in Bengali (NO public categories!)
    r_bn = await tap_button(TEST_OWNER_ID, "বাংলা", ctx)
    assert "ওনার প্যানেল" in r_bn["text"]
    bn_btns = extract_button_texts(r_bn["reply_markup"])
    assert "🔍 সব ইভেন্ট চেক করে যোগ করো" in bn_btns
    assert "👥 অ্যাডমিন পরিচালনা" in bn_btns
    assert "🧾 এরর লগ" in bn_btns
    assert "🌐 ভাষা: বাংলা / English" in bn_btns
    assert not any("বাইন্যান্স ইন্টারনাল" in b for b in bn_btns)
    assert not any("বাইন্যান্স ওয়েব৩" in b for b in bn_btns)
    assert not any("বাইন্যান্স আলফা" in b for b in bn_btns)
    assert "🏠 মূল মেনু" not in bn_btns

    # /menu opens Owner Panel directly too
    u_menu = FakeUpdate(TEST_OWNER_ID, username="boss", text="/menu")
    await start_handlers.menu_command(u_menu, ctx)
    assert "ওনার প্যানেল" in u_menu.effective_message.replies[0]["text"]

    # Switch panel language to English via panel button
    r_lang = await tap_button(TEST_OWNER_ID, "🌐 ভাষা: বাংলা / English", ctx)
    assert extract_button_texts(r_lang["reply_markup"]) == ["বাংলা", "English"]
    r_en = await tap_button(TEST_OWNER_ID, "English", ctx)
    assert "Owner Panel" in r_en["text"]
    en_btns = extract_button_texts(r_en["reply_markup"])
    assert "🔍 Check All Events & Add" in en_btns
    assert "👥 Manage Admins" in en_btns
    assert "🧾 Error Logs" in en_btns
    assert "➕ Add Event Manually" in en_btns
    assert "📋 All Events" in en_btns
    assert "📊 Stats" in en_btns
    assert "🌐 Language: বাংলা / English" in en_btns
    assert not any("Binance Internal" in b for b in en_btns)
    assert "🏠 Main Menu" not in en_btns

    # Even if a stale public action is dispatched directly for owner, strict separation routes back to Owner Panel
    u_pub = FakeUpdate(TEST_OWNER_ID, text="🏦 Binance Internal")
    await start_handlers._execute_mapped_action(
        u_pub, ctx, {}, {"action": "cat", "category_id": 1}
    )
    assert "Owner Panel" in u_pub.effective_message.replies[0]["text"]


@pytest.mark.asyncio
async def test_admin_and_public_strict_role_separation_and_role_change_invalidation() -> None:
    """Admins get Admin Panel only; public gets Public Menu only; role transitions invalidate old keyboards."""
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    settings = _make_settings(TEST_OWNER_ID)
    ctx = FakeContext(bot, {"db": db, "cache": cache, "settings": settings})

    # Seed public user who initially uses Public Main Menu
    await db.upsert_user(TEST_PUBLIC_ID, "alice")
    await db.set_user_language(TEST_PUBLIC_ID, "en")
    u_pub_start = FakeUpdate(TEST_PUBLIC_ID, username="alice", text="/start")
    await start_handlers.start_command(u_pub_start, ctx)
    pub_btns = extract_button_texts(u_pub_start.effective_message.replies[0]["reply_markup"])
    assert any("Binance Internal" in b for b in pub_btns)
    assert "🔍 Check All Events & Add" not in pub_btns
    assert "👥 Manage Admins" not in pub_btns

    # Public user sending /admin or typing owner/admin labels -> silently returns Public Main Menu
    u_pub_adm = FakeUpdate(TEST_PUBLIC_ID, username="alice", text="/admin")
    await admin_handlers.admin_command(u_pub_adm, ctx)
    assert "Binance Events Tracker" in u_pub_adm.effective_message.replies[0]["text"]
    r_typed = await tap_button(TEST_PUBLIC_ID, "🔍 Check All Events & Add", ctx)
    assert "Binance Events Tracker" in r_typed["text"]
    assert "Owner Panel" not in r_typed["text"]

    # Owner appoints TEST_ADMIN_ID (previously public with an active public session!)
    await db.upsert_user(TEST_OWNER_ID, "boss")
    await db.set_user_language(TEST_OWNER_ID, "en")
    await db.upsert_user(TEST_ADMIN_ID, "mod_user")
    await db.set_user_language(TEST_ADMIN_ID, "en")
    await start_handlers.start_command(FakeUpdate(TEST_ADMIN_ID, username="mod_user", text="/start"), ctx)
    assert (await db.get_user_session(TEST_ADMIN_ID))["screen"] == "main_menu"

    # Appoint via Owner Panel flow
    await start_handlers.start_command(FakeUpdate(TEST_OWNER_ID, username="boss", text="/start"), ctx)
    await tap_button(TEST_OWNER_ID, "👥 Manage Admins", ctx)
    await tap_button(TEST_OWNER_ID, "➕ Add Admin", ctx)
    await tap_button(TEST_OWNER_ID, str(TEST_ADMIN_ID), ctx)
    await tap_button(TEST_OWNER_ID, "✅ Yes", ctx)

    # Old public session was invalidated!
    assert await db.get_user_session(TEST_ADMIN_ID) is None

    # Appointed admin /start & /menu -> Admin Panel ONLY (no public categories, no owner-only buttons)
    u_mod_start = FakeUpdate(TEST_ADMIN_ID, username="mod_user", text="/start")
    await start_handlers.start_command(u_mod_start, ctx)
    mod_btns = extract_button_texts(u_mod_start.effective_message.replies[0]["reply_markup"])
    assert "Admin Panel" in u_mod_start.effective_message.replies[0]["text"]
    assert "📋 All Events" in mod_btns
    assert "🧾 Error Logs" in mod_btns
    assert "🔍 Check All Events & Add" not in mod_btns
    assert "👥 Manage Admins" not in mod_btns
    assert not any("Binance Internal" in b for b in mod_btns)

    # Admin cannot invoke owner-only action
    u_forged = FakeUpdate(TEST_ADMIN_ID, text="forged")
    await admin_handlers.handle_admin_action(u_forged, ctx, {}, {"action": "adm_admins"})
    assert "Only the owner can do that." in u_forged.effective_message.replies[0]["text"]

    # Owner removes admin -> admin session is immediately invalidated!
    await tap_button(TEST_OWNER_ID, "❌ Remove @mod_user", ctx)
    assert await db.get_user_session(TEST_ADMIN_ID) is None

    # Demoted user tapping old admin label CANNOT run admin action -> gets Public Main Menu!
    r_demoted_tap = await tap_button(TEST_ADMIN_ID, "📋 All Events", ctx)
    assert "Binance Events Tracker" in r_demoted_tap["text"]
    assert "Manage Events" not in r_demoted_tap["text"]

    # Next /start opens Public Main Menu
    u_mod_after = FakeUpdate(TEST_ADMIN_ID, username="mod_user", text="/start")
    await start_handlers.start_command(u_mod_after, ctx)
    assert "Binance Events Tracker" in u_mod_after.effective_message.replies[0]["text"]


def test_defi_classification_distinguishes_defi_from_spot_alpha_booster_and_noise() -> None:
    # True DeFi events
    assert (
        classify_announcement(
            "Introducing RWA Earn: Explore Real-World Asset Yield Opportunities in Binance Wallet",
            INCOMPLETE_RWA_ANNOUNCEMENT,
        )
        == "defi"
    )
    assert (
        classify_announcement(
            "Introducing RWA Earn: Explore Real-World Asset Yield Opportunities in Binance Wallet",
            "",
        )
        == "defi"
    )
    assert (
        classify_announcement(
            "Binance Wallet RWA Earn: Plume FALX Structured Credit Facility (nFXCF)",
            NFXCF_DEFI_ANNOUNCEMENT,
        )
        == "defi"
    )
    assert (
        classify_announcement(
            "Binance Wallet DeFi: Subscribe USDC to Concrete Vault and Earn 8.5% APR",
            "Deposit 100 USDC into Concrete Vault on Binance Wallet to receive ctDefiUSDT receipt tokens.",
        )
        == "defi"
    )

    # Must distinguish Spot / Alpha / Booster accurately
    assert (
        classify_announcement(
            "Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
            "Spot trading tournament",
        )
        == "spot_tournament"
    )
    assert (
        classify_announcement(
            "Binance Alpha Trading Competition: Trade Concrete (CT) and Share $200K Worth of Rewards",
            "Purchase Concrete (CT) on Binance Alpha.",
        )
        == "alpha_trading"
    )
    assert (
        classify_announcement(
            "Binance Wallet Booster Campaign: Complete Quests to Share 500,000 TKN",
            "Pre-TGE Booster Campaign with Alpha Points check and on-chain deposit quest.",
        )
        == "booster"
    )
    assert (
        classify_announcement(
            "Binance Alpha Points Airdrop: Claim 60 CYS",
            "Requires 245 Alpha Points.",
        )
        == "alpha_points"
    )

    # Noise / non-DeFi exclusions
    assert (
        classify_announcement(
            "Binance Earn: Enjoy Up to 5% APR with USDC Flexible Products (2026-12-12)",
            "Subscribe to USDC Simple Earn Flexible Products on Binance.",
        )
        is None
    )
    assert (
        classify_announcement(
            "Wallet Maintenance for Bitcoin (BTC) Network - 2026-12-10",
            "Deposits and withdrawals suspended during wallet maintenance.",
        )
        is None
    )
    assert (
        classify_announcement(
            "Binance Wallet to Discontinue Support for Zeta",
            "Binance Wallet will discontinue support for Zeta network.",
        )
        is None
    )
    assert (
        classify_announcement(
            "Binance Will Add Predict (PREDICT) on Earn, Buy Crypto, Convert, VIP Loan, Margin & Futures",
            "New listing announcement.",
        )
        is None
    )


@pytest.mark.asyncio
async def test_defi_nfxcf_fixture_parse_dedup_needs_review_and_owner_scan_summary() -> None:
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    svc = EventService(db=db, error_log=err_log)
    await db.ensure_owner(TEST_OWNER_ID)

    # 1. Full nFXCF fixture parses cleanly and publishes to defi_event
    nfxcf_cand = parse_announcement_to_candidate(
        "rwa-plume-nfxcf-2026",
        "Binance Wallet RWA Earn: Plume FALX Structured Credit Facility (nFXCF)",
        NFXCF_DEFI_ANNOUNCEMENT,
    )
    assert nfxcf_cand is not None
    assert nfxcf_cand.event_type == "defi"
    assert nfxcf_cand.start_at == datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    assert nfxcf_cand.end_at == datetime(2027, 1, 29, 23, 59, tzinfo=timezone.utc)
    assert nfxcf_cand.prize_pool_text == "50,000 BNB"
    extra = nfxcf_cand.detail_en["extra_json"]
    assert extra["deposit_token"] == "USDC"
    assert extra["min_deposit"] == "100 USDC"
    assert extra["receipt_token_symbol"] == "nFXCF"
    assert "Plume" in extra["protocol"]
    assert "11.5% APY" in extra["apy"]
    assert "45-90 days" in extra["redemption_rules"]

    # 2. Incomplete RWA Earn fixture (like live a083ee130bf34f3cb36d00364a8e3351) is NOT dropped silently -> needs_review!
    rwa_cand = parse_announcement_to_candidate(
        "a083ee130bf34f3cb36d00364a8e3351",
        "Introducing RWA Earn: Explore Real-World Asset Yield Opportunities in Binance Wallet",
        INCOMPLETE_RWA_ANNOUNCEMENT,
    )
    assert rwa_cand is not None
    assert rwa_cand.event_type == "defi"
    assert rwa_cand.start_at is None and rwa_cand.end_at is None
    assert rwa_cand.prize_pool_text == "1,000,000 USD"

    class _FakeCms:
        async def discover_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            return [nfxcf_cand, rwa_cand]

    class _FailingWeb3:
        async def discover_defi_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            raise FetchError("HTTP 404 from Web3 Discover DeFi API")

        async def discover_booster_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            raise FetchError("HTTP 404 from Web3 Discover Booster API")

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={"announcements": _FakeCms(), "web3": _FailingWeb3()},
        cooldown_seconds=0.0,
        error_log=err_log,
    )

    report = await scanner.run_full_scan(owner_id=TEST_OWNER_ID, now_utc=NOW_REF_OWNER)
    assert report.defi_found == 2
    assert report.defi_added == 1
    assert report.defi_needs_review == 1
    assert len(report.failed_sources) == 2

    # nFXCF published & visible; incomplete RWA saved as needs_review (NOT visible to users) & logged!
    nfxcf_ev = await db.get_event_by_source("binance_announcement", "rwa-plume-nfxcf-2026")
    rwa_ev = await db.get_event_by_source("binance_announcement", "a083ee130bf34f3cb36d00364a8e3351")
    assert nfxcf_ev is not None and nfxcf_ev["needs_review"] is False
    assert rwa_ev is not None and rwa_ev["needs_review"] is True
    assert "Start and end timestamps" in (rwa_ev["review_reason"] or "")
    assert any(e["component"] == "web3" for e in db.store.error_logs)
    assert any(e["error_type"] == "ValidationError" for e in db.store.error_logs)

    # Second scan deduplicates cleanly (no duplicate DeFi inserts)
    report2 = await scanner.run_full_scan(owner_id=TEST_OWNER_ID, now_utc=NOW_REF_OWNER)
    assert report2.defi_found == 2
    assert report2.defi_added == 0
    assert report2.defi_skipped == 2


# ---------------------------------------------------------------------------
# Section 5 (v1.23.0): Minimal DeFi Card, Join Guide Stale Purge & Number Guard,
# Ended-First-Seen Skip on DeFi Detection & Zero Backlog Spam
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v1220_minimal_defi_card_exact_bn_en_details_guide_and_fresh_countdown() -> None:
    """v1.23.0: Exact minimal DeFi card BN + EN, per-session priority block ONLY on FALX,
    Details/Join Guide preserves lock/receipt/min/eligibility/redemption (unknown -> Not published),
    and countdown/end computed fresh in Dhaka without negative values."""
    from bot.formatting import render_event_join_guide_view, strip_html_to_plain_text

    db = InMemoryDatabase()
    svc = EventService(db=db)
    cand = parse_announcement_to_candidate(
        REAL_RWA_CMS_CODE,
        REAL_RWA_CMS_TITLE,
        _extract_body_text(REAL_RWA_CMS_DETAIL),
        landing_url=REAL_RWA_CAMPAIGN_URL,
    )
    from bot.checkers.announcements import apply_verified_defi_fallback

    cand = apply_verified_defi_fallback(REAL_RWA_CMS_CODE, REAL_RWA_CAMPAIGN_URL, cand)
    assert cand is not None
    cand.detail_en["short_title"] = "RWA Earn"
    cand.detail_bn = {**cand.detail_en, "short_title": "RWA Earn"}
    now_ref = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)  # 22:00 Dhaka (46d before 30 Jan 2027 Dhaka)
    ev, act = await svc.ingest_candidate(cand, now_utc=now_ref, notify=False)
    assert ev is not None and act == "created"
    det_en = await db.get_event_detail(ev["id"], "en")
    det_bn = await db.get_event_detail(ev["id"], "bn")
    assert det_en is not None and det_bn is not None

    bn_plain = strip_html_to_plain_text(render_event_detail(ev, det_bn, "bn", now_utc=now_ref))
    en_plain = strip_html_to_plain_text(render_event_detail(ev, det_en, "en", now_utc=now_ref))

    assert bn_plain == (
        "🌐 RWA Earn\n"
        "🟢 চলছে · বাকি ৪৬ দিন · শেষ ৩০ জানু ২০২৭ · 💰 $1,000,000\n"
        "1️⃣ Ember · 100 USDC+ · 300,000 USDC · Boosted APR\n"
        "2️⃣ BlackOpal · 100 USDT+ · $350,000 BNB · Boosted APR\n"
        "━━━━━━━━━━━━\n"
        "⭐⭐ সমান ভাগের সুযোগ ⭐⭐\n"
        "⭐3️⃣ FALX · 100 USDC+ · $50,000 BNB\n"
        "👉 যোগ্য অংশগ্রহণকারীদের মধ্যে সমান ভাগ\n"
        "━━━━━━━━━━━━\n"
        "⚠️ মূলধন সুরক্ষিত নয় · 📢 অফিসিয়াল লিংক"
    )
    assert en_plain == (
        "🌐 RWA Earn\n"
        "🟢 Running · 46d left · Ends 30 Jan 2027 · 💰 $1,000,000\n"
        "1️⃣ Ember · 100 USDC+ · 300,000 USDC · Boosted APR\n"
        "2️⃣ BlackOpal · 100 USDT+ · $350,000 BNB · Boosted APR\n"
        "━━━━━━━━━━━━\n"
        "⭐⭐ Equal-Share Opportunity ⭐⭐\n"
        "⭐3️⃣ FALX · 100 USDC+ · $50,000 BNB\n"
        "👉 Split equally among eligible participants\n"
        "━━━━━━━━━━━━\n"
        "⚠️ Principal is NOT protected · 📢 Official Link"
    )

    # Fresh countdown after end date NEVER goes negative
    past_end = datetime(2027, 2, 1, 0, 0, tzinfo=timezone.utc)
    bn_past = strip_html_to_plain_text(render_event_detail(ev, det_bn, "bn", now_utc=past_end))
    en_past = strip_html_to_plain_text(render_event_detail(ev, det_en, "en", now_utc=past_end))
    assert "⚪ শেষ হয়ে গেছে" in bn_past and "-" not in bn_past.splitlines()[1]
    assert "⚪ Ended" in en_past and "-" not in en_past.splitlines()[1]

    # Join Guide / Details view preserves lock, receipt token, min deposit, eligibility, redemption warning
    guide_en = render_event_join_guide_view(ev, det_en, "en", now_utc=now_ref)
    guide_bn = render_event_join_guide_view(ev, det_bn, "bn", now_utc=now_ref)
    assert "Lock period:" in guide_en and "PPLUS" in guide_en and "nOPAL" in guide_en and "nFXCF" in guide_en
    assert "Redemption warning: Not published" in guide_en
    assert "লক সময়কাল:" in guide_bn and "রিডেম্পশন সতর্কতা:" in guide_bn and "প্রকাশ" in guide_bn


@pytest.mark.asyncio
async def test_v1220_stale_join_guide_purged_regenerated_locked_preserved_and_number_mismatch_rejected() -> None:
    """v1.23.0:
    1. Unlocked stale auto guide with wrong dates (2026-12-12/13) is deleted on purge/repair and regenerated.
    2. Admin-locked guide text is NEVER deleted or overwritten even when dates/numbers change.
    3. Generated guide whose numbers/dates contradict event data is rejected & logged (never saved).
    """
    from bot.services.explanation import EventExplanationService
    from bot.services.gemini import GeminiJoinGuideBundle

    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=TEST_OWNER_ID, secrets=())

    class _StubGemini:
        enabled = True
        def __init__(self) -> None:
            self.mode = "good"
            self.calls = 0

        async def generate_join_guide_bundle(self, event: Any, detail_en: Any, **kwargs: Any) -> GeminiJoinGuideBundle:
            self.calls += 1
            if self.mode == "bad_numbers":
                return GeminiJoinGuideBundle(
                    explanation_en="Deposit 999 USDC before 2026-12-13 to earn 777,777 BNB.",
                    explanation_bn="2026-12-13 এর আগে 999 USDC জমা দিন।",
                    model="gemini-2.5-flash",
                    generated_at=NOW_REF_OWNER,
                    source_hash=str(kwargs.get("source_hash") or ""),
                )
            return GeminiJoinGuideBundle(
                explanation_en="Deposit at least 100 USDC into RWA Earn before 2027-01-29.",
                explanation_bn="2027-01-29 এর আগে কমপক্ষে 100 USDC ডিপোজিট করুন।",
                model="gemini-2.5-flash",
                generated_at=NOW_REF_OWNER,
                source_hash=str(kwargs.get("source_hash") or ""),
            )

    gem = _StubGemini()
    exp_svc = EventExplanationService(db=db, gemini=gem, error_log=err_log)
    svc = EventService(db=db, explanation_service=exp_svc, error_log=err_log)

    from bot.checkers.announcements import apply_verified_defi_fallback

    cand = apply_verified_defi_fallback(
        REAL_RWA_CMS_CODE,
        REAL_RWA_CAMPAIGN_URL,
        parse_announcement_to_candidate(
            REAL_RWA_CMS_CODE,
            REAL_RWA_CMS_TITLE,
            _extract_body_text(REAL_RWA_CMS_DETAIL),
            landing_url=REAL_RWA_CAMPAIGN_URL,
        ),
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF_OWNER, notify=False)
    assert ev is not None

    # Seed a stale unlocked EN auto-guide with wrong 2026-12-12/13 dates AND an admin-locked BN guide
    det_en = await db.get_event_detail(ev["id"], "en")
    det_bn = await db.get_event_detail(ev["id"], "bn")
    assert det_en is not None and det_bn is not None
    await db.upsert_event_detail(
        ev["id"],
        "en",
        {
            **det_en,
            "extra_json": {
                **(det_en.get("extra_json") or {}),
                "join_guide_text": "Old stale auto guide ending 2026-12-13.",
                "join_guide_meta": {"status": "ready", "source_hash": "old-hash-12-13"},
            },
        },
    )
    await db.upsert_event_detail(
        ev["id"],
        "bn",
        {
            **det_bn,
            "extra_json": {
                **(det_bn.get("extra_json") or {}),
                "join_guide_text": "অ্যাডমিন লকড গাইড — 2026-12-12 (কখনো মুছবেন না)",
                "join_guide_meta": {"status": "ready", "source_hash": "admin-manual"},
            },
        },
    )
    await db.update_event_fields(ev["id"], {"locked_fields": ["bn.join_guide"]})

    # 1. Purge stale auto guides -> deletes ONLY unlocked EN stale guide, preserves locked BN guide!
    purge_res = await exp_svc.purge_stale_auto_guides(now_utc=NOW_REF_OWNER)
    assert purge_res["purged"] == 1
    assert purge_res["preserved_locked"] >= 1
    en_after_purge = await db.get_event_detail(ev["id"], "en")
    bn_after_purge = await db.get_event_detail(ev["id"], "bn")
    assert "join_guide_text" not in (en_after_purge["extra_json"] or {})
    assert bn_after_purge["extra_json"]["join_guide_text"] == "অ্যাডমিন লকড গাইড — 2026-12-12 (কখনো মুছবেন না)"

    # 2. Mismatched generated numbers -> rejected & logged, NOT saved, locked BN still untouched!
    gem.mode = "bad_numbers"
    res_bad = await exp_svc.generate_for_event(ev["id"], now_utc=NOW_REF_OWNER)
    assert res_bad["status"] == "rejected_mismatch"
    assert any(e["error_type"] == "JoinGuideNumberMismatch" for e in db.store.error_logs)
    en_after_bad = await db.get_event_detail(ev["id"], "en")
    assert "join_guide_text" not in (en_after_bad["extra_json"] or {})

    # 3. Valid regenerated guide -> saved to EN; locked BN STILL untouched!
    gem.mode = "good"
    res_good = await exp_svc.generate_for_event(ev["id"], force=True, now_utc=NOW_REF_OWNER)
    assert res_good["status"] == "generated" and res_good["updated_langs"] == ["en"]
    en_after_good = await db.get_event_detail(ev["id"], "en")
    bn_after_good = await db.get_event_detail(ev["id"], "bn")
    assert "2027-01-29" in en_after_good["extra_json"]["join_guide_text"]
    assert bn_after_good["extra_json"]["join_guide_text"] == "অ্যাডমিন লকড গাইড — 2026-12-12 (কখনো মুছবেন না)"


@pytest.mark.asyncio
async def test_v1220_defi_detection_skips_ended_first_seen_and_no_backlog_spam_on_existing() -> None:
    """v1.23.0: Newly detected already-ended DeFi events are skipped (never added/notified/reviewed),
    while re-scanning existing running DeFi events creates zero duplicates and zero backlog spam."""
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.upsert_user(8801, "sub_u")
    await db.set_user_language(8801, "en")
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)

    running_cand = EventCandidate(
        source="binance_web3_defi",
        source_event_id="defi-running-v1220",
        event_type="defi",
        start_at=NOW_REF_OWNER - timedelta(days=2),
        end_at=NOW_REF_OWNER + timedelta(days=10),
        prize_pool_text="100,000 USDC",
        prize_pool_amount=Decimal("100000"),
        prize_token="USDC",
        official_url="https://web3.binance.com/en/earn/defi-running-v1220",
        detail_en={
            "title": "New Running DeFi Vault",
            "short_title": "Running Vault",
            "how_to_join": "Deposit 100 USDC.",
            "reward_text": "100,000 USDC",
            "extra_json": {"deposit_token": "USDC", "min_deposit": "100 USDC", "lock_period": "7 days"},
        },
    )
    ended_cand = EventCandidate(
        source="binance_web3_defi",
        source_event_id="defi-ended-first-seen-v1220",
        event_type="defi",
        start_at=NOW_REF_OWNER - timedelta(days=20),
        end_at=NOW_REF_OWNER - timedelta(days=2),
        prize_pool_text="50,000 USDC",
        prize_pool_amount=Decimal("50000"),
        prize_token="USDC",
        official_url="https://web3.binance.com/en/earn/defi-ended-v1220",
        detail_en={
            "title": "Old Ended DeFi Vault",
            "short_title": "Ended Vault",
            "how_to_join": "Deposit 100 USDC.",
            "reward_text": "50,000 USDC",
            "extra_json": {"deposit_token": "USDC", "min_deposit": "100 USDC", "lock_period": "7 days"},
        },
    )

    class _StubDeFiWeb3:
        last_source_status: dict[str, Any] = {}
        async def discover_defi_candidates(self, **kwargs: Any) -> list[EventCandidate]:
            return [running_cand, ended_cand]
        async def discover_booster_candidates(self, **kwargs: Any) -> list[EventCandidate]:
            return []

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={"web3": _StubDeFiWeb3()},
        cooldown_seconds=0.0,
    )
    r1 = await scanner.run_full_scan(owner_id=TEST_OWNER_ID, now_utc=NOW_REF_OWNER)
    assert r1.defi_added == 1
    assert await db.get_event_by_source("binance_web3_defi", "defi-running-v1220") is not None
    assert await db.get_event_by_source("binance_web3_defi", "defi-ended-first-seen-v1220") is None
    assert len(bot.sent_messages) == 1

    # Second scan: ZERO duplicates, ZERO backlog spam!
    bot.sent_messages.clear()
    r2 = await scanner.run_full_scan(owner_id=TEST_OWNER_ID, now_utc=NOW_REF_OWNER)
    assert r2.defi_added == 0
    assert len(db.store.events) == 1
    assert len(bot.sent_messages) == 0


# ---------------------------------------------------------------------------
# Section 6 (v1.23.0): Pre-TGE 100% — 4 Past-Format Fixtures (Pieverse, Sentio,
# Astra Nova, Bitway), Booster+Pre-TGE Split, Minimal Card BN+EN, 4 Lifecycle
# Alerts (Deduped/Protected/Hide+Sub), Pending Review Web3>Pre-TGE & Auto-Repair
# ---------------------------------------------------------------------------

_PRETGE_FIXTURE_PIEVERSE = (
    "pieverse-dual-2026",
    "Introducing Pieverse (PIEVERSE) Exclusive Pre-TGE and Booster Campaign in Binance Wallet",
    """
Binance Wallet is excited to launch two exclusive events with Pieverse (PIEVERSE): a Pre-TGE and a Booster Campaign!

Part 1: Pieverse Pre-TGE Subscription Details
Subscription Period: 2026-12-16 08:00 to 2026-12-16 10:00 (UTC)
Total Raise Amount: $200,000 in BNB
Total Token Amount: 20,000,000 PIEVERSE
Cap per Binance Wallet user: 3 BNB
Allocation: Tokens will be allocated on a pro-rata basis proportional to the total BNB committed. Unused BNB will be automatically refunded after subscription closes.
Eligibility: Users with at least 61 Binance Alpha Points can participate.
Note: Tokens will be locked and cannot be traded immediately until the project enables circulation at TGE.

Part 2: Pieverse Booster Campaign
Activity Period: 2026-12-16 10:00 to 2026-12-30 23:59 (UTC)
Total Rewards: 30,000,000 PIEVERSE
Quest 1: Follow Pieverse on X and verify in Binance Wallet.
Quest 2: Complete an on-chain check-in using Binance Wallet.
Eligibility: Users with 61+ Binance Alpha Points.
""",
)

_PRETGE_FIXTURE_SENTIO = (
    "sentio-swapped-2026",
    "Binance Wallet Launches Sentio (ST) Booster Campaign and Pre-TGE",
    """
Join the Sentio (ST) Booster Campaign and Exclusive Pre-TGE in Binance Wallet.

Booster Campaign Details:
Period: 2026-12-17 00:00 to 2026-12-31 23:59 (UTC)
Reward Pool: 15,000,000 ST
Task 1: Bridge at least 10 USDC on Sentio testnet.

Pre-TGE Key Details:
Commit Period: 2026-12-17 08:00 - 10:00 (UTC)
Total Raise: $150,000 worth of BNB
Pre-TGE Allocation: 30,000,000 ST
Per-User Cap: 3 BNB
Allocated proportionally to BNB committed; excess BNB refunded automatically.
Alpha Points threshold: 65+ Binance Alpha Points.
Tokens are non-tradable until TGE unlock.
""",
)

_PRETGE_FIXTURE_ASTRA_NOVA = (
    "astra-nova-2026",
    "Exclusive Astra Nova (RVV) Pre-Token Generation Event (Pre-TGE) & Booster Program in Binance Wallet",
    """
Binance Wallet presents the Astra Nova (RVV) Pre-Token Generation Event (Pre-TGE) and Booster Program.

Pre-TGE Details:
Subscription Period: 2026-12-18 06:00 to 2026-12-18 08:00 (UTC)
Target Raise: $250,000 in BNB
Total Token Allocation: 50,000,000 RVV
Max commitment per user: 3 BNB
Pro-rata allocation; unused BNB returned automatically.
Requires 61 Binance Alpha Points.
Tokens will be locked until TGE; claim info: tokens claimable on Binance Wallet Assets page after TGE.

Booster Program Details:
Activity Period: 2026-12-18 08:00 to 2027-01-01 23:59 (UTC)
Prize Pool: 40,000,000 RVV
Quest 1: Complete Astra Nova social verification in Binance Wallet.
""",
)

_PRETGE_FIXTURE_BITWAY = (
    "bitway-pure-2026",
    "Binance Wallet Exclusive Pre-TGE: Bitway (BTW)",
    """
Participate in the Bitway (BTW) Exclusive Pre-TGE on Binance Wallet!

Pre-TGE Subscription Details:
Commit Period: 2026-12-19 08:00 to 2026-12-19 10:00 (UTC)
Total Raise Amount: $200,000 in BNB
Total Token Amount: 25,000,000 BTW
Cap per user: 3 BNB
Pro-rata distribution; unused BNB automatically refunded.
Eligibility: 61+ Binance Alpha Points.
Tokens will be locked and cannot be traded immediately.
""",
)


@pytest.mark.asyncio
async def test_v1230_pretge_4_past_formats_dual_split_never_mixed_and_minimal_card_bn_en() -> None:
    """v1.23.0: All 4 past formats (Pieverse, Sentio swapped title, Astra Nova Pre-Token Generation Event,
    Bitway pure Pre-TGE) parse cleanly, split dual Booster+Pre-TGE into separate events without mixing,
    and render the exact minimal BN + EN Pre-TGE card."""
    from bot.checkers.announcements import parse_announcement_to_candidates
    from bot.formatting import render_event_detail, strip_html_to_plain_text

    now_ref = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
    db = InMemoryDatabase()
    svc = EventService(db=db)

    # 1. Dual fixtures (Pieverse, Sentio swapped order, Astra Nova Pre-Token Generation Event) -> 2 separate events each!
    for code, title, body in (_PRETGE_FIXTURE_PIEVERSE, _PRETGE_FIXTURE_SENTIO, _PRETGE_FIXTURE_ASTRA_NOVA):
        cands = parse_announcement_to_candidates(code, title, body)
        assert len(cands) == 2
        types = {c.event_type for c in cands}
        assert types == {"booster", "pre_tge"}
        for c in cands:
            ev, act = await svc.ingest_candidate(c, now_utc=now_ref, notify=False)
            assert ev is not None and act == "created"
            assert ev["needs_review"] is False

    # 2. Pure Pre-TGE fixture (Bitway) -> exactly 1 pre_tge event (no fake Booster!)
    b_code, b_title, b_body = _PRETGE_FIXTURE_BITWAY
    bitway_cands = parse_announcement_to_candidates(b_code, b_title, b_body)
    assert len(bitway_cands) == 1 and bitway_cands[0].event_type == "pre_tge"
    bw_ev, bw_act = await svc.ingest_candidate(bitway_cands[0], now_utc=now_ref, notify=False)
    assert bw_ev is not None and bw_act == "created" and bw_ev["needs_review"] is False

    # Verify DB has 3 separate boosters + 4 separate pre_tge events (ZERO mixing, ZERO URL collision!)
    pre_evs = [e for e in db.store.events.values() if e["event_type"] == "pre_tge"]
    bst_evs = [e for e in db.store.events.values() if e["event_type"] == "booster"]
    assert len(pre_evs) == 4
    assert len(bst_evs) == 3

    # Verify Pieverse parsed fields + minimal card BN + EN
    pv_ev = await db.get_event_by_source("binance_announcement", "pieverse-dual-2026:pre_tge")
    assert pv_ev is not None
    pv_det_en = await db.get_event_detail(pv_ev["id"], "en")
    pv_det_bn = await db.get_event_detail(pv_ev["id"], "bn")
    assert pv_det_en is not None and pv_det_bn is not None
    ex = pv_det_en["extra_json"]
    assert ex["project"] == "Pieverse" and ex["token"] == "PIEVERSE"
    assert ex["total_raise_usd"] == "$200,000" and ex["raise_asset"] == "BNB"
    assert ex["total_tokens_text"] == "20,000,000 PIEVERSE"
    assert ex["per_user_cap"] == "3 BNB"
    assert ex["allocation_rule"] == "pro_rata"
    assert ex["unused_bnb_refund"] is True
    assert ex["alpha_points_threshold"] == 61
    assert ex["tokens_locked"] is True

    # Render card while running (commit active, 2d left)
    run_start = now_ref - timedelta(hours=1)
    run_end = now_ref + timedelta(days=2)
    pv_running = {**pv_ev, "status": "running", "start_at": run_start, "end_at": run_end}
    pv_det_bn_run = {
        **pv_det_bn,
        "extra_json": {
            **pv_det_bn["extra_json"],
            "commit_start_at": run_start.isoformat(),
            "commit_end_at": run_end.isoformat(),
        },
    }
    pv_det_en_run = {
        **pv_det_en,
        "extra_json": {
            **pv_det_en["extra_json"],
            "commit_start_at": run_start.isoformat(),
            "commit_end_at": run_end.isoformat(),
        },
    }

    bn_plain = strip_html_to_plain_text(render_event_detail(pv_running, pv_det_bn_run, "bn", now_utc=now_ref))
    en_plain = strip_html_to_plain_text(render_event_detail(pv_running, pv_det_en_run, "en", now_utc=now_ref))
    assert "🌱 Pre-TGE — Pieverse (PIEVERSE)" in bn_plain
    assert "🟢 চলছে · শেষ হতে বাকি ২ দিন" in bn_plain
    assert "💰 মোট তোলা হবে: $200,000 BNB-তে" in bn_plain
    assert "🪙 মোট token: 20,000,000 PIEVERSE" in bn_plain
    assert "👤 সর্বোচ্চ: 3 BNB · ভাগ: জমা অনুযায়ী" in bn_plain
    assert "🎯 Alpha Points: 61+" in bn_plain
    assert "🕐 Commit শুরু:" in bn_plain and "শেষ:" in bn_plain
    assert "🔒 Token lock থাকবে, সাথে সাথে বিক্রি নয়" in bn_plain
    assert "📢 অফিসিয়াল লিংক" in bn_plain

    assert "🌱 Pre-TGE — Pieverse (PIEVERSE)" in en_plain
    assert "🟢 Running · Ends in 2d" in en_plain
    assert "💰 Total raise: $200,000 in BNB" in en_plain
    assert "🪙 Total tokens: 20,000,000 PIEVERSE" in en_plain
    assert "👤 Max: 3 BNB · Allocation: Pro-rata" in en_plain
    assert "🎯 Alpha Points: 61+" in en_plain
    assert "🕐 Commit starts:" in en_plain and "Ends:" in en_plain
    assert "🔒 Tokens stay locked, not immediately tradable" in en_plain
    assert "📢 Official Link" in en_plain


@pytest.mark.asyncio
async def test_v1230_pretge_lifecycle_4_alerts_dedupe_across_restarts_hide_sub_review_and_ended_skip() -> None:
    """v1.23.0:
    1. All 4 Pre-TGE notifications (new detected, commit started, commit ended, official allocation result)
       deliver BN+EN, respect category hide + per-user Web3 subscription, are protected, and dedupe across restarts.
    2. Missing critical fields -> Pending Review Web3 > Pre-TGE (never invented); auto-repairs when data arrives.
    3. Ended first-seen Pre-TGE skipped (never added/notified/reviewed).
    4. Locked BN/EN fields are never overwritten on updates; schema.sql includes all 3 Pre-TGE alert kinds.
    """
    from bot.checkers.announcements import parse_announcement_to_candidates
    from bot.ui import is_protected_notification_message

    store = InMemoryStore()
    db = InMemoryDatabase(store)
    bot = FakeBot()
    cache = BotCache()
    await db.ensure_owner(TEST_OWNER_ID)
    await db.upsert_user(7401, "web3_bn")
    await db.set_user_language(7401, "bn")
    await db.upsert_user(7402, "web3_en")
    await db.set_user_language(7402, "en")
    await db.upsert_user(7403, "web3_off")
    await db.set_user_language(7403, "en")
    await db.set_user_category_subscription(7403, "binance_web3", False)

    notifier = NotificationService(db=db, bot=bot, cache=cache, owner_telegram_id=TEST_OWNER_ID)
    svc = EventService(db=db, notifier=notifier, cache=cache)

    # 1. Ended first-seen Pre-TGE -> skipped completely (0 rows, 0 notifications!)
    ended_now = datetime(2026, 12, 25, 0, 0, tzinfo=timezone.utc)
    bw_cands = parse_announcement_to_candidates(*_PRETGE_FIXTURE_BITWAY)
    ev_end_skip, act_end_skip = await svc.ingest_candidate(bw_cands[0], now_utc=ended_now, notify=True)
    assert ev_end_skip is None and act_end_skip == "skipped_ended_new"
    assert bot.sent_messages == []

    # 2. Missing commit dates -> Pending Review Web3 > Pre-TGE (never invents dates!)
    bad_code, bad_title, bad_body = (
        "pretge-missing-2026",
        "Binance Wallet Exclusive Pre-TGE: NovaPay (NVP)",
        "Pre-TGE Details:\nTotal Raise Amount: $200,000 in BNB\nCap per user: 3 BNB\nTokens locked.",
    )
    bad_cands = parse_announcement_to_candidates(bad_code, bad_title, bad_body)
    assert len(bad_cands) == 1 and bad_cands[0].event_type == "pre_tge"
    t_before = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    rev_ev, rev_act = await svc.ingest_candidate(bad_cands[0], now_utc=t_before, notify=True)
    assert rev_ev is not None and rev_act == "needs_review"
    sec_counts = await db.count_pending_review_by_sector()
    assert sec_counts["web3_pre_tge"] == 1

    # 3. Full lifecycle of Pieverse Pre-TGE (new -> commit started -> commit ended -> official allocation)
    bot.sent_messages.clear()
    pv_cands = parse_announcement_to_candidates(*_PRETGE_FIXTURE_PIEVERSE)
    pv_pre = next(c for c in pv_cands if c.event_type == "pre_tge")
    ev, act = await svc.ingest_candidate(pv_pre, now_utc=t_before, notify=True)
    assert ev is not None and act == "created"
    # Alert 1: New Pre-TGE detected (7401 BN + 7402 EN; 7403 unsubscribed!)
    assert {m["chat_id"] for m in bot.sent_messages} == {7401, 7402}
    bn_new = next(m for m in bot.sent_messages if m["chat_id"] == 7401)
    en_new = next(m for m in bot.sent_messages if m["chat_id"] == 7402)
    assert "নতুন Pre-TGE — Pieverse (PIEVERSE)" in bn_new["text"]
    assert "New Pre-TGE — Pieverse (PIEVERSE)" in en_new["text"]
    assert is_protected_notification_message(7401, bn_new["message_id"]) is True

    # Lock BN short_title to verify updates NEVER overwrite locked BN edits!
    await db.update_event_fields(ev["id"], {"locked_fields": ["bn.short_title"]})
    det_bn_0 = await db.get_event_detail(ev["id"], "bn")
    await db.upsert_event_detail(ev["id"], "bn", {**det_bn_0, "short_title": "Pieverse লকড"})

    # Alert 2: Commit Started (at 2026-12-16 08:05 UTC)
    bot.sent_messages.clear()
    t_commit_live = datetime(2026, 12, 16, 8, 5, tzinfo=timezone.utc)
    await notifier.process_lifecycle_notifications(now_utc=t_commit_live)
    assert {m["chat_id"] for m in bot.sent_messages} == {7401, 7402}
    bn_start = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7401)
    en_start = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7402)
    assert "Pre-TGE Commit শুরু হয়েছে" in bn_start
    assert "Pre-TGE Commit Live" in en_start

    # Restart simulation (new NotificationService against same DB store) -> ZERO duplicate commit-started!
    bot.sent_messages.clear()
    notifier2 = NotificationService(db=InMemoryDatabase(store), bot=bot, cache=BotCache(), owner_telegram_id=TEST_OWNER_ID)
    await notifier2.process_lifecycle_notifications(now_utc=t_commit_live + timedelta(minutes=5))
    assert bot.sent_messages == []

    # Alert 3: Commit Ended (at 2026-12-16 10:01 UTC)
    t_commit_end = datetime(2026, 12, 16, 10, 1, tzinfo=timezone.utc)
    await notifier2.process_lifecycle_notifications(now_utc=t_commit_end)
    assert {m["chat_id"] for m in bot.sent_messages} == {7401, 7402}
    bn_end = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7401)
    en_end = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7402)
    assert "Pre-TGE Commit শেষ হয়েছে" in bn_end and "Binance Wallet" in bn_end
    assert "Pre-TGE Commit Ended" in en_end and "Binance Wallet" in en_end

    # Restart again -> ZERO duplicate commit-ended!
    bot.sent_messages.clear()
    await notifier2.process_lifecycle_notifications(now_utc=t_commit_end + timedelta(minutes=5))
    assert bot.sent_messages == []

    # Alert 4: Official Allocation Result arrives in updated announcement (personal unknown -> check Wallet Assets!)
    updated_body = _PRETGE_FIXTURE_PIEVERSE[2] + (
        "\nPre-TGE Allocation Result:\nTotal Committed: 45,200 BNB\nOversubscribed: 142x\nTotal Participants: 18,450\n"
    )
    pv_upd = next(
        c for c in parse_announcement_to_candidates("pieverse-dual-2026", _PRETGE_FIXTURE_PIEVERSE[1], updated_body)
        if c.event_type == "pre_tge"
    )
    svc2 = EventService(db=InMemoryDatabase(store), notifier=notifier2, cache=BotCache())
    await svc2.ingest_candidate(pv_upd, now_utc=t_commit_end + timedelta(minutes=10), allow_ended=True, notify=True)
    assert {m["chat_id"] for m in bot.sent_messages} == {7401, 7402}
    bn_alloc = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7401)
    en_alloc = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 7402)
    assert "Pre-TGE বরাদ্দ ফলাফল" in bn_alloc and "45,200 BNB" in bn_alloc and "142x" in bn_alloc and "ব্যক্তিগত বরাদ্দ" in bn_alloc
    assert "Pre-TGE Allocation Result" in en_alloc and "45,200 BNB" in en_alloc and "142x" in en_alloc and "Personal allocation is unknown" in en_alloc

    # Re-ingest same allocation update -> ZERO duplicate allocation alert, locked BN short_title preserved!
    bot.sent_messages.clear()
    await svc2.ingest_candidate(pv_upd, now_utc=t_commit_end + timedelta(minutes=15), allow_ended=True, notify=True)
    assert bot.sent_messages == []
    det_bn_after = await db.get_event_detail(ev["id"], "bn")
    assert det_bn_after["short_title"] == "Pieverse লকড"

    # Category hide check: hiding binance_web3 suppresses public Pre-TGE alerts!
    w3_cat = await db.get_category_by_key("binance_web3")
    await db.set_category_visibility(int(w3_cat["id"]), False)
    bot.sent_messages.clear()
    st_pre = next(c for c in parse_announcement_to_candidates(*_PRETGE_FIXTURE_SENTIO) if c.event_type == "pre_tge")
    await svc2.ingest_candidate(st_pre, now_utc=t_before, notify=True)
    assert bot.sent_messages == []

    # Verify db/schema.sql includes all 3 Pre-TGE notification kinds
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    for kind_k in ("pre_tge_commit_started", "pre_tge_commit_ended", "pre_tge_allocation"):
        assert f"'{kind_k}'" in raw_sql
