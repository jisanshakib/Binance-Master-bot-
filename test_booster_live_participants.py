"""Tests for v1.18.0: Booster Campaign live participant system, verified eligible vs joined,
slot remaining math, slot-low/full/claim alerts, decrease/failure stale guard, update frequency
telemetry, Web3 Booster vs Pre-TGE separation & in-place migration, and Pending Review gate.
"""

from __future__ import annotations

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
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase

REPO_ROOT = Path(__file__).resolve().parents[1]
OWNER_ID = 990001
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
    await db.ensure_owner(OWNER_ID)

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

    ctx = FakeContext(bot=bot, bot_data={"db": db, "owner_id": OWNER_ID, "checkers": {"booster": checker}})
    upd_adm = FakeUpdate(OWNER_ID, text="Stats")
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
    ctx = FakeContext(bot=bot, bot_data={"db": db, "owner_id": OWNER_ID})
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
    assert "🌟 <b>Project Z Exclusive Pre-TGE" in render_event_detail(moved, det_p, "en", now_utc=NOW_REF)
    assert "🌟 <b>Project Z Exclusive Pre-TGE" in render_event_detail(moved, det_p, "bn", now_utc=NOW_REF)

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
# 4. Version Bump (v1.18.0) & Single Idempotent db/schema.sql
# ---------------------------------------------------------------------------


def test_version_bump_v1170_and_single_schema_sql_booster_and_pre_tge() -> None:
    assert BOT_VERSION == "1.18.0"
    assert HealthState().build_payload()["version"] == "1.18.0"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 1.18.0" in raw_sql[:400]
    assert raw_sql.count("'pre_tge'") >= 3
    assert raw_sql.count("'booster_slots_low'") == 2
    assert raw_sql.count("'booster_slots_full'") == 2
    assert raw_sql.count("'booster_claim_ending'") == 2
    assert raw_sql.count("'booster'") >= 4
