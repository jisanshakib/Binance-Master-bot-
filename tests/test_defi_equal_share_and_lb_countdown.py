"""Tests for v1.17.0: RWA Earn bug fix, DeFi detection/enrichment, per-session card,
equal-share priority (detect, ⭐ list pin, card highlight, priority & material-change alerts),
and live leaderboard notification countdown (regular + final, BN + EN).
"""

from __future__ import annotations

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
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase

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

    # List button label states 'একটি session-এ সমান ভাগ' / 'Equal share in one session'
    lbl_bn = render_event_button_label(ev, det_bn, "bn")
    lbl_en = render_event_button_label(ev, det_en, "en")
    assert lbl_bn.startswith("⭐ ") and "একটি session-এ সমান ভাগ" in lbl_bn
    assert lbl_en.startswith("⭐ ") and "Equal share in one session" in lbl_en

    card_bn = render_event_detail(ev, det_bn, "bn", now_utc=NOW_RWA)
    card_en = render_event_detail(ev, det_en, "en", now_utc=NOW_RWA)

    # BN card: NO whole-event star; ⭐ appears ONLY on Plume FALX session, ZERO ⭐ on Ember / BlackOpal!
    assert "🌐 <b>RWA Earn — DeFi Event</b>" in card_bn
    assert "একটি session-এ সমান ভাগ (Plume FALX)" in card_bn
    assert "🟢 চলছে · শেষ হতে বাকি ৪৬ দিন" in card_bn
    assert "শেষ ২৯ জানুয়ারি ২০২৭" in card_bn or "শেষ ৩০ জানুয়ারি ২০২৭" in card_bn
    assert "💰 মোট reward <b>$1,000,000</b>" in card_bn
    assert "<b>Session 1: Ember + Bitwise</b>" in card_bn
    assert "⭐ <b>Session 1" not in card_bn
    assert "🪙 কমপক্ষে 100 USDC · 🎁 300,000 USDC ভাগ" in card_bn
    assert "<b>Session 2: Plume BlackOpal</b>" in card_bn
    assert "⭐ <b>Session 2" not in card_bn
    assert "🪙 কমপক্ষে 100 USDT" in card_bn
    assert "⭐ <b>Session 3: Plume FALX — সবার জন্য সমান ভাগ!</b>" in card_bn
    assert card_bn.count("⭐") == 1
    assert "⚠️ মূলধন সুরক্ষিত নয়" in card_bn
    assert "অফিসিয়াল লিংক" in card_bn
    assert "Not published" not in card_bn
    assert "প্রকাশিত হয়নি" not in card_bn

    # EN mirror: ⭐ ONLY on Plume FALX section!
    assert "Equal share in one session (Plume FALX)" in card_en
    assert "🟢 Running · Ends in 46d" in card_en
    assert "💰 Total reward <b>$1,000,000</b>" in card_en
    assert "<b>Session 1: Ember + Bitwise</b>" in card_en
    assert "⭐ <b>Session 1" not in card_en
    assert "<b>Session 2: Plume BlackOpal</b>" in card_en
    assert "⭐ <b>Session 2" not in card_en
    assert "⭐ <b>Session 3: Plume FALX — Equal Share for Everyone!</b>" in card_en
    assert card_en.count("⭐") == 1
    assert "🪙 Min 100 USDC · 🎁 300,000 USDC pool" in card_en
    assert "⚠️ Principal is NOT protected" in card_en
    assert "Official Link" in card_en
    assert "Not published" not in card_en

    # Priority notification MUST name Plume FALX specifically and NOT star Ember / BlackOpal!
    notif_bn = render_defi_equal_share_notification(ev, det_bn, "bn", now_utc=NOW_RWA)
    notif_en = render_defi_equal_share_notification(ev, det_en, "en", now_utc=NOW_RWA)
    assert "Plume FALX" in notif_bn and "একটি session-এ সমান ভাগ" in notif_bn
    assert "Ember" not in notif_bn and "BlackOpal" not in notif_bn
    assert "Plume FALX" in notif_en and "Equal share in one session" in notif_en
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

    # Case B: Wrongly ended date on auto-ingest -> NEVER published as ended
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
    assert act_end == "needs_review"
    assert ev_end is not None and ev_end["needs_review"] is True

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
    assert "Equal Share for Everyone!" in bot.sent_messages[0]["text"]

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
    assert "⭐" in u7001_msgs[0] and "সবার জন্য সমান ভাগ!" in u7001_msgs[0]
    assert "সমান ভাগে রিওয়ার্ড" in u7001_msgs[0]
    assert "⭐" in u7002_msgs[0] and "Equal Share for Everyone!" in u7002_msgs[0]
    assert "equal share" in u7002_msgs[0].lower()
    # Second message is the normal DeFi event (NO equal-share star claim!)
    assert "Aave Proportional Vault" in u7002_msgs[1]
    assert "Equal Share for Everyone!" not in u7002_msgs[1]

    # C. Browse DeFi list pins equal-share event at TOP with ⭐ (even though normal ends sooner!)
    sub = await db.get_subcategory_by_key("defi_event")
    assert sub is not None
    ctx = FakeContext(bot=bot, bot_data={"db": db, "owner_id": OWNER_ID})
    upd = FakeUpdate(7002, text="DeFi")
    await browse_handlers.show_subcategory(upd, ctx, sub["id"])
    reply = upd.effective_message.replies[-1]
    kb = reply["reply_markup"]
    btn_labels = [btn.text for row in kb.keyboard for btn in row]
    assert btn_labels[0].startswith("⭐ Venus Equal Share")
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
    assert "⭐ <b>সবার জন্য সমান ভাগ!</b>" in eq_card_bn
    assert "অন-চেইন অনুমান" in eq_card_bn
    assert "$10,000" in eq_card_bn
    assert "⭐ <b>Equal Share for Everyone!</b>" in eq_card_en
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
    # Seed the exact broken 1-day ended RWA Earn row that existed before v1.15.0/v1.17.0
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
# 7. Version Bump (v1.17.0) & Single Idempotent db/schema.sql
# ---------------------------------------------------------------------------


def test_version_bump_v1160_and_single_schema_sql_defi_kind() -> None:
    assert BOT_VERSION == "1.17.0"
    assert HealthState().build_payload()["version"] == "1.17.0"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 1.17.0" in raw_sql[:400]
    assert raw_sql.count("'defi_equal_share_update'") == 2
