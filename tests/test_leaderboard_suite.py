"""Consolidated Leaderboard Extraction, Instant Notify, Light Probe, USDT Value, Short Notify, Next-Probe, and Event ID Setup tests."""

from __future__ import annotations


# ===========================================================================
# Section 1: test_leaderboard_extraction.py
# ===========================================================================

import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.checkers.announcements import (
    _extract_body_text,
    _extract_landing_url,
    parse_announcement_to_candidate,
)
from bot.checkers.http_client import FetchError, OfficialBinanceClient
from bot.checkers.leaderboard import (
    GROWTH_PAAS_SUMMARY_URL,
    LeaderboardChecker,
    _AFTER_1000_COMPUTE_CACHE,
    _AFTER_1000_RAW_BY_HASH,
    calculate_after_1000_stats,
    compute_leaderboard_aggregates,
    fetch_growth_paas_leaderboard,
    try_extract_main_resource_id_from_html,
)
from bot.formatting import (
    format_reward_estimate,
    format_usd_amount,
    render_event_detail,
)
from bot.handlers.admin import handle_admin_action, handle_admin_text_input
from bot.services.error_log import ErrorLogService
from bot.services.events import EventService
from bot.services.notify import NotificationService
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase
from tests.test_acceptance import NOW_REF, SEASON_16_ANNOUNCEMENT
from tests.test_spot_suite import SEASON_15_SENT_ANNOUNCEMENT

SCI_NOTATION_RE = re.compile(r"\b\d+(?:\.\d+)?[eE][+-]\d+\b")


def _make_growth_paas_rows(
    total: int,
    resource_id: int,
    *,
    after_1000_vol: Decimal = Decimal("520.25"),
    add_tied_ranks: bool = False,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for i in range(1, total + 1):
        seq = i
        # Inject realistic tied ranks (e.g. rank 1005 appears twice with distinct optInId, like live S15/S16)
        if add_tied_ranks and i == 1006:
            seq = 1005
        vol = (
            Decimal("500000") - Decimal(i) * Decimal("100")
            if i <= 1000
            else after_1000_vol
        )
        rows.append(
            {
                "resourceId": resource_id,
                "sequence": seq,
                "userId": f"{10 + (i % 89)}****{10 + (i % 89)}",
                "nickName": f"Tr***{i}",
                "tradingVolume": float(vol),
                "rewardCount": 80000 if i == 1 else 0,
                "optInId": f"opt-{resource_id}-{i}",
            }
        )
    return rows


@pytest.mark.asyncio
async def test_growth_paas_multipage_pagination_dedup_tied_ranks_and_tier_cutoffs() -> None:
    """Multi-page POST pagination (pageSize=100) deduplicates overlaps, preserves tied ranks, and computes exact Decimal totals."""
    rid = 100048550
    all_rows = _make_growth_paas_rows(
        1150, rid, after_1000_vol=Decimal("525.50"), add_tied_ranks=True
    )
    updated_ms = 1797098399000  # 2026-12-12 17:59:59 UTC / 23:59:59 Dhaka
    seen_pages: list[int] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == GROWTH_PAAS_SUMMARY_URL
        body = json.loads(request.content.decode("utf-8"))
        assert body["resourceId"] == rid
        assert body["pageSize"] == 100
        page_idx = int(body["pageIndex"])
        seen_pages.append(page_idx)
        start = (page_idx - 1) * 100
        page_slice = list(all_rows[start : start + 100])
        # Inject an overlapping duplicate row from previous page to verify deduplication!
        if page_idx == 2 and page_slice:
            page_slice.insert(0, dict(all_rows[99]))
        return httpx.Response(
            200,
            json={
                "code": "000000",
                "success": True,
                "data": {
                    "eligibleUserCount": 1150,
                    "eligibleTradingVolume": 99999999.5,
                    "updatedTime": updated_ms,
                    "resourceSummaryList": {
                        "total": 1150,
                        "data": page_slice,
                    },
                },
            },
        )

    client = OfficialBinanceClient()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), follow_redirects=False
    )
    try:
        res = await fetch_growth_paas_leaderboard(client, rid, page_delay_range=(0.0, 0.0))
    finally:
        await client.close()

    assert res is not None
    assert sorted(seen_pages) == list(range(1, 13))
    assert res.ranked_total == 1150
    assert res.after_1000_count == 150  # Tied rank at 1005 preserved via optInId!
    assert res.after_1000_total_volume == Decimal("150") * Decimal("525.50")
    assert res.binance_updated_at == datetime(2026, 12, 12, 17, 59, 59, tzinfo=timezone.utc)
    assert len(res.top_10) == 10
    assert res.top_10[0]["rank"] == 1
    assert set(res.tier_cutoffs.keys()) == {"20", "50", "200", "1000"}
    assert res.tier_cutoffs["1000"] == "400000"


@pytest.mark.asyncio
async def test_missing_page_aborts_whole_snapshot_and_keeps_last_good_data() -> None:
    """If ANY pagination page fails, abort the ENTIRE snapshot (no partial sum), keep last good snapshot, log error."""
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    svc = EventService(db=db, error_log=err_log)
    cand = parse_announcement_to_candidate(
        "spot-s15-partial",
        "Spot Trading Tournament Season 15: Trade to Share Up to 8,000,000 SENT Token Vouchers",
        SEASON_15_SENT_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert ev is not None
    await db.update_event_fields(ev["id"], {"status": "running"})
    ok, _ = await svc.admin_edit_field(1, ev["id"], "leaderboard_resource_id", None, "100048550")
    assert ok is True
    ev = await db.get_event(ev["id"])

    # Seed one valid prior snapshot (last good data)
    good_ts = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    lb_seed = LeaderboardChecker(http_client=None, db=db, notifier=None, error_log=err_log)
    assert await lb_seed.process_snapshot(
        ev,
        top_10=[{"rank": 1, "user_masked": "wh***1", "volume": "500000", "reward": "80000"}],
        total_participants=1545,
        total_volume=Decimal("10000000"),
        ranked_total=1545,
        after_1000_count=545,
        after_1000_total_volume=Decimal("286246.85"),
        binance_updated_at=good_ts,
        resource_id=100048550,
    ) is True
    good_snap = await db.get_latest_leaderboard(ev["id"])
    assert good_snap is not None

    # Now simulate page 1 succeeding (total=1250 -> 13 pages) while page 5 fails with HTTP 500
    all_rows = _make_growth_paas_rows(1250, 100048550)

    def _fail_page_5(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        page_idx = int(body["pageIndex"])
        if page_idx == 5:
            return httpx.Response(500, text="Internal Server Error")
        start = (page_idx - 1) * 100
        return httpx.Response(
            200,
            json={
                "code": "000000",
                "success": True,
                "data": {
                    "eligibleUserCount": 1250,
                    "updatedTime": 1797100000000,
                    "resourceSummaryList": {
                        "total": 1250,
                        "data": all_rows[start : start + 100],
                    },
                },
            },
        )

    http_fail = OfficialBinanceClient()
    http_fail._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_fail_page_5), follow_redirects=False
    )
    try:
        lb = LeaderboardChecker(
            http_fail, db, notifier=None, error_log=err_log, page_delay_range=(0.0, 0.0)
        )
        changed = await lb.check_event(ev)
    finally:
        await http_fail.close()

    assert changed is False
    # Error logged under component="leaderboard"
    assert any(e["component"] == "leaderboard" for e in db.store.error_logs)
    # Last good snapshot & timestamp preserved untouched — NO partial sum, NO zeros!
    after_fail_snap = await db.get_latest_leaderboard(ev["id"])
    assert after_fail_snap["snapshot_hash"] == good_snap["snapshot_hash"]
    det_en = await db.get_event_detail(ev["id"], "en")
    en_card = render_event_detail(ev, det_en, "en", snapshot=after_fail_snap)
    assert "👥 After Top 1,000: <b>545 users</b>" in en_card
    assert "📈 Total volume: <b>$286,247</b>" in en_card
    assert "🕐 Data as of " in en_card and "18:00" in en_card
    assert "0 users" not in en_card
    assert "$0" not in en_card


@pytest.mark.asyncio
async def test_sprint_resource_id_polluting_main_response_is_rejected() -> None:
    """Rows belonging to a Sprint Round resourceId inside a Main query MUST fail the snapshot."""
    sprint_rows = _make_growth_paas_rows(20, 100048552)  # Sprint R1 id instead of Main 100048550

    def _sprint_mismatch(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "code": "000000",
                "success": True,
                "data": {
                    "eligibleUserCount": 20,
                    "updatedTime": 1797098399000,
                    "resourceSummaryList": {"total": 20, "data": sprint_rows},
                },
            },
        )

    client = OfficialBinanceClient()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_sprint_mismatch), follow_redirects=False
    )
    try:
        with pytest.raises(FetchError, match="Mismatched row resourceId"):
            await fetch_growth_paas_leaderboard(client, 100048550)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_decimal_math_season15_season16_and_under_1000_zero_volume_edge_cases() -> None:
    """Verify exact Decimal math for S15/S16 live numbers, <=1,000 ranked, and volume==0 edge cases."""
    # 1. Live Season 15 exact values: 545 users, $286,246.85, pool 1,600,000 SENT, cap 2,000 SENT
    s15_per_1000 = (Decimal("1600000") / Decimal("286246.85")) * Decimal("1000")
    assert format_reward_estimate(s15_per_1000) == "5,590"
    assert format_usd_amount(Decimal("286246.85")) == "$286,246.85"
    assert not SCI_NOTATION_RE.search(format_reward_estimate(s15_per_1000))

    # 2. Live Season 16 exact values: 407 users, $212,742.34, pool 80 BNB, cap 0.1 BNB
    s16_per_1000 = (Decimal("80") / Decimal("212742.34")) * Decimal("1000")
    assert format_reward_estimate(s16_per_1000) == "0.376"
    assert format_usd_amount(Decimal("212742.34")) == "$212,742.34"

    # 3. <= 1,000 ranked participants edge case (never divides by zero, never shows "0 users" or "$0")
    under_rows = _make_growth_paas_rows(640, 100048970)
    agg_under = compute_leaderboard_aggregates(
        under_rows, proportional_pool=Decimal("80"), token="BNB", cap_per_user=Decimal("0.1")
    )
    assert agg_under["status"] == "under_1000"
    assert agg_under["ranked_total"] == 640
    assert agg_under["after_1000_count"] == 0
    assert agg_under["reward_per_1000"] is None
    assert calculate_after_1000_stats(under_rows, Decimal("80"), "BNB") is None

    db = InMemoryDatabase()
    svc = EventService(db=db)
    cand = parse_announcement_to_candidate(
        "spot-s16-under1000",
        "Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    lb = LeaderboardChecker(http_client=None, db=db, notifier=None)
    await lb.process_snapshot(
        ev,
        top_10=[{"rank": 1, "user_masked": "wh***1", "volume": "500000", "reward": "4"}],
        total_participants=640,
        ranked_entries=under_rows,
        binance_updated_at=datetime(2026, 12, 12, 17, 59, tzinfo=timezone.utc),
    )
    snap = await db.get_latest_leaderboard(ev["id"])
    det_en = await db.get_event_detail(ev["id"], "en")
    det_bn = await db.get_event_detail(ev["id"], "bn")

    en_card = render_event_detail(ev, det_en, "en", snapshot=snap)
    bn_card = render_event_detail(ev, det_bn, "bn", snapshot=snap)
    assert "👥 After Top 1,000: not yet (<b>640</b> ranked)" in en_card
    assert "👥 Top 1,000-এর পরে: এখনো শুরু হয়নি (<b>৬৪০</b> র‍্যাংকড)" in bn_card
    assert "0 users" not in en_card
    assert "$0" not in en_card
    assert "not published" not in en_card

    # 4. Volume == 0 for ranks > 1000 edge case: no ZeroDivisionError, returns None
    zero_vol_rows = [
        {"rank": 1001, "user_masked": "a***1", "volume": "0"},
        {"rank": 1002, "user_masked": "a***2", "volume": 0},
    ]
    agg_zero = compute_leaderboard_aggregates(
        zero_vol_rows, proportional_pool=Decimal("80"), token="BNB"
    )
    assert agg_zero["status"] == "zero_volume"
    assert agg_zero["reward_per_1000"] is None
    assert calculate_after_1000_stats(zero_vol_rows, Decimal("80"), "BNB") is None


@pytest.mark.asyncio
async def test_hash_change_notifies_once_and_persists_across_worker_restart() -> None:
    """Hash change -> 1 notification; same hash -> 0; clearing memory cache simulates restart & still renders from DB."""
    db = InMemoryDatabase()
    await db.upsert_user(501, "alice")
    await db.set_user_language(501, "en")
    await db.upsert_user(502, "bob")
    await db.set_user_language(502, "bn")
    bot = FakeBot()
    notifier = NotificationService(bot=bot, db=db)
    cache = BotCache()
    svc = EventService(db=db, cache=cache)

    cand = parse_announcement_to_candidate(
        "spot-s15-notify",
        "Spot Trading Tournament Season 15: Trade to Share Up to 8,000,000 SENT Token Vouchers",
        SEASON_15_SENT_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    await db.update_event_fields(ev["id"], {"status": "running"})
    await svc.admin_edit_field(1, ev["id"], "leaderboard_resource_id", None, "100048550")
    ev = await db.get_event(ev["id"])

    state = {"after_vol": Decimal("520.00")}

    def _dynamic_lb(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        page_idx = int(body["pageIndex"])
        rows = _make_growth_paas_rows(1050, 100048550, after_1000_vol=state["after_vol"])
        start = (page_idx - 1) * 100
        return httpx.Response(
            200,
            json={
                "code": "000000",
                "success": True,
                "data": {
                    "eligibleUserCount": 1050,
                    "eligibleTradingVolume": 5000000,
                    "updatedTime": 1797098399000,
                    "resourceSummaryList": {"total": 1050, "data": rows[start : start + 100]},
                },
            },
        )

    client = OfficialBinanceClient()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_dynamic_lb), follow_redirects=False
    )
    try:
        lb = LeaderboardChecker(
            client, db, notifier=notifier, cache=cache, page_delay_range=(0.0, 0.0)
        )
        # First poll -> changed -> 1 broadcast (2 users)
        assert await lb.check_event(ev) is True
        assert len(bot.sent_messages) == 2

        # Second poll with identical data -> unchanged -> 0 new notifications
        assert await lb.check_event(ev) is False
        assert len(bot.sent_messages) == 2

        # Simulate worker restart: wipe ALL in-memory leaderboard caches
        _AFTER_1000_RAW_BY_HASH.clear()
        _AFTER_1000_COMPUTE_CACHE.clear()

        snap = await db.get_latest_leaderboard(ev["id"])
        det_en = await db.get_event_detail(ev["id"], "en")
        det_bn = await db.get_event_detail(ev["id"], "bn")
        en_card = render_event_detail(ev, det_en, "en", snapshot=snap)
        bn_card = render_event_detail(ev, det_bn, "bn", snapshot=snap)

        # 50 users * $520 = $26,000; 1,600,000 / 26,000 * 1,000 = 61,538.46 -> ~61,538 SENT
        assert "👥 After Top 1,000: <b>50 users</b>" in en_card
        assert "📈 Total volume: <b>$26,000</b>" in en_card
        assert "🎁 Per 1,000 volume: <b>~61,538 SENT</b>" in en_card
        assert "🔒 Cap: 2,000 SENT" in en_card
        assert "🕐 Data as of " in en_card and "23:59" in en_card
        assert "👥 Top 1,000-এর পরে: <b>50 জন</b> · Rank 1,001-এর volume: <b>$520</b>" in bn_card
        assert "📈 মোট volume: <b>$26,000</b>" in bn_card
        assert "🎁 প্রতি 1,000 volume-এ: <b>~61,538 SENT</b>" in bn_card
        assert "🔒 Cap: 2,000 SENT" in bn_card
        assert "🕐 " in bn_card and "রাত ১১:৫৯-এর হিসাব" in bn_card
        assert not SCI_NOTATION_RE.search(en_card)
        assert not SCI_NOTATION_RE.search(bn_card)

        # Third poll with changed after-1,000 volume -> hash changes -> 1 new broadcast
        state["after_vol"] = Decimal("600.00")
        assert await lb.check_event(ev) is True
        assert len(bot.sent_messages) == 4
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_landing_url_extraction_from_cms_ast_and_http_202_or_200_html_handling() -> None:
    """CMS AST derives landing URL; HTTP 202 WAF logs cleanly (no bypass); HTTP 200 extracts Main resourceId only."""
    cms_detail = {
        "body": json.dumps(
            {
                "node": "root",
                "child": [
                    {
                        "node": "element",
                        "tag": "p",
                        "child": [
                            {"node": "text", "text": "Join "},
                            {
                                "node": "element",
                                "tag": "a",
                                "attr": {
                                    "href": "https://www.%suffixOrigin%/%locale%/activity/trading-competition/spot-altcoin-festival-wave-SIGN-R1"
                                },
                                "child": [{"node": "text", "text": "Spot Trading Tournament"}],
                            },
                        ],
                    }
                ],
            }
        )
    }
    body_text = _extract_body_text(cms_detail)
    landing = _extract_landing_url(cms_detail, body_text)
    assert (
        landing
        == "https://www.binance.com/en/activity/trading-competition/spot-altcoin-festival-wave-SIGN-R1"
    )

    cand = parse_announcement_to_candidate(
        "s16-cms-land",
        "Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
        SEASON_16_ANNOUNCEMENT,
        landing_url=landing,
    )
    assert cand is not None
    assert cand.leaderboard_url == landing
    assert cand.detail_en["extra_json"]["landing_url"] == landing

    # Test Main-only HTML extraction ignores Sprint Round 1/2 resourceIds
    html_200 = (
        '<script id="__APP_DATA">'
        + json.dumps(
            {
                "modules": [
                    {"name": "Sprint Round 1", "type": "ADVANCED_LEADERBOARD", "resourceId": 100048972},
                    {"name": "Sprint Round 2", "type": "ADVANCED_LEADERBOARD", "resourceId": 100048974},
                    {"name": "Main-Reward", "type": "ADVANCED_LEADERBOARD", "resourceId": 100048970},
                ]
            }
        )
        + "</script>"
    )
    assert try_extract_main_resource_id_from_html(html_200) == 100048970

    # Test HTTP 202 WAF challenge on landing page logs error cleanly without bypassing
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    svc = EventService(db=db, error_log=err_log)
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    await db.update_event_fields(ev["id"], {"status": "running"})

    def _waf_202(request: httpx.Request) -> httpx.Response:
        return httpx.Response(202, text="", headers={"x-amzn-waf-action": "challenge"})

    http_202 = OfficialBinanceClient()
    http_202._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_waf_202), follow_redirects=False
    )
    try:
        lb = LeaderboardChecker(http_202, db, notifier=None, error_log=err_log)
        changed = await lb.check_event(ev)
    finally:
        await http_202.close()

    assert changed is False
    assert any(
        e["component"] == "leaderboard" and "202" in e["error_message"]
        for e in db.store.error_logs
    )


@pytest.mark.asyncio
async def test_step_3a_admin_manual_after_1000_entry_and_bn_en_card_rendering() -> None:
    """Step 3a fallback: admin pastes count | volume via Reply Keyboard, bot calculates per-1,000 & stamps admin-entered."""
    db = InMemoryDatabase()
    owner_id = 900001
    await db.ensure_owner(owner_id)
    await db.upsert_user(owner_id, "owner")
    await db.set_user_language(owner_id, "en")
    cache = BotCache()
    svc = EventService(db=db, cache=cache)

    cand = parse_announcement_to_candidate(
        "spot-s15-manual",
        "Spot Trading Tournament Season 15: Trade to Share Up to 8,000,000 SENT Token Vouchers",
        SEASON_15_SENT_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert ev is not None

    bot = FakeBot()
    ctx = FakeContext(
        bot,
        {
            "db": db,
            "event_service": svc,
            "cache": cache,
            "owner_id": owner_id,
        },
    )

    # 1. Admin opens "📊 Set After-1,000 Stats" button on Spot event
    upd_ask = FakeUpdate(user_id=owner_id, username="owner", text="📊 Set After-1,000 Stats")
    await handle_admin_action(
        upd_ask,
        ctx,
        session={},
        action_obj={"action": "adm_after1000_ask", "event_id": ev["id"]},
    )
    assert any(
        "after_1000_count | total_volume_usd" in r["text"]
        for r in upd_ask.effective_message.replies
    )

    # 2. Invalid zero value is refused cleanly
    upd_bad = FakeUpdate(user_id=owner_id, username="owner", text="545 | 0")
    await handle_admin_text_input(
        upd_bad,
        ctx,
        session={"screen": "adm_after1000_input", "state_json": {"event_id": ev["id"]}},
    )
    assert any("greater than 0" in r["text"] for r in upd_bad.effective_message.replies)

    # 3. Valid paste: "545 | $286,246.85 | 1545"
    upd_ok = FakeUpdate(user_id=owner_id, username="owner", text="545 | $286,246.85 | 1545")
    await handle_admin_text_input(
        upd_ok,
        ctx,
        session={"screen": "adm_after1000_input", "state_json": {"event_id": ev["id"]}},
    )
    assert any("5,590 SENT" in r["text"] for r in upd_ok.effective_message.replies)
    assert any(a["action"] == "set_after_1000_manual" for a in db.store.audit_log)

    # 4. Both EN and BN short cards show all 3 numbers + admin-entered timestamp (even with snapshot=None!)
    det_en = await db.get_event_detail(ev["id"], "en")
    det_bn = await db.get_event_detail(ev["id"], "bn")
    en_card = render_event_detail(ev, det_en, "en", snapshot=None)
    bn_card = render_event_detail(ev, det_bn, "bn", snapshot=None)

    assert "👥 After Top 1,000: <b>545 users</b>" in en_card
    assert "📈 Total volume: <b>$286,247</b>" in en_card
    assert "🎁 Per 1,000 volume: <b>~5,590 SENT</b>" in en_card
    assert "🔒 Cap: 2,000 SENT" in en_card
    assert "(admin)" in en_card

    assert "👥 Top 1,000-এর পরে: <b>৫৪৫ জন</b>" in bn_card
    assert "📈 মোট volume: <b>$286,247</b>" in bn_card
    assert "🎁 প্রতি 1,000 volume-এ: <b>~5,590 SENT</b>" in bn_card
    assert "🔒 Cap: 2,000 SENT" in bn_card
    assert "(অ্যাডমিন)" in bn_card


# ===========================================================================
# Section 2: test_leaderboard_instant_notify.py
# ===========================================================================

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.checkers.http_client import OfficialBinanceClient
from bot.checkers.leaderboard import (
    LeaderboardChecker,
    LeaderboardFetchResult,
    LightProbeSignal,
    fetch_light_probe_signal,
)
from bot.config import BOT_VERSION, DEFAULT_LEADERBOARD_PROBE_SECONDS, Settings, load_settings
from bot.db import Database
from bot.handlers import admin as admin_handlers
from bot.health import HealthState
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from bot.services.prices import TokenPriceService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    InMemoryStore,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
OWNER_ID = 555001
USER_BN = 555002
USER_EN = 555003
TEST_BOT_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
TEST_DB_URL = "postgresql://postgres.projref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"


def _spot_candidate(now_utc: datetime, rid: int = 100048970) -> EventCandidate:
    return EventCandidate(
        source="binance_announcement",
        source_event_id=f"spot-inst-{rid}",
        event_type="spot_tournament",
        start_at=now_utc - timedelta(days=2),
        end_at=now_utc + timedelta(days=4),
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url=f"https://www.binance.com/en/support/announcement/detail/spot-inst-{rid}",
        leaderboard_url=f"https://www.binance.com/bapi/growth/v1/friendly/growth-paas/resource/summary/list?resourceId={rid}",
        detail_en={
            "title": "Binance Spot Trading Tournament Season 16",
            "short_title": "Spot Tournament S16",
            "how_to_join": "Join and trade.",
            "reward_text": "400 BNB",
            "rank_table_json": [
                {"rank_range": "1-1000", "reward": "320 BNB", "amount": "320", "token": "BNB", "note": ""},
                {
                    "rank_range": "All remaining eligible",
                    "reward": "80 BNB",
                    "amount": "80",
                    "token": "BNB",
                    "note": "proportional share capped at 0.1 BNB per user",
                },
            ],
            "extra_json": {
                "season": "Season 16",
                "pairs": ["BNB/USDT"],
                "min_volume": "$500",
                "leaderboard_resource_id": rid,
                "leaderboard_resource_id_verified": True,
            },
        },
    )


# ---------------------------------------------------------------------------
# 1. Scheduler Independence Audit + Zero Delay Under Price 418 / Slow Backoff
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_independence_and_zero_delay_under_price_418_or_slow_gemini(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify bot/main.py uses a dedicated leaderboard_scheduler (coalesce=False, misfire_grace_time=30,
    no shared checker_sem) and slow/418 price backoff NEVER delays same-cycle probe + notify."""
    main_src = (REPO_ROOT / "bot" / "main.py").read_text(encoding="utf-8")
    assert "leaderboard_scheduler = AsyncIOScheduler" in main_src
    assert 'id="leaderboard_probe"' in main_src
    assert "coalesce=False" in main_src
    assert "misfire_grace_time=30" in main_src
    assert 'id="price_refresh"' in main_src
    assert "lb_checker.run_probe_cycle" in main_src

    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

    # Price client hangs for 5s on Binance GCP (simulating severe price backoff/slowness)
    async def _slow_price_refresh(*args: Any, **kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(5.0)
        return {}

    price_svc = TokenPriceService(http_client=None, cache=cache)
    monkeypatch.setattr(price_svc, "refresh_tokens", _slow_price_refresh)

    now_dt = datetime(2026, 12, 13, 17, 2, 0, tzinfo=timezone.utc)
    stamp_dt = datetime(2026, 12, 13, 16, 59, 0, tzinfo=timezone.utc)

    notifier = NotificationService(db=db, bot=bot, cache=cache, price_service=price_svc)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    ev, _ = await svc.ingest_candidate(_spot_candidate(now_dt), now_utc=now_dt, notify=False)
    assert ev is not None

    async def _fast_probe(_http: Any, rid: int) -> LightProbeSignal:
        return LightProbeSignal(
            resource_id=rid,
            updated_at=stamp_dt,
            eligible_user_count=1500,
            list_total=1500,
            total_volume=Decimal("900000"),
        )

    async def _fast_full(self_lb: Any, event: dict[str, Any], detail: Any = None) -> LeaderboardFetchResult:
        return LeaderboardFetchResult(
            top_10=[{"rank": 1, "user_masked": "aa***1", "volume": "$500,000", "reward": "4 BNB"}],
            total_participants=1500,
            total_volume=Decimal("1250000"),
            ranked_total=1500,
            after_1000_count=500,
            after_1000_total_volume=Decimal("250000"),
            binance_updated_at=stamp_dt,
            eligible_user_count=1500,
            list_total=1500,
            resource_id=100048970,
            source="growth_paas",
        )

    monkeypatch.setattr("bot.checkers.leaderboard.fetch_light_probe_signal", _fast_probe)
    monkeypatch.setattr(LeaderboardChecker, "fetch_official_leaderboard", _fast_full)

    lb = LeaderboardChecker(
        http_client=None,
        db=db,
        notifier=notifier,
        cache=cache,
        price_service=price_svc,
        stagger_max_seconds=0,
    )

    # Probe + full fetch + notify must finish well under 1.5s even while price refresh sleeps 5.0s!
    t0 = asyncio.get_running_loop().time()
    summary = await lb.run_probe_cycle(stagger=False, now_utc=now_dt)
    elapsed = asyncio.get_running_loop().time() - t0
    assert elapsed < 1.5, f"Probe cycle was blocked by slow price refresh ({elapsed:.2f}s)"
    assert summary["updated"] == 1
    assert len(bot.sent_messages) == 1


# ---------------------------------------------------------------------------
# 2. All 3 Signal Variants (updatedTime OR count OR total volume) + Same-Cycle Notify
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_signal_variants_timestamp_count_and_total_volume_trigger_same_cycle_notify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify changes in updatedTime, count, OR total volume (even with same stamp & count) all trigger full fetch + notify."""
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")

    t0 = datetime(2026, 12, 13, 17, 0, 0, tzinfo=timezone.utc)
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)
    ev, _ = await svc.ingest_candidate(_spot_candidate(t0), now_utc=t0, notify=False)
    assert ev is not None

    # Test real fetch_light_probe_signal volume extraction from sample rows
    def _mock_probe_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "updatedTime": 1797181140000,  # 2026-12-13T16:59:00Z = 22:59 Dhaka
                    "eligibleUserCount": 1474,
                    "resourceSummaryList": {
                        "total": 1474,
                        "list": [
                            {"rank": 1, "amount": "500000"},
                            {"rank": 2, "amount": "250000"},
                        ],
                    },
                },
            },
        )

    http = OfficialBinanceClient()
    await http._client.aclose()
    http._client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_probe_handler))
    try:
        sig_real = await fetch_light_probe_signal(http, 100048970)
        assert sig_real.total_volume == Decimal("750000")
        assert sig_real.eligible_user_count == 1474
        assert sig_real.updated_at == datetime(2026, 12, 13, 16, 59, 0, tzinfo=timezone.utc)
    finally:
        await http.close()

    # Now drive 4 cycles: (1) initial, (2) timestamp-only change, (3) count-only change, (4) total_volume-only change
    state: dict[str, Any] = {
        "stamp": datetime(2026, 12, 13, 16, 59, 0, tzinfo=timezone.utc),
        "count": 1474,
        "vol": Decimal("750000"),
        "after_vol": Decimal("250000"),
    }

    async def _probe_fn(_h: Any, rid: int) -> LightProbeSignal:
        return LightProbeSignal(
            resource_id=rid,
            updated_at=state["stamp"],
            eligible_user_count=state["count"],
            list_total=state["count"],
            total_volume=state["vol"],
        )

    async def _full_fn(self_lb: Any, event: dict[str, Any], detail: Any = None) -> LeaderboardFetchResult:
        a_cnt = state["count"] - 1000
        return LeaderboardFetchResult(
            top_10=[{"rank": 1, "user_masked": "aa***1", "volume": f"${state['vol']}", "reward": "4 BNB"}],
            total_participants=state["count"],
            total_volume=state["vol"] + state["after_vol"],
            ranked_total=state["count"],
            after_1000_count=a_cnt,
            after_1000_total_volume=state["after_vol"],
            binance_updated_at=state["stamp"],
            eligible_user_count=state["count"],
            list_total=state["count"],
            resource_id=100048970,
            source="growth_paas",
        )

    monkeypatch.setattr("bot.checkers.leaderboard.fetch_light_probe_signal", _probe_fn)
    monkeypatch.setattr(LeaderboardChecker, "fetch_official_leaderboard", _full_fn)

    lb = LeaderboardChecker(http_client=None, db=db, notifier=notifier, stagger_max_seconds=0)

    # 1. Initial fetch -> notifies (1)
    assert (await lb.run_probe_cycle(stagger=False, now_utc=t0))["updated"] == 1
    assert len(bot.sent_messages) == 1

    # 1b. Unchanged -> 0 notifies
    assert (await lb.run_probe_cycle(stagger=False, now_utc=t0 + timedelta(minutes=5)))["updated"] == 0
    assert len(bot.sent_messages) == 1

    # 2. ONLY updatedTime changes (+ corresponding after_vol) -> notifies (2)
    state["stamp"] = state["stamp"] + timedelta(minutes=10)
    state["after_vol"] = Decimal("260000")
    assert (await lb.run_probe_cycle(stagger=False, now_utc=t0 + timedelta(minutes=10)))["updated"] == 1
    assert len(bot.sent_messages) == 2

    # 3. ONLY count changes (same stamp & probe vol) -> notifies (3)
    state["count"] = 1480
    state["after_vol"] = Decimal("265000")
    assert (await lb.run_probe_cycle(stagger=False, now_utc=t0 + timedelta(minutes=15)))["updated"] == 1
    assert len(bot.sent_messages) == 3

    # 4. ONLY total_volume changes (EXACT same stamp & count!) -> notifies (4)
    state["vol"] = Decimal("820000")
    state["after_vol"] = Decimal("280000")
    assert (await lb.run_probe_cycle(stagger=False, now_utc=t0 + timedelta(minutes=20)))["updated"] == 1
    assert len(bot.sent_messages) == 4


# ---------------------------------------------------------------------------
# 3. Startup/Deploy Catch-Up Immediate Notify + Hash Dedupe
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_catchup_notifies_changed_and_unnotified_snapshots_with_hash_dedupe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup catch-up compares stored signal & notifies changed OR previously-unnotified snapshot immediately (deduped by hash)."""
    store = InMemoryStore()
    db = InMemoryDatabase(store=store)
    bot = FakeBot()
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

    t0 = datetime(2026, 12, 13, 17, 2, 0, tzinfo=timezone.utc)
    old_stamp = datetime(2026, 12, 13, 15, 59, 0, tzinfo=timezone.utc)
    new_stamp = datetime(2026, 12, 13, 16, 59, 0, tzinfo=timezone.utc)  # 22:59 Dhaka

    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)
    ev, _ = await svc.ingest_candidate(_spot_candidate(t0), now_utc=t0, notify=False)
    assert ev is not None

    # Seed stored DB snapshot from 1 hour earlier (old_stamp, already notified)
    lb_old = LeaderboardChecker(http_client=None, db=db, notifier=None)
    await lb_old.process_snapshot(
        ev,
        [{"rank": 1, "user_masked": "aa***1", "volume": "$400,000", "reward": "4 BNB"}],
        total_participants=1400,
        total_volume=Decimal("900000"),
        ranked_total=1400,
        after_1000_count=400,
        after_1000_total_volume=Decimal("200000"),
        binance_updated_at=old_stamp,
        resource_id=100048970,
        eligible_user_count=1400,
        list_total=1400,
    )
    snap_old = await db.get_latest_leaderboard(ev["id"])
    assert snap_old is not None
    await db.log_notification(ev["id"], "leaderboard", snap_old["snapshot_hash"], 1, 0)

    # Restarted worker runs startup catch-up while Binance already published new_stamp (22:59 Dhaka)
    async def _live_probe(_h: Any, rid: int) -> LightProbeSignal:
        return LightProbeSignal(
            resource_id=rid,
            updated_at=new_stamp,
            eligible_user_count=1474,
            list_total=1474,
            total_volume=Decimal("950000"),
        )

    async def _live_full(self_lb: Any, event: dict[str, Any], detail: Any = None) -> LeaderboardFetchResult:
        return LeaderboardFetchResult(
            top_10=[{"rank": 1, "user_masked": "aa***1", "volume": "$500,000", "reward": "4 BNB"}],
            total_participants=1474,
            total_volume=Decimal("1204394"),
            ranked_total=1474,
            after_1000_count=474,
            after_1000_total_volume=Decimal("254394"),
            binance_updated_at=new_stamp,
            eligible_user_count=1474,
            list_total=1474,
            resource_id=100048970,
            source="growth_paas",
        )

    monkeypatch.setattr("bot.checkers.leaderboard.fetch_light_probe_signal", _live_probe)
    monkeypatch.setattr(LeaderboardChecker, "fetch_official_leaderboard", _live_full)

    db_restart = InMemoryDatabase(store=store)
    notifier_restart = NotificationService(db=db_restart, bot=bot)
    lb_restart = LeaderboardChecker(http_client=None, db=db_restart, notifier=notifier_restart, stagger_max_seconds=0)
    res_cu = await lb_restart.run_startup_catchup_probe()
    assert res_cu["updated"] == 1
    assert len(bot.sent_messages) == 1
    assert "৪৭৪ জন" in bot.sent_messages[0]["text"]

    # Second startup catch-up with same snapshot -> deduped (0 duplicates!)
    res_cu2 = await lb_restart.run_startup_catchup_probe()
    assert res_cu2["updated"] == 0
    assert len(bot.sent_messages) == 1

    # Case B: Simulate a crash where snapshot WAS saved to DB but NEVER logged/sent in notifications_log
    store.notifications_log.clear()
    bot.sent_messages.clear()
    lb_restart2 = LeaderboardChecker(http_client=None, db=InMemoryDatabase(store=store), notifier=notifier_restart)
    res_cu3 = await lb_restart2.run_startup_catchup_probe()
    assert res_cu3["updated"] == 1
    assert len(bot.sent_messages) == 1  # Un-notified snapshot caught up and notified!
    # Re-run again -> deduped by hash!
    res_cu4 = await lb_restart2.run_startup_catchup_probe()
    assert res_cu4["updated"] == 0
    assert len(bot.sent_messages) == 1


# ---------------------------------------------------------------------------
# 4. Timezone Fixture (22:59 Dhaka -> 23:02 Dhaka), Delay Metrics, INFO Logs & Admin Stats
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delay_metrics_timezone_fixture_structured_info_log_and_admin_stats(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify 22:59 Dhaka (16:59 UTC) -> 23:02 Dhaka (17:02 UTC) = 180s delay, structured INFO log
    (UTC + Dhaka, zero secrets), legacy LEADERBOARD_POLL_SECONDS warning, and missing columns warning."""
    assert BOT_VERSION == "2.2.5"
    assert HealthState().build_payload()["version"] == "2.2.5"
    assert "leaderboard_poll_seconds" not in Settings.model_fields

    # Verify load_settings ignores legacy LEADERBOARD_POLL_SECONDS=3600 and records warning value
    env_keys = ("BOT_TOKEN", "OWNER_TELEGRAM_ID", "DATABASE_URL", "LEADERBOARD_PROBE_SECONDS", "LEADERBOARD_POLL_SECONDS")
    saved = {k: os.environ.get(k) for k in env_keys}
    try:
        os.environ["BOT_TOKEN"] = TEST_BOT_TOKEN
        os.environ["OWNER_TELEGRAM_ID"] = str(OWNER_ID)
        os.environ["DATABASE_URL"] = TEST_DB_URL
        os.environ.pop("LEADERBOARD_PROBE_SECONDS", None)
        os.environ["LEADERBOARD_POLL_SECONDS"] = "3600"
        loaded_settings = load_settings(env_file=None)
        assert loaded_settings.leaderboard_probe_seconds == DEFAULT_LEADERBOARD_PROBE_SECONDS == 300
        assert loaded_settings.legacy_leaderboard_poll_env_value == "3600"
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    db = InMemoryDatabase()
    db.missing_columns = ["categories.is_visible", "notifications_log.suppressed"]
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

    # Live evidence timezone fixture: Binance stamp 22:59 Dhaka (16:59:00 UTC); probed & notified 23:02 Dhaka (17:02:00 UTC)
    stamp_utc = datetime(2026, 12, 13, 16, 59, 0, tzinfo=timezone.utc)
    probe_utc = datetime(2026, 12, 13, 17, 2, 0, tzinfo=timezone.utc)

    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)
    ev, _ = await svc.ingest_candidate(_spot_candidate(probe_utc), now_utc=probe_utc, notify=False)
    assert ev is not None

    async def _probe_tz(_h: Any, rid: int) -> LightProbeSignal:
        return LightProbeSignal(
            resource_id=rid,
            updated_at=stamp_utc,
            eligible_user_count=1474,
            list_total=1474,
            total_volume=Decimal("900000"),
        )

    async def _full_tz(self_lb: Any, event: dict[str, Any], detail: Any = None) -> LeaderboardFetchResult:
        return LeaderboardFetchResult(
            top_10=[{"rank": 1, "user_masked": "aa***1", "volume": "$500,000", "reward": "4 BNB"}],
            total_participants=1474,
            total_volume=Decimal("1154394"),
            ranked_total=1474,
            after_1000_count=474,
            after_1000_total_volume=Decimal("254394"),
            binance_updated_at=stamp_utc,
            eligible_user_count=1474,
            list_total=1474,
            resource_id=100048970,
            source="growth_paas",
        )

    monkeypatch.setattr("bot.checkers.leaderboard.fetch_light_probe_signal", _probe_tz)
    monkeypatch.setattr(LeaderboardChecker, "fetch_official_leaderboard", _full_tz)

    lb = LeaderboardChecker(http_client=None, db=db, notifier=notifier, probe_interval_seconds=300)
    with caplog.at_level(logging.INFO, logger="bot.checkers.leaderboard"):
        await lb.run_probe_cycle(stagger=False, now_utc=probe_utc)
        # Second unchanged probe also emits structured INFO log!
        await lb.run_probe_cycle(stagger=False, now_utc=probe_utc + timedelta(minutes=5))

    metrics = lb.get_last_delay_metrics()
    assert metrics["binance_stamp"] == "2026-12-13T16:59:00+00:00"
    assert metrics["probe_time"] == "2026-12-13T17:02:00+00:00"
    assert metrics["detected_time"] == "2026-12-13T17:02:00+00:00"
    assert metrics["notify_time"] == "2026-12-13T17:02:00+00:00"
    assert metrics["stamp_to_notify_seconds"] == 180.0
    assert metrics["detect_to_notify_seconds"] == 0.0

    info_lines = [r.getMessage() for r in caplog.records if "leaderboard_probe" in r.getMessage()]
    assert any(
        "stamp_utc=2026-12-13T16:59:00Z" in ln
        and "stamp_dhaka=2026-12-13 22:59:00+06" in ln
        and "count=1474" in ln
        and "changed=y" in ln
        and "action=full_fetch_and_notified" in ln
        for ln in info_lines
    )
    assert any("changed=n" in ln and "action=noop" in ln for ln in info_lines)
    for ln in info_lines:
        assert TEST_BOT_TOKEN not in ln and "pw@" not in ln

    # Admin Stats displays effective probe interval, last notify delay, legacy env warning, and missing schema warning
    ctx = FakeContext(
        bot,
        {
            "db": db,
            "settings": loaded_settings,
            "checkers": {"leaderboard": lb},
        },
    )
    upd = FakeUpdate(OWNER_ID)
    await admin_handlers._show_admin_stats(upd, ctx)
    stats_text = upd.effective_message.replies[-1]["text"]
    assert "300s</b> (5m)" in stats_text
    assert "stamp→notify <b>180.0s</b>" in stats_text
    assert "LEADERBOARD_POLL_SECONDS=3600" in stats_text
    assert "categories.is_visible" in stats_text
    assert "db/schema.sql" in stats_text


# ---------------------------------------------------------------------------
# 5. Missing Schema Columns Graceful Fallback & Notification Error Does Not Pause Probe
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_schema_columns_fallback_and_notify_error_does_not_pause_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing schema columns must NOT break notifications, and a notify error must NOT pause leaderboard probing."""
    # Verify Database missing-column tracking helpers directly
    real_db = Database(TEST_DB_URL)
    assert real_db._has_column("categories", "is_visible") is True
    real_db._record_missing_column("categories", "is_visible")
    assert real_db._has_column("categories", "is_visible") is False
    assert "categories.is_visible" in real_db.missing_columns
    assert Database._is_undefined_column_error(RuntimeError('column c.is_visible does not exist'))

    # Simulate DB raising UndefinedColumn on get_subcategory AND log_notification -> broadcast STILL delivers!
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")

    now_dt = datetime(2026, 12, 13, 17, 5, 0, tzinfo=timezone.utc)
    svc = EventService(db=db)
    ev, _ = await svc.ingest_candidate(_spot_candidate(now_dt), now_utc=now_dt, notify=False)
    assert ev is not None

    async def _broken_get_subcat(_sub_id: int) -> Any:
        raise RuntimeError("column c.is_visible does not exist")

    async def _broken_log_notif(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("column suppressed of relation notifications_log does not exist")

    monkeypatch.setattr(db, "get_subcategory", _broken_get_subcat)
    monkeypatch.setattr(db, "log_notification", _broken_log_notif)

    notifier = NotificationService(db=db, bot=bot)
    sent, failed = await notifier.notify_leaderboard_update(
        ev,
        "hash_fallback_ok",
        [{"rank": 1, "user_masked": "aa***1", "volume": "$100,000", "reward": "4 BNB"}],
        binance_updated_at=now_dt - timedelta(minutes=2),
        after_1000_count=100,
        after_1000_total_volume=Decimal("50000"),
        ranked_total=1100,
    )
    assert sent == 1 and failed == 0
    assert len(bot.sent_messages) == 1

    # Even if notifier itself throws an unexpected error, LeaderboardChecker saves snapshot & does NOT pause 30m!
    async def _exploding_notify(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated transient telegram error")

    monkeypatch.setattr(notifier, "notify_leaderboard_update", _exploding_notify)
    lb = LeaderboardChecker(http_client=None, db=db, notifier=notifier)
    ok = await lb.process_snapshot(
        ev,
        [{"rank": 1, "user_masked": "aa***1", "volume": "$200,000", "reward": "4 BNB"}],
        total_participants=1200,
        total_volume=Decimal("300000"),
        ranked_total=1200,
        after_1000_count=200,
        after_1000_total_volume=Decimal("100000"),
        binance_updated_at=now_dt,
        resource_id=100048970,
    )
    assert ok is True
    assert ev["id"] not in lb._probe_paused_until_mono


# ===========================================================================
# Section 3: test_leaderboard_light_probe.py
# ===========================================================================

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from bot.cache import BotCache
from bot.checkers.http_client import FetchError
from bot.checkers.leaderboard import (
    GROWTH_PAAS_SUMMARY_URL,
    LIGHT_PROBE_FALLBACK_PAGE_SIZE,
    LIGHT_PROBE_PAGE_SIZE,
    LeaderboardChecker,
    assign_staggered_probe_offsets,
    clear_after_1000_cache,
    fetch_light_probe_signal,
)
from bot.config import (
    DEFAULT_LEADERBOARD_PROBE_SECONDS,
    MIN_LEADERBOARD_PROBE_SECONDS,
    Settings,
    load_settings,
)
from bot.formatting import render_event_detail
from bot.handlers import admin as admin_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    InMemoryStore,
)

_2_OWNER_ID = 920001
_2_USER_EN = 920010
_2_USER_BN = 920011
NOW = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)
_2_TEST_BOT_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
_2_TEST_DB_URL = (
    "postgresql://postgres.projref:SuperSecretPw"
    "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
)


def _settings(probe_s: int = 300) -> Settings:
    return Settings(
        bot_token=_2_TEST_BOT_TOKEN,
        owner_telegram_id=_2_OWNER_ID,
        database_url=_2_TEST_DB_URL,
        leaderboard_probe_seconds=probe_s,
    )


def _spot_cand(slug: str, season: int, resource_id: int | None = None) -> EventCandidate:
    extra: dict[str, Any] = {
        "season": f"Season {season}",
        "pairs": ["ETH/USDC", "SIGN/USDT"],
        "min_volume": "500 USD",
        "landing_url": f"https://www.binance.com/en/activity/trading-competition/{slug}",
        "proportional_pool_amount": "80",
        "proportional_pool_token": "BNB",
        "proportional_cap_per_user": "0.1",
    }
    if resource_id is not None:
        extra["leaderboard_resource_id"] = resource_id
        extra["leaderboard_resource_id_verified"] = True
    ranks = [
        {"rank_range": "1st-1000th", "reward": "320 BNB", "amount": "320", "token": "BNB", "note": ""},
        {
            "rank_range": "Remaining eligible",
            "reward": "80 BNB",
            "amount": "80",
            "token": "BNB",
            "note": "proportional, capped at 0.1 BNB",
        },
    ]
    return EventCandidate(
        source="binance_announcement",
        source_event_id=slug,
        event_type="spot_tournament",
        start_at=NOW - timedelta(days=2),
        end_at=NOW + timedelta(days=4),
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url=f"https://www.binance.com/en/support/announcement/detail/{slug}",
        leaderboard_url=(
            f"{GROWTH_PAAS_SUMMARY_URL}?resourceId={resource_id}"
            if resource_id is not None
            else None
        ),
        detail_en={
            "title": f"Binance Spot Trading Tournament Season {season}",
            "short_title": f"Spot Tournament S{season}",
            "how_to_join": "1. Join\n2. Trade",
            "reward_text": "400 BNB",
            "rank_table_json": ranks,
            "extra_json": dict(extra),
        },
        detail_bn={
            "title": f"বাইন্যান্স স্পট ট্রেডিং টুর্নামেন্ট সিজন {season}",
            "short_title": f"স্পট টুর্নামেন্ট S{season}",
            "how_to_join": "১. যোগ দিন\n২. ট্রেড করুন",
            "reward_text": "400 BNB",
            "rank_table_json": ranks,
            "extra_json": dict(extra),
        },
    )


def _rows_for_page(resource_id: int, total: int, page: int, size: int, after_vol: float = 1000.0) -> list[dict[str, Any]]:
    start = (page - 1) * size + 1
    end = min(total, page * size)
    out: list[dict[str, Any]] = []
    for seq in range(start, end + 1):
        vol = max(2000.0, 500_000.0 - seq * 300.0) if seq <= 1000 else after_vol
        out.append(
            {
                "optInId": f"opt_{resource_id}_{seq}",
                "sequence": seq,
                "nickName": f"u***{seq}",
                "tradingVolume": f"{vol:.2f}",
                "rewardCount": "1",
                "resourceId": resource_id,
            }
        )
    return out


class ProbeStubHttp:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def post_json(
        self,
        url: str,
        json_body: dict[str, Any] | None = None,
        *,
        bypass_cache: bool = False,
        raise_on_error: bool = False,
    ) -> dict[str, Any] | None:
        body = dict(json_body or {})
        self.calls.append({"url": url, "body": body})
        return await self._handler(url, body)


async def _noop_sleep(_s: float) -> None:
    return None


@pytest.mark.asyncio
async def test_probe_unchanged_makes_one_small_request_no_full_fetch_write_or_notify() -> None:
    """When updatedTime + count match stored signal, probe makes EXACTLY 1 pageSize=10 request,
    writes 0 snapshots, and sends 0 notifications."""
    clear_after_1000_cache()
    db = InMemoryDatabase()
    await db.upsert_user(_2_USER_EN, "u_en")
    await db.set_user_language(_2_USER_EN, "en")
    bot = FakeBot()
    cache = BotCache()
    notifier = NotificationService(db=db, bot=bot, cache=cache)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    ev, _ = await svc.ingest_candidate(_spot_cand("spot-s16-probe", 16, 100048970), now_utc=NOW, notify=False)

    t1_ms = int(datetime(2026, 12, 13, 4, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)

    async def _handler(_url: str, body: dict[str, Any]) -> dict[str, Any]:
        rid = int(body["resourceId"])
        p = int(body["pageIndex"])
        sz = int(body["pageSize"])
        return {
            "success": True,
            "data": {
                "eligibleUserCount": 1200,
                "eligibleTradingVolume": "5000000",
                "updatedTime": t1_ms,
                "resourceSummaryList": {"total": 1200, "data": _rows_for_page(rid, 1200, p, sz)},
            },
        }

    http = ProbeStubHttp(_handler)
    lb = LeaderboardChecker(
        http, db, notifier=notifier, cache=cache, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0)
    )

    # First probe (no stored signal yet) -> triggers full fetch and populates stored signal
    first_res = await lb.probe_event(ev, now_utc=NOW)
    assert first_res == "updated"
    assert len(db.store.leaderboard_snapshots) == 1
    assert len(bot.sent_messages) == 1

    # Reset call log & messages; second probe sees SAME updatedTime + SAME count -> STOP after 1 tiny request!
    http.calls.clear()
    bot.sent_messages.clear()
    second_res = await lb.probe_event(ev, now_utc=NOW + timedelta(minutes=5))
    assert second_res == "unchanged"
    assert len(http.calls) == 1
    assert http.calls[0]["body"] == {
        "resourceId": 100048970,
        "pageIndex": 1,
        "pageSize": LIGHT_PROBE_PAGE_SIZE,
    }
    assert len(db.store.leaderboard_snapshots) == 1  # No new DB snapshot
    assert len(bot.sent_messages) == 0  # Zero notifications


@pytest.mark.asyncio
async def test_probe_signal_changed_runs_full_fetch_aggregates_saves_and_notifies_bn_en_once() -> None:
    """When updatedTime or count changes, probe triggers full pageSize=100 fetch, updates Spot card,
    and notifies opted-in BN & EN users ONCE with summary + leaderboard timestamp."""
    clear_after_1000_cache()
    db = InMemoryDatabase()
    await db.upsert_user(_2_USER_EN, "u_en")
    await db.set_user_language(_2_USER_EN, "en")
    await db.upsert_user(_2_USER_BN, "u_bn")
    await db.set_user_language(_2_USER_BN, "bn")
    bot = FakeBot()
    cache = BotCache()
    notifier = NotificationService(db=db, bot=bot, cache=cache)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    ev, _ = await svc.ingest_candidate(_spot_cand("spot-s16-sig", 16, 100048970), now_utc=NOW, notify=False)

    state = {
        "total": 1200,
        "updated_ms": int(datetime(2026, 12, 13, 4, 59, 59, tzinfo=timezone.utc).timestamp() * 1000),
        "after_vol": 1000.0,  # 200 * 1000 = $200,000 -> 80/200000*1000 = 0.4 BNB
    }

    async def _handler(_url: str, body: dict[str, Any]) -> dict[str, Any]:
        rid = int(body["resourceId"])
        p = int(body["pageIndex"])
        sz = int(body["pageSize"])
        return {
            "success": True,
            "data": {
                "eligibleUserCount": state["total"],
                "eligibleTradingVolume": "5000000",
                "updatedTime": state["updated_ms"],
                "resourceSummaryList": {
                    "total": state["total"],
                    "data": _rows_for_page(rid, state["total"], p, sz, after_vol=state["after_vol"]),
                },
            },
        }

    http = ProbeStubHttp(_handler)
    lb = LeaderboardChecker(
        http, db, notifier=notifier, cache=cache, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0)
    )

    assert await lb.probe_event(ev, now_utc=NOW) == "updated"
    bot.sent_messages.clear()
    http.calls.clear()

    # Binance refreshes hourly snapshot -> updatedTime & count change!
    state["total"] = 1250
    state["updated_ms"] = int(datetime(2026, 12, 13, 5, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)
    state["after_vol"] = 800.0  # 250 * 800 = $200,000 -> 0.4 BNB

    res = await lb.probe_event(ev, now_utc=NOW + timedelta(minutes=5))
    assert res == "updated"
    # First call was pageSize=10 probe; subsequent 13 calls were full pageSize=100 pagination
    assert http.calls[0]["body"]["pageSize"] == LIGHT_PROBE_PAGE_SIZE
    full_calls = [c for c in http.calls[1:] if c["body"]["pageSize"] == 100]
    assert len(full_calls) == 13
    assert len(db.store.leaderboard_snapshots) == 2

    # Notified both EN and BN opted-in users ONCE with locked Style A card + Dhaka time
    assert len(bot.sent_messages) == 2
    en_msg = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _2_USER_EN)
    bn_msg = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _2_USER_BN)
    assert "👥 After Top 1,000: <b>250 users</b> · Rank 1,001 volume: <b>$800</b>" in en_msg
    assert "📈 Total volume: <b>$200,000</b>" in en_msg
    assert "🕐 Data as of " in en_msg and "11:59" in en_msg
    assert "👥 Top 1,000-এর পরে: <b>250 জন</b> · Rank 1,001-এর volume: <b>$800</b>" in bn_msg
    assert "📈 মোট volume: <b>$200,000</b>" in bn_msg
    assert "🕐 " in bn_msg and "সকাল ১১:৫৯-এর হিসাব" in bn_msg

    # Card reflects latest After-1,000 numbers
    det_en = await db.get_event_detail(ev["id"], "en")
    snap = await db.get_latest_leaderboard(ev["id"])
    card = render_event_detail(ev, det_en, "en", snapshot=snap)
    assert "250 users" in card and "$200,000" in card and "~0.4 BNB" in card

    # Immediate next probe with same new signal -> unchanged, 0 notifications
    bot.sent_messages.clear()
    assert await lb.probe_event(ev, now_utc=NOW + timedelta(minutes=10)) == "unchanged"
    assert len(bot.sent_messages) == 0


@pytest.mark.asyncio
async def test_probe_page_size_10_rejected_falls_back_to_100() -> None:
    """If Binance rejects pageSize=10 with HTTP 400, light probe falls back cleanly to pageSize=100."""
    t_ms = int(NOW.timestamp() * 1000)

    async def _handler(_url: str, body: dict[str, Any]) -> dict[str, Any]:
        if int(body["pageSize"]) == 10:
            raise FetchError("HTTP error: illegal parameter", status_code=400)
        return {
            "success": True,
            "data": {
                "eligibleUserCount": 1400,
                "updatedTime": t_ms,
                "resourceSummaryList": {"total": 1400, "data": []},
            },
        }

    http = ProbeStubHttp(_handler)
    sig = await fetch_light_probe_signal(http, 100048970)
    assert sig.page_size_used == LIGHT_PROBE_FALLBACK_PAGE_SIZE
    assert sig.eligible_user_count == 1400
    assert sig.list_total == 1400
    assert [c["body"]["pageSize"] for c in http.calls] == [10, 100]


@pytest.mark.asyncio
async def test_stagger_two_events_probe_at_different_offsets_no_same_second_burst() -> None:
    """Season 15 and Season 16 get distinct deterministic stagger offsets (0..60s) and never fire together."""
    db = InMemoryDatabase()
    svc = EventService(db=db)
    ev15, _ = await svc.ingest_candidate(_spot_cand("spot-s15-stag", 15, 100048550), now_utc=NOW, notify=False)
    ev16, _ = await svc.ingest_candidate(_spot_cand("spot-s16-stag", 16, 100048970), now_utc=NOW, notify=False)
    # Also add one running Spot event WITHOUT Event ID -> must be skipped & counted!
    await svc.ingest_candidate(_spot_cand("spot-s17-noid", 17, None), now_utc=NOW, notify=False)

    offsets = assign_staggered_probe_offsets([ev15["id"], ev16["id"]], max_offset=60)
    assert 0 <= offsets[ev15["id"]] <= 60
    assert 0 <= offsets[ev16["id"]] <= 60
    assert offsets[ev15["id"]] != offsets[ev16["id"]]

    t_ms = int(NOW.timestamp() * 1000)
    sleep_delays: list[float] = []

    async def _rec_sleep(sec: float) -> None:
        sleep_delays.append(sec)

    async def _handler(_url: str, body: dict[str, Any]) -> dict[str, Any]:
        rid = int(body["resourceId"])
        return {
            "success": True,
            "data": {
                "eligibleUserCount": 500,
                "updatedTime": t_ms,
                "resourceSummaryList": {"total": 500, "data": _rows_for_page(rid, 500, int(body["pageIndex"]), int(body["pageSize"]))},
            },
        }

    http = ProbeStubHttp(_handler)
    lb = LeaderboardChecker(
        http,
        db,
        notifier=None,
        sleep_fn=_rec_sleep,
        page_delay_range=(0.0, 0.0),
        stagger_max_seconds=60,
    )
    # Pre-seed stored signals so only light probes run
    for ev_item in (ev15, ev16):
        lb._last_probe_signal[str(ev_item["id"])] = (
            datetime.fromtimestamp(t_ms / 1000.0, tz=timezone.utc).isoformat(),
            500,
            500,
        )

    summary = await lb.run_probe_cycle(stagger=True, now_utc=NOW)
    assert summary["probed"] == 2
    assert summary["missing_id_count"] == 1
    assert len(http.calls) == 2  # Exactly 1 probe per verified event; missing-ID event NOT probed!
    assert summary["offsets"][ev15["id"]] != summary["offsets"][ev16["id"]]
    # Non-zero stagger delays were passed to sleep_fn
    assert any(d > 0 for d in sleep_delays)


@pytest.mark.asyncio
async def test_probe_block_pauses_30min_keeps_last_good_and_logs_once_per_incident() -> None:
    """On 429/403/202/error, probe pauses for 30 min, keeps last good snapshot, and logs Error Log ONCE."""
    clear_after_1000_cache()
    db = InMemoryDatabase()
    err_svc = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=_2_OWNER_ID, secrets=())
    svc = EventService(db=db, error_log=err_svc)
    ev, _ = await svc.ingest_candidate(_spot_cand("spot-s16-blk", 16, 100048970), now_utc=NOW, notify=False)

    t_ms = int(NOW.timestamp() * 1000)
    fail_mode = {"on": False}

    async def _handler(_url: str, body: dict[str, Any]) -> dict[str, Any]:
        if fail_mode["on"]:
            raise FetchError("HTTP 429 rate limited", status_code=429)
        rid = int(body["resourceId"])
        return {
            "success": True,
            "data": {
                "eligibleUserCount": 1100,
                "updatedTime": t_ms,
                "resourceSummaryList": {"total": 1100, "data": _rows_for_page(rid, 1100, int(body["pageIndex"]), int(body["pageSize"]))},
            },
        }

    http = ProbeStubHttp(_handler)
    lb = LeaderboardChecker(
        http,
        db,
        notifier=None,
        error_log=err_svc,
        probe_block_pause_seconds=1800.0,
        sleep_fn=_noop_sleep,
        page_delay_range=(0.0, 0.0),
    )

    # Initial good snapshot
    assert await lb.probe_event(ev, now_mono=1000.0, now_utc=NOW) == "updated"
    last_good = await db.get_latest_leaderboard(ev["id"])
    assert last_good is not None and last_good["total_participants"] == 1100

    # Block hits -> pauses 30 min, keeps last good snapshot, logs 1 error
    fail_mode["on"] = True
    http.calls.clear()
    assert await lb.probe_event(ev, now_mono=1300.0, now_utc=NOW + timedelta(minutes=5)) == "blocked_paused"
    assert len(http.calls) == 1
    assert len(db.store.error_logs) == 1
    assert (await db.get_latest_leaderboard(ev["id"]))["snapshot_hash"] == last_good["snapshot_hash"]

    # 5 minutes later (still within 30 min pause) -> skipped with ZERO HTTP requests and ZERO new error logs!
    assert await lb.probe_event(ev, now_mono=1600.0, now_utc=NOW + timedelta(minutes=10)) == "skipped_paused"
    assert len(http.calls) == 1
    assert len(db.store.error_logs) == 1

    # 31 minutes later, if STILL failing -> attempts once, still does NOT spam a second error log for same incident!
    assert await lb.probe_event(ev, now_mono=3200.0, now_utc=NOW + timedelta(minutes=36)) == "blocked_paused"
    assert len(http.calls) == 2
    assert len(db.store.error_logs) == 1


@pytest.mark.asyncio
async def test_config_minimum_enforced_startup_catchup_admin_visibility_and_health() -> None:
    """Tests LEADERBOARD_PROBE_SECONDS minimum (>=120s), startup catch-up across restart,
    admin probe visibility (last probe/signal/fetch/next probe), and /healthz leaderboard status."""
    # 1. Config default 300, raise to 600 allowed, <120 clamped to 120
    assert _settings().leaderboard_probe_seconds == DEFAULT_LEADERBOARD_PROBE_SECONDS == 300
    assert _settings(600).leaderboard_probe_seconds == 600
    assert _settings(30).leaderboard_probe_seconds == MIN_LEADERBOARD_PROBE_SECONDS == 120

    # Also test load_settings env parsing
    import os
    old_env = {k: os.environ.get(k) for k in ("BOT_TOKEN", "OWNER_TELEGRAM_ID", "DATABASE_URL", "LEADERBOARD_PROBE_SECONDS")}
    try:
        os.environ["BOT_TOKEN"] = _2_TEST_BOT_TOKEN
        os.environ["OWNER_TELEGRAM_ID"] = str(_2_OWNER_ID)
        os.environ["DATABASE_URL"] = _2_TEST_DB_URL
        os.environ["LEADERBOARD_PROBE_SECONDS"] = "45"
        loaded = load_settings(env_file=None)
        assert loaded.leaderboard_probe_seconds == 120
        os.environ["LEADERBOARD_PROBE_SECONDS"] = "900"
        loaded_hi = load_settings(env_file=None)
        assert loaded_hi.leaderboard_probe_seconds == 900
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # 2. Startup catch-up across restart: worker 1 persists snapshot, worker 2 starts fresh and catches up
    store = InMemoryStore()
    db1 = InMemoryDatabase(store)
    await db1.ensure_owner(_2_OWNER_ID)
    await db1.upsert_user(_2_OWNER_ID, "owner")
    await db1.set_user_language(_2_OWNER_ID, "en")
    svc1 = EventService(db=db1)
    ev, _ = await svc1.ingest_candidate(_spot_cand("spot-s16-restart", 16, 100048970), now_utc=NOW, notify=False)
    await svc1.ingest_candidate(_spot_cand("spot-s17-missing", 17, None), now_utc=NOW, notify=False)

    t1_ms = int(datetime(2026, 12, 13, 4, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)

    async def _h_v1(_u: str, b: dict[str, Any]) -> dict[str, Any]:
        return {
            "success": True,
            "data": {
                "eligibleUserCount": 1150,
                "updatedTime": t1_ms,
                "resourceSummaryList": {"total": 1150, "data": _rows_for_page(int(b["resourceId"]), 1150, int(b["pageIndex"]), int(b["pageSize"]))},
            },
        }

    lb1 = LeaderboardChecker(ProbeStubHttp(_h_v1), db1, notifier=None, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))
    await lb1.run_startup_catchup_probe()
    assert len(store.leaderboard_snapshots) == 1

    # Simulated restart: brand new DB wrapper + brand new LeaderboardChecker on SAME store
    db2 = InMemoryDatabase(store)
    http2 = ProbeStubHttp(_h_v1)
    lb2 = LeaderboardChecker(http2, db2, notifier=None, probe_interval_seconds=300, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))
    summary = await lb2.run_startup_catchup_probe()
    # Resumed stored signal from DB extra_json -> unchanged in 1 tiny request!
    assert summary["probed"] == 1
    assert summary["signals"] == 0
    assert summary["missing_id_count"] == 1
    assert len(http2.calls) == 1
    assert http2.calls[0]["body"]["pageSize"] == 10

    # 3. Admin event screen shows last probe, last signal/change, last full fetch, next probe ~X min
    ctx = FakeContext(
        FakeBot(),
        {
            "db": db2,
            "cache": BotCache(),
            "settings": _settings(),
            "checkers": {"leaderboard": lb2},
        },
    )
    u_ev = FakeUpdate(_2_OWNER_ID)
    await admin_handlers._show_admin_event_actions(u_ev, ctx, ev["id"])
    ev_txt = u_ev.effective_message.replies[-1]["text"]
    assert "Last probe:" in ev_txt
    assert "Last signal/change:" in ev_txt
    assert "Last full fetch:" in ev_txt
    assert "Next probe:" in ev_txt and "min" in ev_txt

    # Admin stats counts missing Event IDs
    u_stats = FakeUpdate(_2_OWNER_ID)
    await admin_handlers._show_admin_stats(u_stats, ctx)
    assert "1</b> missing (not probed)" in u_stats.effective_message.replies[-1]["text"]

    # 4. /healthz payload reports leaderboard checker last_success_utc
    hs = HealthState(db=db2)
    hs.set_bot_polling(True)
    await hs.refresh_if_stale(force=True)
    payload = hs.build_payload()
    assert payload["status"] == "ok"
    assert "leaderboard" in payload["checkers"]
    assert payload["checkers"]["leaderboard"]["last_success_utc"] is not None


# ===========================================================================
# Section 4: test_leaderboard_notification_usdt_value.py
# ===========================================================================

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.cache import BotCache
from bot.config import BOT_VERSION
from bot.formatting import (
    render_event_ended_notification,
    render_leaderboard_notification_short,
    render_spot_countdown_alert,
    strip_html_to_plain_text,
)
from bot.health import HealthState
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from bot.services.prices import TokenPriceQuote, TokenPriceService
from tests.conftest import FakeBot, InMemoryDatabase

REPO_ROOT = Path(__file__).resolve().parent.parent
_3_USER_BN = 710001
_3_USER_EN = 710002


def _make_spot_event_and_details(
    *,
    token: str = "BNB",
    pool_total: str = "400",
    after_pool: str = "80",
    cap_text: str = "0.1",
    bn_translated_rank_table: bool = False,
) -> tuple[EventCandidate, dict[str, Any]]:
    start_at = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    end_at = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    stamp_utc = datetime(2026, 12, 13, 16, 59, tzinfo=timezone.utc)  # রাত ১০:৫৯ Dhaka

    en_rank_table = [
        {"rank_range": "1-1000", "reward": f"{int(Decimal(pool_total) - Decimal(after_pool))} {token}", "amount": str(int(Decimal(pool_total) - Decimal(after_pool))), "token": token, "note": ""},
        {
            "rank_range": "All remaining eligible",
            "reward": f"{after_pool} {token}",
            "amount": after_pool,
            "token": token,
            "note": f"proportional share capped at {cap_text} {token} per user",
        },
    ]
    bn_rank_table = (
        [
            {"rank_range": "১-১০০০", "reward": f"{int(Decimal(pool_total) - Decimal(after_pool))} {token}", "amount": str(int(Decimal(pool_total) - Decimal(after_pool))), "token": token, "note": ""},
            {
                "rank_range": "অবশিষ্ট সকল যোগ্য অংশগ্রহণকারী",
                "reward": f"{after_pool} {token}",
                "amount": after_pool,
                "token": token,
                "note": f"সর্বোচ্চ {cap_text} {token}",
            },
        ]
        if bn_translated_rank_table
        else en_rank_table
    )
    after_meta = {
        "after_1000_count": 738,
        "after_1000_total_volume": "487976",
        "ranked_total": 1738,
        "binance_updated_at": stamp_utc.isoformat(),
        "source": "growth_paas",
    }
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id=f"spot-usdt-{token}-{bn_translated_rank_table}",
        event_type="spot_tournament",
        start_at=start_at,
        end_at=end_at,
        prize_pool_text=f"{pool_total} {token}",
        prize_pool_amount=Decimal(pool_total),
        prize_token=token,
        official_url="https://www.binance.com/en/support/announcement/detail/spot-s16-usdt",
        detail_en={
            "title": "Binance Spot Trading Tournament Season 16",
            "short_title": "Spot Tournament S16",
            "how_to_join": "Join and trade.",
            "reward_text": f"{pool_total} {token}",
            "rank_table_json": en_rank_table,
            "extra_json": {
                "season": "Season 16",
                "pairs": [f"{token}/USDT"],
                "min_volume": "$500",
                "leaderboard_after_1000": dict(after_meta),
            },
        },
        detail_bn={
            "title": "বাইন্যান্স স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬",
            "short_title": "স্পট টুর্নামেন্ট S16",
            "how_to_join": "জয়েন করুন।",
            "reward_text": f"{pool_total} {token}",
            "rank_table_json": bn_rank_table,
            "extra_json": {
                "season": "Season 16",
                "pairs": [f"{token}/USDT"],
                "min_volume": "$500",
                "leaderboard_after_1000": dict(after_meta),
            },
        },
    )
    return cand, after_meta


@pytest.mark.asyncio
async def test_locked_style_a_usdt_value_bn_en_regular_final_countdown_and_ended_with_bn_translation() -> None:
    """Verify BN & EN fixtures for leaderboard update, final update, countdown, and ended summary — including translated BN rank table!"""
    assert BOT_VERSION == "2.2.5"
    assert HealthState().build_payload()["version"] == "2.2.5"

    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.upsert_user(_3_USER_BN, "u_bn")
    await db.set_user_language(_3_USER_BN, "bn")
    await db.upsert_user(_3_USER_EN, "u_en")
    await db.set_user_language(_3_USER_EN, "en")

    # 80 BNB / $487,976 * 1000 = 0.16394248... BNB; at $902.75/BNB -> $148.00, Cap 0.1 BNB -> $90.28
    price_svc = TokenPriceService(http_client=None, cache=cache)
    price_svc.set_quote("BNB", Decimal("902.75"), fetched_at=datetime.now(timezone.utc))

    notifier = NotificationService(db=db, bot=bot, cache=cache, price_service=price_svc)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    cand, _ = _make_spot_event_and_details(bn_translated_rank_table=True)
    ev, _ = await svc.ingest_candidate(cand, now_utc=datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc), notify=False)
    assert ev is not None

    stamp_utc = datetime(2026, 12, 13, 16, 59, tzinfo=timezone.utc)  # রাত ১০:৫৯ Dhaka / 22:59 Dhaka

    # 1. Regular Leaderboard Update (BN + EN, including translated BN rank table!)
    await notifier.notify_leaderboard_update(
        ev,
        "hash_reg_1",
        [{"rank": 1, "user_masked": "aa***1", "volume": "$500,000", "reward": "4 BNB"}],
        binance_updated_at=stamp_utc,
        after_1000_count=738,
        after_1000_total_volume=Decimal("487976"),
        ranked_total=1738,
        is_final=False,
    )
    bn_reg = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_BN)
    en_reg = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN)

    assert "🏆 <b>Season 16 লিডারবোর্ড আপডেট</b>" in bn_reg
    assert "👥 Top 1,000-এর পরে: <b>৭৩৮ জন</b>" in bn_reg
    assert "📈 মোট volume: <b>$487,976</b>" in bn_reg
    assert "🎁 প্রতি 1,000 volume-এ: <b>~0.1639 BNB ≈ $148.00</b>" in bn_reg
    assert "🔒 Cap: 0.1 BNB ≈ $90.28" in bn_reg
    assert "🕐 " in bn_reg and "রাত ১০:৫৯-এর হিসাব" in bn_reg
    assert "📢" in bn_reg
    assert "https://" not in strip_html_to_plain_text(bn_reg)

    assert "🏆 <b>Season 16 Leaderboard Updated</b>" in en_reg
    assert "👥 After Top 1,000: <b>738 users</b>" in en_reg
    assert "📈 Total volume: <b>$487,976</b>" in en_reg
    assert "🎁 Per 1,000 volume: <b>~0.1639 BNB ≈ $148.00</b>" in en_reg
    assert "🔒 Cap: 0.1 BNB ≈ $90.28" in en_reg
    assert "🕐 Data as of " in en_reg and "22:59" in en_reg
    assert "📢" in en_reg

    # 2. Final Leaderboard Update (BN + EN)
    bot.sent_messages.clear()
    await notifier.notify_leaderboard_update(
        ev,
        "hash_final_1",
        [{"rank": 1, "user_masked": "aa***1", "volume": "$500,000", "reward": "4 BNB"}],
        binance_updated_at=stamp_utc,
        after_1000_count=738,
        after_1000_total_volume=Decimal("487976"),
        ranked_total=1738,
        is_final=True,
    )
    bn_fin = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_BN)
    en_fin = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN)
    assert "🏆 <b>Season 16 Final Leaderboard Update</b>" in bn_fin
    assert "🎁 প্রতি 1,000 volume-এ: <b>~0.1639 BNB ≈ $148.00</b>" in bn_fin
    assert "🔒 Cap: 0.1 BNB ≈ $90.28" in bn_fin
    assert "🎁 Per 1,000 volume: <b>~0.1639 BNB ≈ $148.00</b>" in en_fin
    assert "🔒 Cap: 0.1 BNB ≈ $90.28" in en_fin

    # 3. Ending Countdown (BN + EN)
    bot.sent_messages.clear()
    await notifier.notify_spot_countdown(
        ev, 60, now_utc=datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)
    )
    bn_cd = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_BN)
    en_cd = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN)
    assert "≈ $148.00" in bn_cd and "🔒 Cap: 0.1 BNB ≈ $90.28" in bn_cd
    assert "≈ $148.00" in en_cd and "🔒 Cap: 0.1 BNB ≈ $90.28" in en_cd

    # 4. Event Ended Summary (BN + EN — shows ≈ $ on prize pool AND final per-1,000 / cap amounts!)
    bot.sent_messages.clear()
    await notifier.notify_event_ended(ev, now_utc=datetime(2026, 12, 16, 10, 1, tzinfo=timezone.utc))
    bn_end = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_BN)
    en_end = next(m["text"] for m in bot.sent_messages if m["chat_id"] == _3_USER_EN)
    assert "💰 প্রাইজ পুল: <b>400 BNB ≈ $361,100.00</b>" in bn_end
    assert "🎁 প্রতি 1,000 volume-এ: <b>~0.1639 BNB ≈ $148.00</b>" in bn_end
    assert "🔒 Cap: 0.1 BNB ≈ $90.28" in bn_end
    assert "💰 Prize Pool: <b>400 BNB ≈ $361,100.00</b>" in en_end
    assert "🎁 Per 1,000 volume: <b>~0.1639 BNB ≈ $148.00</b>" in en_end
    assert "🔒 Cap: 0.1 BNB ≈ $90.28" in en_end


@pytest.mark.asyncio
async def test_stale_price_hides_usd_and_stablecoin_has_zero_duplicate_usd() -> None:
    """Verify stale/missing price hides ≈ $ across all 4 alert types, and stablecoin never duplicates $."""
    db = InMemoryDatabase()
    svc = EventService(db=db)
    cand_bnb, _ = _make_spot_event_and_details(token="BNB")
    ev_bnb, _ = await svc.ingest_candidate(cand_bnb, now_utc=datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc), notify=False)
    det_bnb_en = await db.get_event_detail(ev_bnb["id"], "en")
    det_bnb_bn = await db.get_event_detail(ev_bnb["id"], "bn")
    assert ev_bnb is not None and det_bnb_en is not None and det_bnb_bn is not None

    stale_q = TokenPriceQuote(
        token="BNB",
        symbol="BNBUSDT",
        price_usdt=Decimal("902.75"),
        fetched_at=datetime.now(timezone.utc) - timedelta(hours=2),
        is_stable=False,
        is_stale=True,
        source="binance_gcp",
    )
    stamp_utc = datetime(2026, 12, 13, 16, 59, tzinfo=timezone.utc)

    for q in (stale_q, None):
        reg = render_leaderboard_notification_short(
            ev_bnb, det_bnb_bn, "bn", binance_updated_at=stamp_utc,
            after_1000_count=738, after_1000_total_volume=Decimal("487976"),
            ranked_total=1738, price_quote=q,
        )
        fin = render_leaderboard_notification_short(
            ev_bnb, det_bnb_en, "en", binance_updated_at=stamp_utc,
            after_1000_count=738, after_1000_total_volume=Decimal("487976"),
            ranked_total=1738, price_quote=q, is_final=True,
        )
        cd = render_spot_countdown_alert(ev_bnb, det_bnb_en, "en", 60, price_quote=q)
        end = render_event_ended_notification(ev_bnb, det_bnb_en, "en", price_quote=q)
        for msg in (reg, fin, cd, end):
            assert "≈ $" not in msg
            assert "BNB" in msg

    # Stablecoin reward (USDT): shows ~$ / $ with ZERO duplicate '≈ $'!
    cand_usdt, _ = _make_spot_event_and_details(
        token="USDT", pool_total="50000", after_pool="10000", cap_text="500"
    )
    ev_u, _ = await svc.ingest_candidate(cand_usdt, now_utc=datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc), notify=False)
    det_u_en = await db.get_event_detail(ev_u["id"], "en")
    det_u_bn = await db.get_event_detail(ev_u["id"], "bn")
    assert ev_u is not None and det_u_en is not None and det_u_bn is not None

    stable_q = TokenPriceQuote(
        token="USDT", symbol=None, price_usdt=Decimal("1"),
        fetched_at=datetime.now(timezone.utc), is_stable=True, is_stale=False, source="stablecoin",
    )
    for msg in (
        render_leaderboard_notification_short(
            ev_u, det_u_bn, "bn", binance_updated_at=stamp_utc,
            after_1000_count=738, after_1000_total_volume=Decimal("487976"),
            ranked_total=1738, price_quote=stable_q,
        ),
        render_leaderboard_notification_short(
            ev_u, det_u_en, "en", binance_updated_at=stamp_utc,
            after_1000_count=738, after_1000_total_volume=Decimal("487976"),
            ranked_total=1738, price_quote=stable_q, is_final=True,
        ),
        render_event_ended_notification(ev_u, det_u_en, "en", price_quote=stable_q),
    ):
        assert "≈ $" not in msg
        assert "$20.49" in msg
        assert "🔒 Cap: $500" in msg


@pytest.mark.asyncio
async def test_notification_never_waits_for_price_fetch_and_main_keeps_cache_fresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Notifications must use last cached price immediately (ZERO refresh_tokens calls) and main.py keeps refresh < 300s TTL."""
    main_src = (REPO_ROOT / "bot" / "main.py").read_text(encoding="utf-8")
    assert "seconds=240" in main_src
    assert 'id="price_refresh"' in main_src
    assert "startup_price_warmup_task" in main_src

    db = InMemoryDatabase()
    bot = FakeBot()
    await db.upsert_user(_3_USER_EN, "u_en")
    await db.set_user_language(_3_USER_EN, "en")

    refresh_calls = 0

    async def _fail_if_called(*args: Any, **kwargs: Any) -> Any:
        nonlocal refresh_calls
        refresh_calls += 1
        raise AssertionError("Notification must NEVER trigger or wait on price refresh!")

    price_svc = TokenPriceService(http_client=None)
    price_svc.set_quote("BNB", Decimal("902.75"), fetched_at=datetime.now(timezone.utc))
    monkeypatch.setattr(price_svc, "refresh_tokens", _fail_if_called)

    notifier = NotificationService(db=db, bot=bot, price_service=price_svc)
    svc = EventService(db=db, notifier=notifier)
    cand, _ = _make_spot_event_and_details()
    ev, _ = await svc.ingest_candidate(cand, now_utc=datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc), notify=False)
    assert ev is not None

    await notifier.notify_leaderboard_update(
        ev,
        "hash_no_wait",
        [{"rank": 1, "user_masked": "aa***1", "volume": "$500,000", "reward": "4 BNB"}],
        binance_updated_at=datetime(2026, 12, 13, 16, 59, tzinfo=timezone.utc),
        after_1000_count=738,
        after_1000_total_volume=Decimal("487976"),
        ranked_total=1738,
    )
    assert refresh_calls == 0
    assert len(bot.sent_messages) == 1
    assert "≈ $148.00" in bot.sent_messages[0]["text"]


# ===========================================================================
# Section 5: test_leaderboard_short_notification.py
# ===========================================================================

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from telegram.error import BadRequest

from bot.cache import BotCache
from bot.checkers.leaderboard import (
    GROWTH_PAAS_SUMMARY_URL,
    LeaderboardChecker,
    clear_after_1000_cache,
)
from bot.formatting import (
    format_dhaka_time_short,
    format_official_hyperlink,
    render_event_detail,
    render_leaderboard_notification_short,
    strip_html_to_plain_text,
)
from bot.handlers import browse as browse_handlers
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
)

_4_OWNER_ID = 930001
_4_USER_EN = 930010
_4_USER_BN = 930011
USER_OFF = 930012
_4_NOW = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)
OFFICIAL_URL = "https://www.binance.com/en/support/announcement/detail/spot-s16-very-long-announcement-slug-2026"


def _spot_event_and_details(
    *,
    season: str = "Season 16",
    title_en: str = "Binance Spot Trading Tournament Season 16 — Trade ETH/USDC & SIGN/USDT to Share 400 BNB",
    official_url: str = OFFICIAL_URL,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    extra = {
        "season": season,
        "pairs": ["ETH/USDC", "SIGN/USDT"],
        "min_volume": "500 USD",
        "proportional_pool_amount": "80",
        "proportional_pool_token": "BNB",
        "proportional_cap_per_user": "0.1",
        "leaderboard_resource_id": 100048970,
        "leaderboard_resource_id_verified": True,
    }
    ev = {
        "id": "00000000-0000-0000-0000-000000000099",
        "event_type": "spot_tournament",
        "status": "running",
        "start_at": _4_NOW - timedelta(days=3),
        "end_at": _4_NOW + timedelta(days=4),
        "prize_pool_text": "400 BNB",
        "prize_pool_amount": Decimal("400"),
        "prize_token": "BNB",
        "official_url": official_url,
        "updated_at": _4_NOW,
    }
    ranks = [
        {"rank_range": "1st-1000th", "reward": "320 BNB", "amount": "320", "token": "BNB", "note": ""},
        {
            "rank_range": "Remaining eligible",
            "reward": "80 BNB",
            "amount": "80",
            "token": "BNB",
            "note": "proportional, capped at 0.1 BNB",
        },
    ]
    det_en = {
        "title": title_en,
        "short_title": "Spot Tournament S16",
        "how_to_join": "1. Join\n2. Trade",
        "rank_table_json": ranks,
        "extra_json": dict(extra),
    }
    det_bn = {
        "title": "বাইন্যান্স স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬ — ৪০০ BNB প্রাইজ পুল",
        "short_title": "স্পট টুর্নামেন্ট S16",
        "how_to_join": "১. যোগ দিন\n২. ট্রেড করুন",
        "rank_table_json": ranks,
        "extra_json": dict(extra),
    }
    return ev, det_en, det_bn


def test_short_leaderboard_card_exact_bn_and_en_format_stats_no_raw_url_no_top1() -> None:
    """Verify exact <=5-line EN and BN card format, Decimal comma stats, Dhaka time, and zero raw URL."""
    clear_after_1000_cache()
    ev, det_en, det_bn = _spot_event_and_details()
    # 01:59 UTC == 07:59 Asia/Dhaka -> EN: "07:59 Dhaka", BN: "সকাল ৭:৫৯ Dhaka"
    upd_utc = datetime(2026, 12, 13, 1, 59, 59, tzinfo=timezone.utc)
    # 80 / 227253 * 1000 = 0.352030556... -> ~0.352 BNB (cap 0.1)
    vol = Decimal("227253.18")

    en_html = render_leaderboard_notification_short(
        ev,
        det_en,
        "en",
        binance_updated_at=upd_utc,
        received_at=upd_utc,
        after_1000_count=485,
        after_1000_total_volume=vol,
        ranked_total=1485,
        now_utc=upd_utc,
    )
    en_lines = en_html.splitlines()
    assert en_lines == [
        "🏆 <b>Season 16 Leaderboard Updated</b>",
        "🟢 Ends in 4d 4h 0m · Ends 17 Dec 12:00",
        "",
        "👥 After Top 1,000: <b>485 users</b>",
        "📈 Total volume: <b>$227,253</b>",
        "🎁 Per 1,000 volume: <b>~0.352 BNB</b>",
        "🔒 Cap: 0.1 BNB",
        "",
        "🕐 Data as of 07:59",
        f'📢 <a href="{OFFICIAL_URL}">Official Link</a>',
    ]

    # Visible text (HTML stripped) has ZERO raw URL, ZERO long title, ZERO Top 1, ZERO tier cutoffs/end date
    en_visible = strip_html_to_plain_text(en_html)
    assert "https://" not in en_visible
    assert "spot-s16-very-long" not in en_visible
    assert "ETH/USDC" not in en_visible
    assert "Open this event" not in en_visible
    assert "new Top 1" not in en_visible
    assert "E+" not in en_visible and "e+" not in en_visible

    bn_html = render_leaderboard_notification_short(
        ev,
        det_bn,
        "bn",
        binance_updated_at=upd_utc,
        received_at=upd_utc,
        after_1000_count=485,
        after_1000_total_volume=vol,
        ranked_total=1485,
        now_utc=upd_utc,
    )
    bn_lines = bn_html.splitlines()
    assert bn_lines == [
        "🏆 <b>Season 16 লিডারবোর্ড আপডেট</b>",
        "🟢 শেষ হতে বাকি ৪ দিন ৪ ঘণ্টা ০ মিনিট · শেষ ১৭ ডিসেম্বর দুপুর ১২:০০",
        "",
        "👥 Top 1,000-এর পরে: <b>৪৮৫ জন</b>",
        "📈 মোট volume: <b>$227,253</b>",
        "🎁 প্রতি 1,000 volume-এ: <b>~0.352 BNB</b>",
        "🔒 Cap: 0.1 BNB",
        "",
        "🕐 সকাল ৭:৫৯-এর হিসাব",
        f'📢 <a href="{OFFICIAL_URL}">অফিসিয়াল লিংক</a>',
    ]
    assert "https://" not in strip_html_to_plain_text(bn_html)


def test_short_card_unavailable_after_1000_uses_single_honest_line_and_html_escaping() -> None:
    """Unavailable after-1,000 data replaces the stat block with one honest line; HTML escaped safely."""
    clear_after_1000_cache()
    ev, det_en, det_bn = _spot_event_and_details(
        season="<b>Special & Promo</b>",
        official_url="https://evil.example.com/phish",  # Non-Binance URL must NOT become href!
    )
    upd_utc = datetime(2026, 12, 13, 14, 15, 0, tzinfo=timezone.utc)  # 20:15 Dhaka -> রাত ৮:১৫ Dhaka

    en_html = render_leaderboard_notification_short(
        ev, det_en, "en", binance_updated_at=upd_utc, received_at=upd_utc, now_utc=upd_utc
    )
    en_lines = en_html.splitlines()
    assert en_lines == [
        "🏆 <b>&lt;b&gt;Special &amp; Promo&lt;/b&gt; Leaderboard Updated</b>",
        "🟢 Ends in 3d 15h 45m · Ends 17 Dec 12:00",
        "",
        "👥 After Top 1,000: not published yet",
        "",
        "🕐 Data as of 20:15",
        "📢 Official Link",
    ]
    assert "evil.example.com" not in en_html

    bn_html = render_leaderboard_notification_short(
        ev, det_bn, "bn", binance_updated_at=upd_utc, received_at=upd_utc, now_utc=upd_utc
    )
    bn_lines = bn_html.splitlines()
    assert bn_lines == [
        "🏆 <b>&lt;b&gt;Special &amp; Promo&lt;/b&gt; লিডারবোর্ড আপডেট</b>",
        "🟢 শেষ হতে বাকি ৩ দিন ১৫ ঘণ্টা ৪৫ মিনিট · শেষ ১৭ ডিসেম্বর দুপুর ১২:০০",
        "",
        "👥 Top 1,000-এর পরে: এখনো প্রকাশিত হয়নি",
        "",
        "🕐 রাত ৮:১৫-এর হিসাব",
        "📢 অফিসিয়াল লিংক",
    ]

    # Also verify under_1000 honest line
    ev_ok, det_en_ok, _ = _spot_event_and_details()
    under_html = render_leaderboard_notification_short(
        ev_ok, det_en_ok, "en", binance_updated_at=upd_utc, ranked_total=420
    )
    assert "👥 After Top 1,000: not yet (<b>420</b> ranked)" in under_html
    assert format_dhaka_time_short(datetime(2026, 12, 13, 8, 5, tzinfo=timezone.utc), "bn") == "দুপুর ২:০৫ Dhaka"


@pytest.mark.asyncio
async def test_html_entity_error_falls_back_to_plain_text_without_raw_url_and_logs_error() -> None:
    """If Telegram raises HTML entity BadRequest, notifier retries plain text with NO raw URL and logs it."""
    db = InMemoryDatabase()
    await db.upsert_user(_4_USER_EN, "u_en")
    await db.set_user_language(_4_USER_EN, "en")

    class EntityFailOnceBot(FakeBot):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
            self.attempts += 1
            if kwargs.get("parse_mode") is not None:
                raise BadRequest("Can't parse entities: unsupported start tag")
            return await super().send_message(chat_id, text, **kwargs)

    bot = EntityFailOnceBot()
    err_svc = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=_4_OWNER_ID, secrets=())
    notifier = NotificationService(db=db, bot=bot, error_log=err_svc)
    svc = EventService(db=db, notifier=notifier)

    ev, det_en, det_bn = _spot_event_and_details()
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s16-entity-fb",
        event_type="spot_tournament",
        start_at=ev["start_at"],
        end_at=ev["end_at"],
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url=OFFICIAL_URL,
        detail_en=det_en,
        detail_bn=det_bn,
    )
    created, _ = await svc.ingest_candidate(cand, now_utc=_4_NOW, notify=False)

    sent, failed = await notifier.notify_leaderboard_update(
        created,
        "hash_entity_test",
        [{"rank": 1, "user_masked": "wh***1", "volume": "$999,999", "reward": "4 BNB"}],
        binance_updated_at=datetime(2026, 12, 13, 1, 59, 59, tzinfo=timezone.utc),
        after_1000_count=485,
        after_1000_total_volume=Decimal("227253"),
        ranked_total=1485,
    )
    assert sent == 1 and failed == 0
    assert bot.attempts == 2
    delivered = bot.sent_messages[0]
    assert delivered.get("parse_mode") is None
    assert delivered.get("disable_web_page_preview") is True
    assert "https://" not in delivered["text"]
    assert "wh***1" not in delivered["text"]
    assert "📢 Official Link" in delivered["text"]
    assert len(delivered["text"].splitlines()) in (9, 10)
    assert any(e["error_type"] == "TelegramHtmlEntityError" for e in db.store.error_logs)


@pytest.mark.asyncio
async def test_auto_probe_and_manual_update_send_identical_short_template_once_per_hash() -> None:
    """Automatic 5-min probe and manual Update Leaderboard emit the EXACT same short card,
    once per hash change, opted-in users only, preserving user keyboards."""
    clear_after_1000_cache()
    db = InMemoryDatabase()
    await db.upsert_user(_4_USER_EN, "u_en")
    await db.set_user_language(_4_USER_EN, "en")
    await db.upsert_user(USER_OFF, "u_off")
    await db.set_user_language(USER_OFF, "en")
    await db.set_user_notifications(USER_OFF, False)

    # Save custom user keyboard so we can verify it is preserved untouched
    await db.save_user_session(
        _4_USER_EN,
        screen="ev_detail",
        language="en",
        button_map={"🔄 Refresh": {"action": "ev_ref"}},
        keyboard_rows=[["🔄 Refresh", "🏠 Main Menu"]],
        state_json={},
    )

    bot = FakeBot()
    cache = BotCache()
    notifier = NotificationService(db=db, bot=bot, cache=cache)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    ev_tpl, det_en, det_bn = _spot_event_and_details()
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s16-auto-manual",
        event_type="spot_tournament",
        start_at=ev_tpl["start_at"],
        end_at=ev_tpl["end_at"],
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url=OFFICIAL_URL,
        leaderboard_url=f"{GROWTH_PAAS_SUMMARY_URL}?resourceId=100048970",
        detail_en=det_en,
        detail_bn=det_bn,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=_4_NOW, notify=False)

    t_state = {
        "total": 1100,
        "updated_ms": int(datetime(2026, 12, 13, 1, 59, 59, tzinfo=timezone.utc).timestamp() * 1000),
    }

    class StubHttp:
        async def post_json(self, _u: str, json_body: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            rid = int((json_body or {})["resourceId"])
            p = int((json_body or {})["pageIndex"])
            sz = int((json_body or {})["pageSize"])
            total = t_state["total"]
            start = (p - 1) * sz + 1
            end = min(total, p * sz)
            rows = [
                {
                    "optInId": f"o_{rid}_{s}",
                    "sequence": s,
                    "nickName": f"topSecretUser_{s}",
                    "tradingVolume": "2000.00" if s > 1000 else f"{500000 - s * 100:.2f}",
                    "rewardCount": "1",
                    "resourceId": rid,
                }
                for s in range(start, end + 1)
            ]
            return {
                "success": True,
                "data": {
                    "eligibleUserCount": total,
                    "updatedTime": t_state["updated_ms"],
                    "resourceSummaryList": {"total": total, "data": rows},
                },
            }

    async def _noop(_s: float) -> None:
        return None

    lb = LeaderboardChecker(
        StubHttp(), db, notifier=notifier, cache=cache, sleep_fn=_noop, page_delay_range=(0.0, 0.0)
    )

    # 1. Auto probe update
    assert await lb.probe_event(ev, now_utc=_4_NOW) == "updated"
    assert len(bot.sent_messages) == 1
    assert bot.sent_messages[0]["chat_id"] == _4_USER_EN  # USER_OFF skipped!
    auto_msg = bot.sent_messages[0]["text"]
    assert bot.sent_messages[0]["disable_web_page_preview"] is True
    # Keyboard preserved!
    kb_rows = [[b.text for b in r] for r in bot.sent_messages[0]["reply_markup"].keyboard]
    assert kb_rows == [["🔄 Refresh", "🏠 Main Menu"]]

    # 2. Manual update with SAME data -> once-per-hash, ZERO duplicate notifications!
    res_same = await lb.manual_update_event(ev, bypass_cooldown=True)
    assert res_same["changed"] is False
    assert len(bot.sent_messages) == 1

    # 3. Manual update with CHANGED data -> same exact 5-line short template!
    t_state["total"] = 1200
    t_state["updated_ms"] = int(datetime(2026, 12, 13, 2, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)
    res_manual = await lb.manual_update_event(ev, bypass_cooldown=True)
    assert res_manual["changed"] is True
    assert len(bot.sent_messages) == 2
    manual_msg = bot.sent_messages[1]["text"]

    # Compare structural shape of auto_msg and manual_msg (identical Style A template with countdown + time clarity!)
    for msg in (auto_msg, manual_msg):
        lines = msg.splitlines()
        assert len(lines) in (10, 11)
        assert lines[0] == "🏆 <b>Season 16 Leaderboard Updated</b>"
        assert lines[1].startswith("🟢 Ends in ") and " · Ends " in lines[1]
        assert lines[2] == ""
        assert lines[3].startswith("👥 After Top 1,000: <b>")
        assert lines[4].startswith("📈 Total volume: <b>$")
        assert lines[5].startswith("🎁 Per 1,000 volume: <b>~")
        assert lines[6].startswith("🔒 Cap: ")
        assert lines[7] == ""
        assert lines[8].startswith("🕐 Data as of ")
        assert lines[-1] == f'📢 <a href="{OFFICIAL_URL}">Official Link</a>'
        assert "topSecretUser_" not in msg
        assert "https://" not in strip_html_to_plain_text(msg)


@pytest.mark.asyncio
async def test_other_user_facing_messages_use_short_hyperlinks_not_raw_urls() -> None:
    """Audit: new_event, ending_soon, ended notifications, all 5 detail templates & Official Page tap
    all use short hyperlink text with zero raw long URLs in visible text."""
    db = InMemoryDatabase()
    await db.upsert_user(_4_USER_EN, "u_en")
    await db.set_user_language(_4_USER_EN, "en")
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)

    ev_tpl, det_en, det_bn = _spot_event_and_details()
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s16-url-audit",
        event_type="spot_tournament",
        start_at=ev_tpl["start_at"],
        end_at=ev_tpl["end_at"],
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url=OFFICIAL_URL,
        detail_en=det_en,
        detail_bn=det_bn,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=_4_NOW, notify=True)
    await notifier.notify_ending_soon(ev)
    await notifier.notify_event_ended(ev)

    assert len(bot.sent_messages) == 3
    for sent in bot.sent_messages:
        assert f'<a href="{OFFICIAL_URL}">Official Binance Link</a>' in sent["text"]
        assert "https://" not in strip_html_to_plain_text(sent["text"])

    # Official Page button handler in browse.py
    ctx = FakeContext(bot, {"db": db, "cache": BotCache()})
    u = FakeUpdate(_4_USER_EN)
    await browse_handlers.show_event_official_link(u, ctx, ev["id"])
    off_reply = u.effective_message.replies[-1]
    assert f'<a href="{OFFICIAL_URL}">Official Binance Link</a>' in off_reply["text"]
    assert "https://" not in strip_html_to_plain_text(off_reply["text"])
    assert off_reply["disable_web_page_preview"] is True

    # Spot detail card
    card = render_event_detail(ev, det_en, "en")
    assert f'<a href="{OFFICIAL_URL}">Official Binance Link</a>' in card
    assert "https://" not in strip_html_to_plain_text(card)
    assert format_official_hyperlink(OFFICIAL_URL, "bn") == f'📢 <a href="{OFFICIAL_URL}">অফিসিয়াল Binance লিংক</a>'


# ===========================================================================
# Section 6: test_next_probe_49min_fix.py
# ===========================================================================

import os
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.checkers.http_client import FetchError, OfficialBinanceClient
from bot.checkers.leaderboard import LeaderboardChecker, clear_after_1000_cache
from bot.config import BOT_VERSION, DEFAULT_LEADERBOARD_PROBE_SECONDS, load_settings
from bot.handlers import admin as admin_handlers
from bot.health import HealthState
from bot.services.events import EventCandidate, EventService
from bot.services.prices import SOURCE_BINANCE_GCP, TokenPriceService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    InMemoryStore,
)

_5_OWNER_ID = 946001
_5_TEST_BOT_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij"
_5_TEST_DB_URL = "postgresql://postgres.projref:pass@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
_5_NOW = datetime(2026, 12, 13, 6, 0, 0, tzinfo=timezone.utc)  # 12:00 Dhaka (দুপুর ১২:০০)


def _5__spot_cand(slug: str, rid: int | None = 100048970, token: str = "BNB") -> EventCandidate:
    extra: dict[str, Any] = {
        "season": "Season 16",
        "pairs": ["ETH/USDC", "SIGN/USDT"],
        "min_volume": "500 USD",
        "proportional_pool_amount": "80",
        "proportional_pool_token": token,
        "proportional_cap_per_user": "0.1",
    }
    if rid is not None:
        extra["leaderboard_resource_id"] = rid
        extra["leaderboard_resource_id_verified"] = True
    ranks = [
        {"rank_range": "1st-1000th", "reward": f"320 {token}", "amount": "320", "token": token, "note": ""},
        {"rank_range": "Remaining eligible", "reward": f"80 {token}", "amount": "80", "token": token, "note": "proportional, capped at 0.1"},
    ]
    return EventCandidate(
        source="binance_announcement",
        source_event_id=slug,
        event_type="spot_tournament",
        start_at=_5_NOW - timedelta(days=2),
        end_at=_5_NOW + timedelta(days=4),
        prize_pool_text=f"400 {token}",
        prize_pool_amount=Decimal("400"),
        prize_token=token,
        official_url=f"https://www.binance.com/en/support/announcement/detail/{slug}",
        detail_en={
            "title": f"Spot Trading Tournament Season 16 ({slug})",
            "short_title": "Spot Season 16",
            "how_to_join": "1. Join\n2. Trade",
            "rank_table_json": ranks,
            "extra_json": dict(extra),
        },
        detail_bn={
            "title": f"স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬ ({slug})",
            "short_title": "Spot Season 16",
            "how_to_join": "১. যোগ দিন\n২. ট্রেড করুন",
            "rank_table_json": ranks,
            "extra_json": dict(extra),
        },
    )


def _make_rows(rid: int, total: int, page: int, size: int) -> list[dict[str, Any]]:
    start = (page - 1) * size + 1
    end = min(total, page * size)
    return [
        {
            "optInId": f"opt_{rid}_{s}",
            "sequence": s,
            "nickName": f"u***{s}",
            "tradingVolume": "1000.00" if s > 1000 else f"{500000 - s * 100:.2f}",
            "rewardCount": "1",
            "resourceId": rid,
        }
        for s in range(start, end + 1)
    ]


class _StubLbHttp:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def post_json(
        self, url: str, json_body: dict[str, Any] | None = None, **_kw: Any
    ) -> dict[str, Any]:
        body = dict(json_body or {})
        self.calls.append({"url": url, "body": body})
        return await self._handler(url, body)


async def _5__noop_sleep(_s: float) -> None:
    return None


def test_legacy_leaderboard_poll_seconds_3600_cannot_hijack_5min_light_probe_and_version_146() -> None:
    """Legacy LEADERBOARD_POLL_SECONDS=3600 must NOT turn the 5-min light probe into a 60-min probe."""
    assert BOT_VERSION == "2.2.5"
    assert HealthState().build_payload()["version"] == "2.2.5"

    keys = (
        "BOT_TOKEN",
        "OWNER_TELEGRAM_ID",
        "DATABASE_URL",
        "LEADERBOARD_PROBE_SECONDS",
        "LEADERBOARD_POLL_SECONDS",
    )
    old = {k: os.environ.get(k) for k in keys}
    try:
        os.environ["BOT_TOKEN"] = _5_TEST_BOT_TOKEN
        os.environ["OWNER_TELEGRAM_ID"] = str(_5_OWNER_ID)
        os.environ["DATABASE_URL"] = _5_TEST_DB_URL
        os.environ.pop("LEADERBOARD_PROBE_SECONDS", None)
        os.environ["LEADERBOARD_POLL_SECONDS"] = "3600"

        loaded = load_settings(env_file=None)
        assert loaded.leaderboard_probe_seconds == DEFAULT_LEADERBOARD_PROBE_SECONDS == 300
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.mark.asyncio
async def test_price_source_60min_418_block_does_not_delay_probe_schedule_or_display() -> None:
    """When Binance GCP price source hits 418 (60-min rest), leaderboard probe still runs on 5-min schedule
    and Admin shows normal Next probe <= 6 min with Dhaka clock time (NEVER ~49-60 min!)."""
    clear_after_1000_cache()
    db = InMemoryDatabase()
    await db.ensure_owner(_5_OWNER_ID)
    await db.upsert_user(_5_OWNER_ID, "owner")
    await db.set_user_language(_5_OWNER_ID, "en")

    svc = EventService(db=db)
    ev1, _ = await svc.ingest_candidate(_5__spot_cand("spot-s16-iso1", 100048970), now_utc=_5_NOW, notify=False)
    ev2, _ = await svc.ingest_candidate(_5__spot_cand("spot-s16-iso2", 100048971), now_utc=_5_NOW, notify=False)

    # Price HTTP client returns HTTP 418 on Binance GCP (triggers 60-min price rest!) & 403 on all others
    def _price_418(request: httpx.Request) -> httpx.Response:
        if "api-gcp.binance.com" in str(request.url):
            return httpx.Response(418, json={"code": -1003, "msg": "IP banned on price endpoint"})
        return httpx.Response(403, json={"msg": "blocked"})

    price_http = OfficialBinanceClient(max_retries=0)
    price_http._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_price_418), follow_redirects=False
    )
    ext_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_price_418), follow_redirects=False
    )
    try:
        price_svc = TokenPriceService(
            http_client=price_http,
            public_http_client=ext_client,
            block_backoff_seconds=3600.0,
        )

        upd_ms = int(datetime(2026, 12, 13, 5, 59, 0, tzinfo=timezone.utc).timestamp() * 1000)

        async def _lb_ok(_url: str, body: dict[str, Any]) -> dict[str, Any]:
            rid = int(body["resourceId"])
            return {
                "success": True,
                "data": {
                    "eligibleUserCount": 1120,
                    "updatedTime": upd_ms,
                    "resourceSummaryList": {
                        "total": 1120,
                        "data": _make_rows(rid, 1120, int(body["pageIndex"]), int(body["pageSize"])),
                    },
                },
            }

        lb = LeaderboardChecker(
            _StubLbHttp(_lb_ok),
            db,
            notifier=None,
            price_service=price_svc,
            probe_interval_seconds=300,
            stagger_max_seconds=60,
            sleep_fn=_5__noop_sleep,
            page_delay_range=(0.0, 0.0),
        )
        # Simulate APScheduler next cycle exactly 5 min from NOW
        lb.set_next_cycle_provider(lambda: _5_NOW + timedelta(minutes=5))

        summary = await lb.run_probe_cycle(stagger=True, now_utc=_5_NOW)
        assert summary["probed"] == 2
        assert summary["errors"] == 0
        # Confirm Binance GCP price source REALLY IS in 60-min block rest!
        assert price_svc.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=_5_NOW) > 3500.0

        # Next probe for BOTH events MUST be <= 6 min (5 min + stagger <= 60s), NOT paused, NOT ~49-60 min!
        for ev in (ev1, ev2):
            det = await db.get_event_detail(ev["id"], "en")
            snap = await db.get_latest_leaderboard(ev["id"])
            st = lb.get_probe_status(ev["id"], event=ev, detail=det, snapshot=snap, now_utc=_5_NOW)
            assert st["paused"] is False
            assert st["pause_reason"] is None
            assert 1 <= st["next_probe_in_minutes"] <= 6
            assert st["next_probe_at"] is not None

        # Admin handler uses the real clock -> point scheduler provider at real now + 5 min
        lb.set_next_cycle_provider(lambda: datetime.now(timezone.utc) + timedelta(minutes=5))
        # Verify Admin screen in EN & BN shows Dhaka clock time + in ~X min (<=6 min), never ~49 min
        ctx = FakeContext(
            FakeBot(),
            {"db": db, "cache": BotCache(), "checkers": {"leaderboard": lb}},
        )
        u_en = FakeUpdate(_5_OWNER_ID)
        await admin_handlers._show_admin_event_actions(u_en, ctx, ev1["id"])
        txt_en = u_en.effective_message.replies[-1]["text"]
        assert "Next probe:" in txt_en
        m_en = re.search(r"Next probe: <b>\d{2}:\d{2} Dhaka \(in ~(\d+) min\)</b>", txt_en)
        assert m_en is not None, txt_en
        assert 1 <= int(m_en.group(1)) <= 6
        assert "paused" not in txt_en.lower()

        await db.set_user_language(_5_OWNER_ID, "bn")
        u_bn = FakeUpdate(_5_OWNER_ID)
        await admin_handlers._show_admin_event_actions(u_bn, ctx, ev1["id"])
        txt_bn = u_bn.effective_message.replies[-1]["text"]
        assert "পরবর্তী প্রোব:" in txt_bn
        assert "Dhaka (~" in txt_bn and "মিনিটে)" in txt_bn
        assert "বিরতিতে" not in txt_bn
    finally:
        await ext_client.aclose()
        await price_http.close()


@pytest.mark.asyncio
async def test_leaderboard_own_pause_shows_reason_and_resume_time_bn_and_en() -> None:
    """When the leaderboard probe ITSELF fails (429/418/403), Admin shows paused + reason + Dhaka resume time."""
    clear_after_1000_cache()
    db = InMemoryDatabase()
    await db.ensure_owner(_5_OWNER_ID)
    await db.upsert_user(_5_OWNER_ID, "owner")
    await db.set_user_language(_5_OWNER_ID, "en")

    svc = EventService(db=db)
    ev, _ = await svc.ingest_candidate(_5__spot_cand("spot-s16-own-pause", 100048970), now_utc=_5_NOW, notify=False)

    async def _lb_429(_url: str, _body: dict[str, Any]) -> dict[str, Any]:
        raise FetchError("HTTP 429 from www.binance.com:/bapi/growth/...", status_code=429)

    lb = LeaderboardChecker(
        _StubLbHttp(_lb_429),
        db,
        notifier=None,
        probe_interval_seconds=300,
        probe_block_pause_seconds=1800.0,
        sleep_fn=_5__noop_sleep,
    )
    res = await lb.probe_event(ev, now_mono=1000.0, now_utc=_5_NOW)
    assert res == "blocked_paused"

    det = await db.get_event_detail(ev["id"], "en")
    st = lb.get_probe_status(ev["id"], event=ev, detail=det, now_mono=1060.0, now_utc=_5_NOW + timedelta(minutes=1))
    assert st["paused"] is True
    assert st["pause_reason"] == "HTTP 429"
    assert st["paused_remaining_minutes"] == 29
    # Resume time = NOW + 30 min = 06:30 UTC == 12:30 Dhaka
    assert st["paused_until_at"] == (_5_NOW + timedelta(minutes=30)).isoformat()

    # Check Admin EN and BN output show reason + Dhaka resume clock time (not bare minutes!)
    # Override monotonic inside get_probe_status via real-clock probe for handler check
    await lb.probe_event(ev, now_utc=_5_NOW)
    # Trigger fresh real-time pause
    lb._probe_paused_until_mono.clear()
    await lb.probe_event(ev, now_utc=_5_NOW)

    ctx = FakeContext(FakeBot(), {"db": db, "cache": BotCache(), "checkers": {"leaderboard": lb}})
    u_en = FakeUpdate(_5_OWNER_ID)
    await admin_handlers._show_admin_event_actions(u_en, ctx, ev["id"])
    txt_en = u_en.effective_message.replies[-1]["text"]
    assert "paused (HTTP 429)" in txt_en
    assert "resumes 12:30 Dhaka" in txt_en
    assert "(in ~30 min)" in txt_en

    await db.set_user_language(_5_OWNER_ID, "bn")
    u_bn = FakeUpdate(_5_OWNER_ID)
    await admin_handlers._show_admin_event_actions(u_bn, ctx, ev["id"])
    txt_bn = u_bn.effective_message.replies[-1]["text"]
    assert "বিরতিতে (HTTP 429)" in txt_bn
    assert "পুনরায় শুরু দুপুর ১২:৩০ Dhaka" in txt_bn


@pytest.mark.asyncio
async def test_restart_restores_last_full_fetch_and_signal_from_db_snapshot_and_handles_empty_honestly() -> None:
    """After worker restart:
    - Event WITH stored DB snapshot restores Last full fetch & Last signal/change (even on unchanged probe).
    - Event WITHOUT any DB snapshot explains honestly ('no full fetch yet' / 'no snapshot yet').
    """
    clear_after_1000_cache()
    store = InMemoryStore()
    db1 = InMemoryDatabase(store)
    await db1.ensure_owner(_5_OWNER_ID)
    await db1.upsert_user(_5_OWNER_ID, "owner")
    await db1.set_user_language(_5_OWNER_ID, "en")

    svc1 = EventService(db=db1)
    ev_with_snap, _ = await svc1.ingest_candidate(_5__spot_cand("spot-s16-with-snap", 100048970), now_utc=_5_NOW, notify=False)
    ev_no_snap, _ = await svc1.ingest_candidate(_5__spot_cand("spot-s16-no-snap", 100048972), now_utc=_5_NOW, notify=False)

    # Worker 1 saves a real snapshot at 03:59 UTC (09:59 Dhaka / সকাল ৯:৫৯ Dhaka)
    snap_utc = datetime(2026, 12, 13, 3, 59, 0, tzinfo=timezone.utc)
    snap_ms = int(snap_utc.timestamp() * 1000)

    async def _h_v1(_url: str, body: dict[str, Any]) -> dict[str, Any]:
        rid = int(body["resourceId"])
        return {
            "success": True,
            "data": {
                "eligibleUserCount": 1150,
                "updatedTime": snap_ms,
                "resourceSummaryList": {
                    "total": 1150,
                    "data": _make_rows(rid, 1150, int(body["pageIndex"]), int(body["pageSize"])),
                },
            },
        }

    lb1 = LeaderboardChecker(_StubLbHttp(_h_v1), db1, notifier=None, sleep_fn=_5__noop_sleep, page_delay_range=(0.0, 0.0))
    assert await lb1.probe_event(ev_with_snap, now_utc=snap_utc) == "updated"
    assert len(store.leaderboard_snapshots) == 1
    # Pin stored snapshot fetched_at deterministically to 03:59 UTC (09:59 Dhaka)
    store.leaderboard_snapshots[0]["fetched_at"] = snap_utc

    # Worker 2 restarts fresh (EMPTY in-memory _probe_meta & _fetch_meta!) on SAME DB store
    db2 = InMemoryDatabase(store)
    lb2 = LeaderboardChecker(_StubLbHttp(_h_v1), db2, notifier=None, probe_interval_seconds=300, sleep_fn=_5__noop_sleep)
    lb2.set_next_cycle_provider(lambda: _5_NOW + timedelta(minutes=4))

    # 1. Even BEFORE startup probe runs, get_probe_status restores stored snapshot times from DB!
    det_en = await db2.get_event_detail(ev_with_snap["id"], "en")
    snap_db = await db2.get_latest_leaderboard(ev_with_snap["id"])
    st_before = lb2.get_probe_status(ev_with_snap["id"], event=ev_with_snap, detail=det_en, snapshot=snap_db, now_utc=_5_NOW)
    assert st_before["last_fetch_at"] == snap_utc.isoformat()
    assert st_before["last_fetch_status"] == "stored_snapshot"
    assert st_before["last_fetch_restored"] is True
    assert st_before["last_signal_at"] == snap_utc.isoformat()
    assert st_before["last_signal_restored"] is True
    assert st_before["next_probe_in_minutes"] == 4

    # 2. Startup probe runs and returns UNCHANGED -> stored snapshot time stays visible as Last full fetch!
    assert await lb2.probe_event(ev_with_snap, now_utc=_5_NOW) == "unchanged"
    # Admin handler uses the real clock -> point scheduler provider at real now + 4 min
    lb2.set_next_cycle_provider(lambda: datetime.now(timezone.utc) + timedelta(minutes=4))

    ctx = FakeContext(FakeBot(), {"db": db2, "cache": BotCache(), "checkers": {"leaderboard": lb2}})
    u_en = FakeUpdate(_5_OWNER_ID)
    await admin_handlers._show_admin_event_actions(u_en, ctx, ev_with_snap["id"])
    txt_en = u_en.effective_message.replies[-1]["text"]
    assert "Last probe: <code>12:00 Dhaka (unchanged)</code>" in txt_en
    assert "Last signal/change: <code>09:59 Dhaka (from DB snapshot)</code>" in txt_en
    assert "Last full fetch: <code>stored snapshot (09:59 Dhaka)</code>" in txt_en
    assert re.search(r"Next probe: <b>\d{2}:\d{2} Dhaka \(in ~[45] min\)</b>", txt_en), txt_en
    assert "not fetched yet" not in txt_en
    assert "none yet" not in txt_en

    # BN check for restored snapshot
    await db2.set_user_language(_5_OWNER_ID, "bn")
    u_bn = FakeUpdate(_5_OWNER_ID)
    await admin_handlers._show_admin_event_actions(u_bn, ctx, ev_with_snap["id"])
    txt_bn = u_bn.effective_message.replies[-1]["text"]
    assert "সর্বশেষ লাইট প্রোব: <code>দুপুর ১২:০০ Dhaka (পরিবর্তন নেই)</code>" in txt_bn
    assert "সর্বশেষ পরিবর্তন/সিগন্যাল: <code>সকাল ৯:৫৯ Dhaka (DB স্ন্যাপশট থেকে)</code>" in txt_bn
    assert "সর্বশেষ পূর্ণ লিডারবোর্ড ফেচ: <code>সংরক্ষিত স্ন্যাপশট (সকাল ৯:৫৯ Dhaka)</code>" in txt_bn
    assert re.search(r"পরবর্তী প্রোব: <b>\S+ \S+ Dhaka \(~[৪৫] মিনিটে\)</b>", txt_bn), txt_bn

    # 3. Event with NO DB snapshot explains honestly (EN + BN)
    await db2.set_user_language(_5_OWNER_ID, "en")
    u_empty = FakeUpdate(_5_OWNER_ID)
    await admin_handlers._show_admin_event_actions(u_empty, ctx, ev_no_snap["id"])
    txt_empty = u_empty.effective_message.replies[-1]["text"]
    assert "Last signal/change: <code>no snapshot yet</code>" in txt_empty
    assert "Last full fetch: <code>no full fetch yet</code>" in txt_empty


# ===========================================================================
# Section 7: test_event_id_setup.py
# ===========================================================================

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from telegram import ReplyKeyboardMarkup

from bot.cache import BotCache
from bot.checkers.http_client import FetchError
from bot.checkers.leaderboard import (
    GROWTH_PAAS_SUMMARY_URL,
    LeaderboardChecker,
    clear_after_1000_cache,
    extract_resource_id_from_event,
    probe_leaderboard_resource_id,
    validate_event_id_format,
)
from bot.config import Settings
from bot.formatting import render_event_detail
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.handlers import start as start_handlers
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)

_6_OWNER_ID = 910001
ADMIN_ID = 910002
PUBLIC_ID = 910003
_6_NOW = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)

_6_TEST_BOT_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
_6_TEST_DB_URL = (
    "postgresql://postgres.projref:SuperSecretPw"
    "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
)


def _6__settings() -> Settings:
    return Settings(
        bot_token=_6_TEST_BOT_TOKEN,
        owner_telegram_id=_6_OWNER_ID,
        database_url=_6_TEST_DB_URL,
    )


def _6__spot_candidate(
    slug: str,
    *,
    season: int,
    start_at: datetime,
    end_at: datetime,
    resource_id: int | None = None,
    landing_url: str | None = None,
    min_volume: str = "500 USD",
) -> EventCandidate:
    lurl = landing_url or f"https://www.binance.com/en/activity/trading-competition/{slug}"
    extra_en: dict[str, Any] = {
        "season": f"Season {season}",
        "pairs": ["ETH/USDC", "SIGN/USDT"],
        "min_volume": min_volume,
        "landing_url": lurl,
        "proportional_pool_amount": "80",
        "proportional_pool_token": "BNB",
        "proportional_cap_per_user": "0.1",
    }
    if resource_id is not None:
        extra_en["leaderboard_resource_id"] = resource_id
    extra_bn = dict(extra_en)
    rank_table = [
        {"rank_range": "1st-1000th", "reward": "320 BNB", "amount": "320", "token": "BNB", "note": ""},
        {
            "rank_range": "Remaining eligible",
            "reward": "80 BNB",
            "amount": "80",
            "token": "BNB",
            "note": "proportional, capped at 0.1 BNB",
        },
    ]
    return EventCandidate(
        source="binance_announcement",
        source_event_id=slug,
        event_type="spot_tournament",
        start_at=start_at,
        end_at=end_at,
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url=f"https://www.binance.com/en/support/announcement/detail/{slug}",
        leaderboard_url=(
            f"{GROWTH_PAAS_SUMMARY_URL}?resourceId={resource_id}"
            if resource_id is not None
            else lurl
        ),
        detail_en={
            "title": f"Binance Spot Trading Tournament Season {season}",
            "short_title": f"Spot Tournament S{season}",
            "how_to_join": "1. Join\n2. Trade",
            "reward_text": "400 BNB",
            "rank_table_json": rank_table,
            "extra_json": extra_en,
        },
        detail_bn={
            "title": f"বাইন্যান্স স্পট ট্রেডিং টুর্নামেন্ট সিজন {season}",
            "short_title": f"স্পট টুর্নামেন্ট S{season}",
            "how_to_join": "১. যোগ দিন\n২. ট্রেড করুন",
            "reward_text": "400 BNB",
            "rank_table_json": rank_table,
            "extra_json": extra_bn,
        },
    )


class StubLeaderboardHttp:
    """Deterministic stub for OfficialBinanceClient.post_json supporting 1-page probes and full pagination."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def post_json(
        self,
        url: str,
        json_body: dict[str, Any] | None = None,
        *,
        bypass_cache: bool = False,
        raise_on_error: bool = False,
    ) -> dict[str, Any] | None:
        self.calls.append({"url": url, "body": dict(json_body or {})})
        return await self._handler(url, json_body or {})


def _6__make_growth_paas_rows(
    resource_id: int,
    total_users: int,
    page_index: int = 1,
    page_size: int = 100,
    *,
    top_vol: float = 500_000.0,
    after_1000_vol_each: float = 500.0,
    row_resource_id_override: int | None = None,
    sprint_top5_only: bool = False,
    reverse_volumes: bool = False,
) -> list[dict[str, Any]]:
    start_idx = (page_index - 1) * page_size + 1
    end_idx = min(total_users, page_index * page_size)
    rows: list[dict[str, Any]] = []
    for seq in range(start_idx, end_idx + 1):
        if seq <= 1000:
            vol = max(1000.0, top_vol - (seq - 1) * 400.0)
        else:
            vol = after_1000_vol_each
        if reverse_volumes and seq <= 5:
            vol = 1000.0 * seq
        reward_cnt = "1"
        if sprint_top5_only:
            reward_cnt = "10" if seq <= 5 else "0"
        rows.append(
            {
                "optInId": f"opt_{resource_id}_{seq}",
                "sequence": seq,
                "nickName": f"u***{seq}",
                "tradingVolume": f"{vol:.2f}",
                "rewardCount": reward_cnt,
                "resourceId": row_resource_id_override if row_resource_id_override is not None else resource_id,
            }
        )
    return rows


def _make_valid_handler(
    resource_id: int,
    total_users: int = 1200,
    *,
    updated_ms: int | None = None,
    top_vol: float = 500_000.0,
    after_1000_vol_each: float = 500.0,
) -> Any:
    upd = updated_ms if updated_ms is not None else int(_6_NOW.timestamp() * 1000)

    async def _handler(_url: str, body: dict[str, Any]) -> dict[str, Any]:
        rid = int(body["resourceId"])
        page = int(body.get("pageIndex", 1))
        psize = int(body.get("pageSize", 100))
        if rid != resource_id:
            raise FetchError("HTTP error: illegal parameter", status_code=400)
        rows = _6__make_growth_paas_rows(
            rid,
            total_users,
            page_index=page,
            page_size=psize,
            top_vol=top_vol,
            after_1000_vol_each=after_1000_vol_each,
        )
        return {
            "success": True,
            "data": {
                "eligibleUserCount": total_users,
                "eligibleTradingVolume": "5000000",
                "updatedTime": upd,
                "resourceSummaryList": {
                    "total": total_users,
                    "data": rows,
                },
            },
        }

    return _handler


async def _6__noop_sleep(_s: float) -> None:
    return None


@pytest.mark.asyncio
async def test_home_button_missing_count_running_first_pagination_and_all_set_state() -> None:
    """Owner home shows missing count BN/EN, lists ONLY missing events running-first, paginates, handles all-set."""
    db = InMemoryDatabase()
    await db.ensure_owner(_6_OWNER_ID)
    await db.upsert_user(_6_OWNER_ID, "owner")
    await db.set_user_language(_6_OWNER_ID, "en")
    svc = EventService(db=db)

    # Seed 1 already-configured running event (must NOT appear in missing-ID list!)
    ev_with_id, _ = await svc.ingest_candidate(
        _6__spot_candidate(
            "spot-s15-set",
            season=15,
            start_at=_6_NOW - timedelta(days=3),
            end_at=_6_NOW + timedelta(days=2),
            resource_id=100048550,
        ),
        now_utc=_6_NOW,
        notify=False,
    )

    # Seed 10 missing-ID events: 5 running + 5 upcoming (so pagination > 8 triggers!)
    # Newest start_at first within running, then upcoming newest first
    for i in range(1, 6):
        await svc.ingest_candidate(
            _6__spot_candidate(
                f"spot-run-s{20 + i}",
                season=20 + i,
                start_at=_6_NOW - timedelta(hours=10 - i),  # S25 is newest running
                end_at=_6_NOW + timedelta(days=3 + i),
                resource_id=None,
            ),
            now_utc=_6_NOW,
            notify=False,
        )
    for i in range(1, 6):
        await svc.ingest_candidate(
            _6__spot_candidate(
                f"spot-up-s{30 + i}",
                season=30 + i,
                start_at=_6_NOW + timedelta(days=i),  # S35 is newest upcoming
                end_at=_6_NOW + timedelta(days=7 + i),
                resource_id=None,
            ),
            now_utc=_6_NOW,
            notify=False,
        )

    bot = FakeBot()
    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": BotCache(),
            "settings": _6__settings(),
            "event_service": svc,
        },
    )

    # EN Owner Panel home shows missing count = 10
    u_start = FakeUpdate(_6_OWNER_ID, username="owner", text="/start")
    await start_handlers.start_command(u_start, ctx)
    home_btns = extract_button_texts(u_start.effective_message.replies[-1]["reply_markup"])
    assert "🆔 Event ID Setup (10 missing)" in home_btns

    # Tap -> lists ONLY missing-ID events (S15 must NOT be listed!)
    r_p1 = await tap_button(_6_OWNER_ID, "🆔 Event ID Setup (10 missing)", ctx)
    assert isinstance(r_p1["reply_markup"], ReplyKeyboardMarkup)
    p1_btns = extract_button_texts(r_p1["reply_markup"])
    assert not any("S15" in b for b in p1_btns)
    # Running first (🟢), newest first (S25..S21), then upcoming (🟡 S35..S33) on page 1 (8 items)
    event_btns_p1 = [b for b in p1_btns if b.startswith(("🟢", "🟡"))]
    assert len(event_btns_p1) == 8
    assert "S25" in event_btns_p1[0] and event_btns_p1[0].startswith("🟢")
    assert "S21" in event_btns_p1[4] and event_btns_p1[4].startswith("🟢")
    assert "S35" in event_btns_p1[5] and event_btns_p1[5].startswith("🟡")
    assert "Next ▶️" in p1_btns
    assert "⬅️ Back" in p1_btns

    # Page 2 shows remaining 2 upcoming missing-ID events + Previous button
    r_p2 = await tap_button(_6_OWNER_ID, "Next ▶️", ctx)
    p2_btns = extract_button_texts(r_p2["reply_markup"])
    event_btns_p2 = [b for b in p2_btns if b.startswith(("🟢", "🟡"))]
    assert len(event_btns_p2) == 2
    assert "◀️ Previous" in p2_btns

    # Switch to Bengali -> badge shows Bengali numerals (১০টি বাকি)
    await db.set_user_language(_6_OWNER_ID, "bn")
    ctx.bot_data["cache"].invalidate_user(_6_OWNER_ID)
    u_bn = FakeUpdate(_6_OWNER_ID, username="owner", text="/start")
    await start_handlers.start_command(u_bn, ctx)
    bn_btns = extract_button_texts(u_bn.effective_message.replies[-1]["reply_markup"])
    assert "🆔 ইভেন্ট আইডি সেটআপ (১০টি বাকি)" in bn_btns

    # All-set state: mark all 10 missing events with IDs -> home button has no missing badge,
    # tapping shows "All Spot Tournaments Have Event IDs" + lists configured events with fetch status
    for ev in list(db.store.events.values()):
        if ev["id"] != ev_with_id["id"]:
            await svc.admin_save_event_id(_6_OWNER_ID, ev["id"], 100050000 + len(ev["source_event_id"]), verified=True)

    await db.set_user_language(_6_OWNER_ID, "en")
    ctx.bot_data["cache"].invalidate_user(_6_OWNER_ID)
    u_all = FakeUpdate(_6_OWNER_ID, username="owner", text="/start")
    await start_handlers.start_command(u_all, ctx)
    all_btns = extract_button_texts(u_all.effective_message.replies[-1]["reply_markup"])
    assert "🆔 Event ID Setup" in all_btns

    r_all = await tap_button(_6_OWNER_ID, "🆔 Event ID Setup", ctx)
    assert "All Spot Tournaments Have Event IDs" in r_all["text"]
    assert "100048550" in r_all["text"]
    assert "not fetched yet" in r_all["text"]


@pytest.mark.asyncio
async def test_guided_flow_bn_and_en_guide_text_landing_link_back_cancel_and_stale_safety() -> None:
    """Guided flow shows BN & EN instructions, landing link, back/cancel, and blocks stale button replay."""
    db = InMemoryDatabase()
    await db.ensure_owner(_6_OWNER_ID)
    await db.upsert_user(_6_OWNER_ID, "owner")
    await db.set_user_language(_6_OWNER_ID, "en")
    svc = EventService(db=db)

    ev1, _ = await svc.ingest_candidate(
        _6__spot_candidate(
            "spot-s16-bnb",
            season=16,
            start_at=_6_NOW - timedelta(days=2),
            end_at=_6_NOW + timedelta(days=4),
            landing_url="https://www.binance.com/en/activity/trading-competition/spot-s16-bnb",
        ),
        now_utc=_6_NOW,
        notify=False,
    )
    ev2, _ = await svc.ingest_candidate(
        _6__spot_candidate(
            "spot-s17-eth",
            season=17,
            start_at=_6_NOW - timedelta(days=1),
            end_at=_6_NOW + timedelta(days=6),
            landing_url="https://www.binance.com/en/activity/trading-competition/spot-s17-eth",
        ),
        now_utc=_6_NOW,
        notify=False,
    )

    http = StubLeaderboardHttp(_make_valid_handler(100048970, total_users=1100))
    lb = LeaderboardChecker(http, db, notifier=None, sleep_fn=_6__noop_sleep, page_delay_range=(0.0, 0.0))
    ctx = FakeContext(
        FakeBot(),
        {
            "db": db,
            "cache": BotCache(),
            "settings": _6__settings(),
            "event_service": svc,
            "checkers": {"leaderboard": lb},
        },
    )

    # EN flow
    await start_handlers.start_command(FakeUpdate(_6_OWNER_ID, username="owner", text="/start"), ctx)
    r_list = await tap_button(_6_OWNER_ID, "🆔 Event ID Setup (2 missing)", ctx)
    s16_btn = next(b for b in extract_button_texts(r_list["reply_markup"]) if "S16" in b)
    r_entry = await tap_button(_6_OWNER_ID, s16_btn, ctx)
    assert "Season 16" in r_entry["text"]
    assert "https://www.binance.com/en/activity/trading-competition/spot-s16-bnb" in r_entry["text"]
    assert "Not set yet" in r_entry["text"]
    assert "digits-only" in r_entry["text"]
    assert "📖 How to collect Event ID" in extract_button_texts(r_entry["reply_markup"])
    assert "⬅️ Back" in extract_button_texts(r_entry["reply_markup"])
    assert "❌ Cancel" in extract_button_texts(r_entry["reply_markup"])

    # Open full EN guide
    r_guide = await tap_button(_6_OWNER_ID, "📖 How to collect Event ID", ctx)
    assert "Press <b>F12</b>" in r_guide["text"]
    assert "summary/list" in r_guide["text"]
    assert "Main Reward Pool" in r_guide["text"]
    assert "Payload" in r_guide["text"]
    assert "resourceId" in r_guide["text"]
    assert "Sprint" in r_guide["text"]
    assert "https://www.binance.com/en/activity/trading-competition/spot-s16-bnb" in r_guide["text"]

    # Back from guide returns to entry; Cancel returns to Owner Panel
    r_back_entry = await tap_button(_6_OWNER_ID, "⬅️ Back", ctx)
    assert "Set Event ID" in r_back_entry["text"]
    r_cancel = await tap_button(_6_OWNER_ID, "❌ Cancel", ctx)
    assert "Owner Panel" in r_cancel["text"]

    # BN flow + guide
    await db.set_user_language(_6_OWNER_ID, "bn")
    ctx.bot_data["cache"].invalidate_user(_6_OWNER_ID)
    await start_handlers.start_command(FakeUpdate(_6_OWNER_ID, username="owner", text="/start"), ctx)
    r_list_bn = await tap_button(_6_OWNER_ID, "🆔 ইভেন্ট আইডি সেটআপ (২টি বাকি)", ctx)
    s16_bn_btn = next(b for b in extract_button_texts(r_list_bn["reply_markup"]) if "S16" in b)
    r_entry_bn = await tap_button(_6_OWNER_ID, s16_bn_btn, ctx)
    assert "এখনো সেট করা হয়নি" in r_entry_bn["text"]
    assert "https://www.binance.com/en/activity/trading-competition/spot-s16-bnb" in r_entry_bn["text"]
    r_guide_bn = await tap_button(_6_OWNER_ID, "📖 ইভেন্ট আইডি কোথা থেকে পাবেন", ctx)
    assert "F12" in r_guide_bn["text"]
    assert "summary/list" in r_guide_bn["text"]
    assert "Main Reward Pool" in r_guide_bn["text"]
    assert "Sprint Round" in r_guide_bn["text"]

    # Stale-button safety: submit valid ID for S16 -> reach confirm screen -> capture confirm action,
    # then navigate away to S17 and try replaying the old S16 confirm action -> MUST NOT save!
    await tap_button(_6_OWNER_ID, "🆔 এখন ইভেন্ট আইডি দিন", ctx)
    r_conf = await tap_button(_6_OWNER_ID, "100048970", ctx)
    assert "✅ নিশ্চিত ও সেভ করুন" in extract_button_texts(r_conf["reply_markup"])
    sess_s16 = await db.get_user_session(_6_OWNER_ID)
    stale_confirm_action = dict(sess_s16["button_map"]["✅ নিশ্চিত ও সেভ করুন"])

    # Navigate to S17 (replaces session state & token)
    await tap_button(_6_OWNER_ID, "❌ বাতিল", ctx)
    s17_btn = next(b for b in extract_button_texts(r_list_bn["reply_markup"]) if "S17" in b)
    await admin_handlers._show_event_id_entry(FakeUpdate(_6_OWNER_ID), ctx, ev2["id"])
    sess_s17 = await db.get_user_session(_6_OWNER_ID)

    # Replay stale confirm button for S16 while on S17 -> rejected, neither S16 nor S17 saved!
    u_stale = FakeUpdate(_6_OWNER_ID, text="✅ নিশ্চিত ও সেভ করুন")
    await admin_handlers._event_id_confirm_save(
        u_stale, ctx, sess_s17, stale_confirm_action, verified=True
    )
    assert "পুরানো বা অন্য ইভেন্টের" in u_stale.effective_message.replies[-1]["text"]
    assert extract_resource_id_from_event(await db.get_event(ev1["id"]), await db.get_event_detail(ev1["id"], "en")) is None
    assert extract_resource_id_from_event(await db.get_event(ev2["id"]), await db.get_event_detail(ev2["id"], "en")) is None


@pytest.mark.asyncio
async def test_validation_all_wrong_warning_blocked_and_valid_cases() -> None:
    """Tests bad format, illegal/empty probe, row mismatch, zero eligible, stale updatedTime,
    sprint warning, cross-checks, blocked != wrong ID, and valid probe summary."""
    # 1. Format checks
    assert validate_event_id_format("") == (None, "empty")
    assert validate_event_id_format("abc123456") == (None, "not_digits")
    assert validate_event_id_format("https://binance.com/100048970") == (None, "not_digits")
    assert validate_event_id_format("12345") == (None, "out_of_range")
    assert validate_event_id_format("1" * 16) == (None, "out_of_range")
    assert validate_event_id_format(" 100048970 ") == (100048970, None)

    ev = {
        "id": "00000000-0000-0000-0000-000000000016",
        "status": "running",
        "start_at": _6_NOW - timedelta(days=2),
        "end_at": _6_NOW + timedelta(days=5),
    }
    det = {"extra_json": {"min_volume": "500 USD"}}
    upd_ok_ms = int((_6_NOW - timedelta(minutes=15)).timestamp() * 1000)

    # 2. HTTP 400 illegal parameter -> WRONG
    async def _h_illegal(_u: str, _b: dict[str, Any]) -> dict[str, Any]:
        raise FetchError("HTTP error: illegal parameter", status_code=400)

    res_ill = await probe_leaderboard_resource_id(StubLeaderboardHttp(_h_illegal), 999999999, ev, det, now_utc=_6_NOW)
    assert res_ill.outcome == "wrong"
    assert res_ill.reason_code == "http_illegal_param"

    # 3. Empty data -> WRONG
    async def _h_empty(_u: str, _b: dict[str, Any]) -> dict[str, Any]:
        return {"success": True, "data": {}}

    res_empty = await probe_leaderboard_resource_id(StubLeaderboardHttp(_h_empty), 999999998, ev, det, now_utc=_6_NOW)
    assert res_empty.outcome == "wrong"
    assert res_empty.reason_code == "empty_data"

    # 4. Row resourceId mismatch -> WRONG
    async def _h_mismatch(_u: str, _b: dict[str, Any]) -> dict[str, Any]:
        return {
            "success": True,
            "data": {
                "eligibleUserCount": 200,
                "updatedTime": upd_ok_ms,
                "resourceSummaryList": {
                    "total": 200,
                    "data": _6__make_growth_paas_rows(100048970, 50, row_resource_id_override=100099999),
                },
            },
        }

    res_mis = await probe_leaderboard_resource_id(StubLeaderboardHttp(_h_mismatch), 100048970, ev, det, now_utc=_6_NOW)
    assert res_mis.outcome == "wrong"
    assert res_mis.reason_code == "row_resource_id_mismatch"

    # 5. Zero eligible on running event -> WARNING (zero_eligible_running)
    async def _h_zero(_u: str, _b: dict[str, Any]) -> dict[str, Any]:
        return {
            "success": True,
            "data": {
                "eligibleUserCount": 0,
                "updatedTime": upd_ok_ms,
                "resourceSummaryList": {"total": 0, "data": []},
            },
        }

    res_zero = await probe_leaderboard_resource_id(StubLeaderboardHttp(_h_zero), 100048970, ev, det, now_utc=_6_NOW)
    assert res_zero.outcome == "warning"
    assert "zero_eligible_running" in res_zero.warning_codes

    # 6. Stale updatedTime (before event start) -> WARNING
    stale_ms = int((ev["start_at"] - timedelta(days=5)).timestamp() * 1000)

    async def _h_stale(_u: str, _b: dict[str, Any]) -> dict[str, Any]:
        return {
            "success": True,
            "data": {
                "eligibleUserCount": 500,
                "updatedTime": stale_ms,
                "resourceSummaryList": {"total": 500, "data": _6__make_growth_paas_rows(100048970, 50)},
            },
        }

    res_stale = await probe_leaderboard_resource_id(StubLeaderboardHttp(_h_stale), 100048970, ev, det, now_utc=_6_NOW)
    assert res_stale.outcome == "warning"
    assert "updated_time_before_start" in res_stale.warning_codes

    # 7. Sprint warning (proximity to known Main ID + Top-5-only reward cliff)
    async def _h_sprint(_u: str, _b: dict[str, Any]) -> dict[str, Any]:
        return {
            "success": True,
            "data": {
                "eligibleUserCount": 120,
                "updatedTime": upd_ok_ms,
                "resourceSummaryList": {
                    "total": 120,
                    "data": _6__make_growth_paas_rows(100048971, 20, sprint_top5_only=True),
                },
            },
        }

    res_sprint = await probe_leaderboard_resource_id(
        StubLeaderboardHttp(_h_sprint),
        100048971,
        ev,
        det,
        known_main_ids={100048970: "Spot Tournament S16"},
        now_utc=_6_NOW,
    )
    assert res_sprint.outcome == "warning"
    assert "sprint_pattern_proximity" in res_sprint.warning_codes
    assert "sprint_scale_heuristic" in res_sprint.warning_codes

    # 8. Cross-checks: top volume below min_volume + non-descending volumes
    async def _h_crosscheck(_u: str, _b: dict[str, Any]) -> dict[str, Any]:
        return {
            "success": True,
            "data": {
                "eligibleUserCount": 200,
                "updatedTime": upd_ok_ms,
                "resourceSummaryList": {
                    "total": 200,
                    "data": _6__make_growth_paas_rows(
                        100048970, 30, top_vol=200.0, reverse_volumes=True
                    ),
                },
            },
        }

    res_cc = await probe_leaderboard_resource_id(
        StubLeaderboardHttp(_h_crosscheck),
        100048970,
        ev,
        {"extra_json": {"min_volume": "5000 USD"}},
        now_utc=_6_NOW,
    )
    assert res_cc.outcome == "warning"
    assert "top_vol_below_min" in res_cc.warning_codes
    assert "volumes_not_descending" in res_cc.warning_codes

    # 9. Blocked probe (429 / 403 / 202 / network) != wrong ID AND logs to Error Logs
    db = InMemoryDatabase()
    err_svc = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=_6_OWNER_ID, secrets=())
    for code in (429, 403, 202, None):
        async def _h_blocked(_u: str, _b: dict[str, Any], _c: int | None = code) -> dict[str, Any]:
            raise FetchError(f"Blocked {_c}", status_code=_c)

        res_blk = await probe_leaderboard_resource_id(
            StubLeaderboardHttp(_h_blocked),
            100048970,
            ev,
            det,
            now_utc=_6_NOW,
            error_log=err_svc,
        )
        assert res_blk.outcome == "blocked"
        assert res_blk.outcome != "wrong"
    assert len(db.store.error_logs) >= 1
    assert any(e["component"] == "leaderboard" for e in db.store.error_logs)

    # 9. Valid probe returns full summary (ranked count, top volume, updatedTime)
    res_ok = await probe_leaderboard_resource_id(
        StubLeaderboardHttp(_make_valid_handler(100048970, total_users=1431, updated_ms=upd_ok_ms)),
        100048970,
        ev,
        det,
        now_utc=_6_NOW,
    )
    assert res_ok.outcome == "valid"
    assert res_ok.ranked_total == 1431
    assert res_ok.top_volume == Decimal("500000.00")
    assert res_ok.binance_updated_at is not None


@pytest.mark.asyncio
async def test_ui_wrong_id_not_saved_retry_blocked_override_and_confirm_save_updates_card() -> None:
    """End-to-end UI: wrong ID not saved + instant retry; blocked != wrong; valid confirm locks field,
    fetches full leaderboard, updates Spot card, logs audit, shows Next missing button; public blocked."""
    clear_after_1000_cache()
    db = InMemoryDatabase()
    await db.ensure_owner(_6_OWNER_ID)
    await db.upsert_user(_6_OWNER_ID, "owner")
    await db.set_user_language(_6_OWNER_ID, "en")
    await db.upsert_user(PUBLIC_ID, "public_user")
    await db.set_user_language(PUBLIC_ID, "en")

    bot = FakeBot()
    cache = BotCache()
    err_svc = ErrorLogService(db=db, bot=bot, owner_telegram_id=_6_OWNER_ID, secrets=())
    notifier = NotificationService(
        db=db, bot=bot, cache=cache, error_log=err_svc, owner_telegram_id=_6_OWNER_ID
    )
    svc = EventService(db=db, notifier=notifier, cache=cache, error_log=err_svc)

    # Ingest TWO new Spot Tournaments WITHOUT Event IDs -> owner alert fires with deep-link button!
    ev16, _ = await svc.ingest_candidate(
        _6__spot_candidate(
            "spot-s16-live",
            season=16,
            start_at=_6_NOW - timedelta(days=2),
            end_at=_6_NOW + timedelta(days=4),
        ),
        now_utc=_6_NOW,
        notify=True,
    )
    ev17, _ = await svc.ingest_candidate(
        _6__spot_candidate(
            "spot-s17-live",
            season=17,
            start_at=_6_NOW - timedelta(days=1),
            end_at=_6_NOW + timedelta(days=6),
        ),
        now_utc=_6_NOW,
        notify=True,
    )

    owner_alerts = [
        m for m in bot.sent_messages
        if m["chat_id"] == _6_OWNER_ID and "Needs Event ID" in m["text"]
    ]
    assert len(owner_alerts) == 2
    assert isinstance(owner_alerts[-1]["reply_markup"], ReplyKeyboardMarkup)
    alert_btns = extract_button_texts(owner_alerts[-1]["reply_markup"])
    assert any(b.startswith("🆔 Set Event ID:") for b in alert_btns)

    # Dynamic HTTP stub: 400 on wrong ID, 429 on blocked ID, valid 1,250 rows on 100048970
    mode = {"blocked": False}
    valid_fn = _make_valid_handler(
        100048970,
        total_users=1250,
        updated_ms=int((_6_NOW - timedelta(minutes=10)).timestamp() * 1000),
        after_1000_vol_each=800.0,  # 250 * 800 = $200,000 after-1000 vol -> 80 / 200,000 * 1000 = 0.4 BNB
    )

    async def _router(url: str, body: dict[str, Any]) -> dict[str, Any]:
        rid = int(body["resourceId"])
        if rid == 100048970 and mode["blocked"]:
            raise FetchError("HTTP 429 rate limited", status_code=429)
        return await valid_fn(url, body)

    http = StubLeaderboardHttp(_router)
    lb = LeaderboardChecker(
        http,
        db,
        notifier=notifier,
        cache=cache,
        error_log=err_svc,
        sleep_fn=_6__noop_sleep,
        page_delay_range=(0.0, 0.0),
    )
    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "settings": _6__settings(),
            "event_service": svc,
            "error_log": err_svc,
            "notifier": notifier,
            "checkers": {"leaderboard": lb},
        },
    )

    # Public user CANNOT access Event ID Setup (even via forged action)
    u_pub = FakeUpdate(PUBLIC_ID, username="public_user", text="🆔 Event ID Setup")
    await start_handlers._execute_mapped_action(
        u_pub, ctx, {}, {"action": "adm_evid_list", "page": 0}
    )
    assert "Binance Events Tracker" in u_pub.effective_message.replies[-1]["text"]
    assert "Event ID Setup" not in u_pub.effective_message.replies[-1]["text"]

    # Owner opens Event ID Setup from home -> picks S16
    await start_handlers.start_command(FakeUpdate(_6_OWNER_ID, username="owner", text="/start"), ctx)
    r_list = await tap_button(_6_OWNER_ID, "🆔 Event ID Setup (2 missing)", ctx)
    s16_btn = next(b for b in extract_button_texts(r_list["reply_markup"]) if "S16" in b)
    await tap_button(_6_OWNER_ID, s16_btn, ctx)

    # 1. Bad format -> instant reply, nothing saved, still on input screen
    r_bad_fmt = await tap_button(_6_OWNER_ID, "not-a-number", ctx)
    assert "digits only" in r_bad_fmt["text"]
    assert extract_resource_id_from_event(await db.get_event(ev16["id"]), await db.get_event_detail(ev16["id"], "en")) is None

    # 2. Wrong ID -> instant notification + Retry & Guide buttons, NOTHING saved
    r_wrong = await tap_button(_6_OWNER_ID, "999999999", ctx)
    assert "This Event ID looks wrong" in r_wrong["text"]
    assert "Please check and try another ID" in r_wrong["text"]
    wrong_btns = extract_button_texts(r_wrong["reply_markup"])
    assert "🔄 Try Another ID" in wrong_btns
    assert "📖 How to collect Event ID" in wrong_btns
    assert extract_resource_id_from_event(await db.get_event(ev16["id"]), await db.get_event_detail(ev16["id"], "en")) is None

    # 3. Tap Retry -> returns to ID entry for SAME event (S16)
    r_retry = await tap_button(_6_OWNER_ID, "🔄 Try Another ID", ctx)
    assert "Season 16" in r_retry["text"]

    # 4. Blocked probe (429) -> says verification could NOT complete (NOT wrong ID), logged in Error Logs
    mode["blocked"] = True
    r_blk = await tap_button(_6_OWNER_ID, "100048970", ctx)
    assert "Verification Could Not Complete" in r_blk["text"]
    assert "NOT marked as wrong ID" in r_blk["text"]
    assert "🔄 Retry Verification" in extract_button_texts(r_blk["reply_markup"])
    assert "⚠️ Save as Unverified" in extract_button_texts(r_blk["reply_markup"])
    assert any(e["component"] == "leaderboard" for e in db.store.error_logs)

    # 5. Unblock & tap Retry Verification -> valid probe summary + Confirm before save (NOT saved yet!)
    mode["blocked"] = False
    r_conf = await tap_button(_6_OWNER_ID, "🔄 Retry Verification", ctx)
    assert "Live Probe Passed" in r_conf["text"]
    assert "1,250" in r_conf["text"]
    assert "$500,000" in r_conf["text"]
    assert "DIFFERENT tournament" in r_conf["text"]
    assert "✅ Confirm & Save" in extract_button_texts(r_conf["reply_markup"])
    # Still not saved before confirm!
    assert extract_resource_id_from_event(await db.get_event(ev16["id"]), await db.get_event_detail(ev16["id"], "en")) is None

    # 6. Confirm & Save -> saves + locks field, fetches FULL leaderboard (13 pages), updates Spot card,
    #    logs audit, and shows Next missing event button (S17)!
    r_done = await tap_button(_6_OWNER_ID, "✅ Confirm & Save", ctx)
    assert "Event ID Saved & Locked" in r_done["text"]
    assert "100048970" in r_done["text"]
    assert "250 users" in r_done["text"]
    assert "$200,000" in r_done["text"]
    assert "~0.4 BNB" in r_done["text"]
    done_btns = extract_button_texts(r_done["reply_markup"])
    assert any(b.startswith("➡️ Next:") and "S17" in b for b in done_btns)

    # Verify DB field locked, audit logged, and public Spot card updated (WITHOUT leaking Event ID to public!)
    ev16_db = await db.get_event(ev16["id"])
    det16_en = await db.get_event_detail(ev16["id"], "en")
    snap16 = await db.get_latest_leaderboard(ev16["id"])
    assert "leaderboard_resource_id" in ev16_db["locked_fields"]
    assert "leaderboard_url" in ev16_db["locked_fields"]
    assert extract_resource_id_from_event(ev16_db, det16_en) == 100048970
    assert snap16 is not None and snap16["total_participants"] == 1250

    card_en = render_event_detail(ev16_db, det16_en, "en", snapshot=snap16)
    assert "250 users" in card_en
    assert "$200,000" in card_en
    assert "~0.4 BNB" in card_en
    assert "100048970" not in card_en  # Event ID never broadcast/exposed on public card!

    audit_actions = [a["action"] for a in db.store.audit_log]
    assert "event_id_attempt" in audit_actions
    assert "save_event_id" in audit_actions

    # 7. Tap Next button -> opens S17 directly; test unverified override after blocked probe
    next_btn = next(b for b in done_btns if b.startswith("➡️ Next:"))
    r_s17_entry = await tap_button(_6_OWNER_ID, next_btn, ctx)
    assert "Season 17" in r_s17_entry["text"]
    mode["blocked"] = True
    await tap_button(_6_OWNER_ID, "100048970", ctx)
    r_unv = await tap_button(_6_OWNER_ID, "⚠️ Save as Unverified", ctx)
    assert "Saved as Unverified" in r_unv["text"]
    det17_en = await db.get_event_detail(ev17["id"], "en")
    assert det17_en["extra_json"]["leaderboard_resource_id"] == 100048970
    assert det17_en["extra_json"]["leaderboard_resource_id_verified"] is False


@pytest.mark.asyncio
async def test_edit_details_leaderboard_resource_id_uses_same_guided_flow_and_appointed_admin_allowed() -> None:
    """Edit Details -> Leaderboard Resource ID routes through the same guided validation & appointed admin can use setup."""
    db = InMemoryDatabase()
    await db.ensure_owner(_6_OWNER_ID)
    await db.add_admin(_6_OWNER_ID, ADMIN_ID, "helper_admin")
    await db.upsert_user(ADMIN_ID, "helper_admin")
    await db.set_user_language(ADMIN_ID, "en")

    svc = EventService(db=db)
    ev, _ = await svc.ingest_candidate(
        _6__spot_candidate(
            "spot-s18-edit",
            season=18,
            start_at=_6_NOW - timedelta(days=1),
            end_at=_6_NOW + timedelta(days=5),
        ),
        now_utc=_6_NOW,
        notify=False,
    )
    http = StubLeaderboardHttp(_make_valid_handler(100049100, total_users=1050))
    lb = LeaderboardChecker(http, db, notifier=None, sleep_fn=_6__noop_sleep, page_delay_range=(0.0, 0.0))
    ctx = FakeContext(
        FakeBot(),
        {
            "db": db,
            "cache": BotCache(),
            "settings": _6__settings(),
            "event_service": svc,
            "checkers": {"leaderboard": lb},
        },
    )

    # Admin Panel home includes Event ID Setup button
    u_adm = FakeUpdate(ADMIN_ID, username="helper_admin", text="/start")
    await start_handlers.start_command(u_adm, ctx)
    adm_btns = extract_button_texts(u_adm.effective_message.replies[-1]["reply_markup"])
    assert "🆔 Event ID Setup (1 missing)" in adm_btns

    # Also verify Edit Details -> Leaderboard Resource ID enters the exact same guided screen
    await admin_handlers._edit_pick_field_screen(FakeUpdate(ADMIN_ID), ctx, ev["id"])
    r_guided = await tap_button(ADMIN_ID, "Leaderboard Resource ID", ctx)
    assert "Set Event ID (Main Leaderboard Resource ID)" in r_guided["text"]
    assert "📖 How to collect Event ID" in extract_button_texts(r_guided["reply_markup"])


# ---------------------------------------------------------------------------
# Section 7 (v1.23.0): Anti-Stall Probe Recovery + Admin Stats Probe Telemetry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v1220_transient_errors_never_stall_30min_and_client_backoff_not_escalated() -> None:
    """v1.23.0: Transient errors (timeout/503/network) use short 1m->3m->5m backoff (never 30m/hours),
    internal HTTP client backoff is NOT escalated into a 15-30m pause, and recovery clears failure state."""
    clear_after_1000_cache()
    db = InMemoryDatabase()
    err_svc = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=_2_OWNER_ID, secrets=())
    svc = EventService(db=db, error_log=err_svc)
    ev, _ = await svc.ingest_candidate(_spot_cand("spot-s16-transient", 16, 100048970), now_utc=NOW, notify=False)

    mode = {"kind": "timeout"}
    t_ms = int((NOW + timedelta(minutes=10)).timestamp() * 1000)

    async def _handler(_url: str, body: dict[str, Any]) -> dict[str, Any]:
        if mode["kind"] == "timeout":
            raise FetchError("Timeout fetching www.binance.com:/bapi/growth/...")
        if mode["kind"] == "503":
            raise FetchError("HTTP 503 from www.binance.com:/bapi/growth/...", status_code=503)
        if mode["kind"] == "client_backoff":
            raise FetchError(
                "Endpoint www.binance.com:/bapi/growth/... in polite rate-limit backoff",
                retry_after=12.0,
            )
        rid = int(body["resourceId"])
        return {
            "success": True,
            "data": {
                "eligibleUserCount": 1120,
                "updatedTime": t_ms,
                "resourceSummaryList": {
                    "total": 1120,
                    "data": _rows_for_page(rid, 1120, int(body["pageIndex"]), int(body["pageSize"])),
                },
            },
        }

    http = ProbeStubHttp(_handler)
    lb = LeaderboardChecker(
        http,
        db,
        notifier=None,
        error_log=err_svc,
        probe_interval_seconds=300,
        sleep_fn=_noop_sleep,
        page_delay_range=(0.0, 0.0),
    )

    # 1st transient timeout -> pauses only 60s (1m), NEVER 15-30m!
    assert await lb.probe_event(ev, now_mono=1000.0, now_utc=NOW) == "blocked_paused"
    st1 = lb.get_probe_status(ev["id"], event=ev, now_mono=1005.0, now_utc=NOW + timedelta(seconds=5))
    assert st1["paused"] is True and st1["paused_remaining_minutes"] == 1

    # 2nd transient (503) at +5m -> pauses only 180s (3m), so next 5m cycle ALWAYS retries!
    mode["kind"] = "503"
    assert await lb.probe_event(ev, now_mono=1300.0, now_utc=NOW + timedelta(minutes=5)) == "blocked_paused"
    st2 = lb.get_probe_status(ev["id"], event=ev, now_mono=1305.0, now_utc=NOW + timedelta(minutes=5, seconds=5))
    assert st2["paused"] is True and st2["paused_remaining_minutes"] == 3

    # 3rd failure: internal client backoff (retry_after=12s) -> short pause (30s, <= 1m), NOT 15-30m!
    mode["kind"] = "client_backoff"
    assert await lb.probe_event(ev, now_mono=1600.0, now_utc=NOW + timedelta(minutes=10)) == "blocked_paused"
    st3 = lb.get_probe_status(ev["id"], event=ev, now_mono=1605.0, now_utc=NOW + timedelta(minutes=10, seconds=5))
    assert st3["paused"] is True and st3["paused_remaining_minutes"] == 1

    # 4th failure: oversized Retry-After (e.g. 24h) on HTTP 429 -> strictly capped at MAX_PROBE_PAUSE_SECONDS (30m)!
    async def _huge_retry_handler(_url: str, _body: dict[str, Any]) -> dict[str, Any]:
        raise FetchError("HTTP 429", status_code=429, retry_after=86400.0)

    lb.http = ProbeStubHttp(_huge_retry_handler)
    assert await lb.probe_event(ev, now_mono=1700.0, now_utc=NOW + timedelta(minutes=12)) == "blocked_paused"
    st_cap = lb.get_probe_status(ev["id"], event=ev, now_mono=1701.0, now_utc=NOW + timedelta(minutes=12, seconds=1))
    assert st_cap["paused"] is True and st_cap["paused_remaining_minutes"] <= 30

    # Recovery after pause expires -> fetches fresh snapshot, triggers 1 notification, dedupes identical hash!
    lb.http = http
    mode["kind"] = "ok"
    notified: list[str] = []

    class _CountingNotifier:
        async def notify_leaderboard_update(self, event: dict[str, Any], snap_hash: str, top_10: Any, **kwargs: Any) -> None:
            notified.append(snap_hash)

    lb.notifier = _CountingNotifier()
    assert await lb.probe_event(ev, now_mono=3600.0, now_utc=NOW + timedelta(minutes=45)) == "updated"
    assert len(notified) == 1
    # Identical next probe -> unchanged, ZERO duplicate notifications
    assert await lb.probe_event(ev, now_mono=3900.0, now_utc=NOW + timedelta(minutes=50)) == "unchanged"
    assert len(notified) == 1
    st4 = lb.get_probe_status(ev["id"], event=ev, now_mono=3905.0, now_utc=NOW + timedelta(minutes=50, seconds=5))
    assert st4["paused"] is False
    tel = lb.get_probe_telemetry(now_utc=NOW + timedelta(minutes=50))
    assert tel["last_result"] == "unchanged"
    assert tel["consecutive_failures"] == 0
    assert tel["last_error"] is None


@pytest.mark.asyncio
async def test_v1220_admin_stats_shows_last_probe_time_and_result_bn_and_en() -> None:
    """v1.23.0: Admin Stats shows last leaderboard probe time & result in BN + EN (ok, stale, error)."""
    clear_after_1000_cache()
    db = InMemoryDatabase()
    await db.ensure_owner(_5_OWNER_ID)
    await db.upsert_user(_5_OWNER_ID, "owner")
    svc = EventService(db=db)
    ev, _ = await svc.ingest_candidate(_5__spot_cand("spot-s16-stats", 100048970), now_utc=_5_NOW, notify=False)

    # Stale Binance stamp: 4h 18m older than cycle time (14:59 Dhaka vs 19:17 Dhaka)
    cycle_now = datetime(2026, 12, 14, 13, 17, tzinfo=timezone.utc)
    stale_stamp = datetime(2026, 12, 14, 8, 59, tzinfo=timezone.utc)
    stale_ms = int(stale_stamp.timestamp() * 1000)

    mode = {"fail": False}

    async def _handler(_url: str, body: dict[str, Any]) -> dict[str, Any]:
        if mode["fail"]:
            raise FetchError("Timeout fetching growth-paas")
        rid = int(body["resourceId"])
        return {
            "success": True,
            "data": {
                "eligibleUserCount": 1050,
                "updatedTime": stale_ms,
                "resourceSummaryList": {
                    "total": 1050,
                    "data": _rows_for_page(rid, 1050, int(body["pageIndex"]), int(body["pageSize"])),
                },
            },
        }

    lb = LeaderboardChecker(
        _StubLbHttp(_handler),
        db,
        notifier=None,
        probe_interval_seconds=300,
        sleep_fn=_5__noop_sleep,
        page_delay_range=(0.0, 0.0),
    )
    cache = BotCache()
    ctx = FakeContext(
        FakeBot(),
        {
            "db": db,
            "cache": cache,
            "settings": _6__settings(),
            "checkers": {"leaderboard": lb},
        },
    )

    # 1. Before any probe has run -> honest "not run yet" / "এখনো চলেনি"
    await db.set_user_language(_5_OWNER_ID, "en")
    cache.invalidate_user(_5_OWNER_ID)
    u_en0 = FakeUpdate(_5_OWNER_ID)
    await admin_handlers._show_admin_stats(u_en0, ctx)
    assert "Last leaderboard probe: <i>not run yet</i>" in u_en0.effective_message.replies[-1]["text"]

    await db.set_user_language(_5_OWNER_ID, "bn")
    cache.invalidate_user(_5_OWNER_ID)
    u_bn0 = FakeUpdate(_5_OWNER_ID)
    await admin_handlers._show_admin_stats(u_bn0, ctx)
    assert "শেষ লিডারবোর্ড প্রোব: <i>এখনো চলেনি</i>" in u_bn0.effective_message.replies[-1]["text"]

    # 2. After probe cycle with stale Binance data -> shows global + per running Spot event details (EN + BN)
    await lb.run_probe_cycle(stagger=False, now_utc=cycle_now)
    await db.set_user_language(_5_OWNER_ID, "en")
    cache.invalidate_user(_5_OWNER_ID)
    u_en1 = FakeUpdate(_5_OWNER_ID)
    await admin_handlers._show_admin_stats(u_en1, ctx)
    txt_en1 = u_en1.effective_message.replies[-1]["text"]
    assert "🔎 Last leaderboard probe:" in txt_en1
    assert "updated (1/1)" in txt_en1
    assert "Binance data &gt;2h stale" in txt_en1
    assert "📡 <b>Running Spot probes:</b>" in txt_en1
    assert "Spot Season 16" in txt_en1
    assert "probe 19:17 Dhaka (updated)" in txt_en1
    assert "data 14:59 Dhaka · recv 19:17 Dhaka" in txt_en1

    await db.set_user_language(_5_OWNER_ID, "bn")
    cache.invalidate_user(_5_OWNER_ID)
    u_bn1 = FakeUpdate(_5_OWNER_ID)
    await admin_handlers._show_admin_stats(u_bn1, ctx)
    txt_bn1 = u_bn1.effective_message.replies[-1]["text"]
    assert "🔎 শেষ লিডারবোর্ড প্রোব:" in txt_bn1
    assert "আপডেট হয়েছে (1/1)" in txt_bn1
    assert "Binance ডেটা &gt;২ ঘণ্টা পুরনো" in txt_bn1
    assert "📡 <b>চলমান স্পট প্রোব (ইভেন্ট অনুযায়ী):</b>" in txt_bn1
    assert "Spot Season 16" in txt_bn1
    assert "ডেটা দুপুর ২:৫৯" in txt_bn1
    assert "পেয়েছি সন্ধ্যা ৭:১৭" in txt_bn1

    # 3. After failing probe cycle -> shows error & per-event pause/backoff state in EN + BN
    mode["fail"] = True
    await lb.run_probe_cycle(stagger=False, now_utc=cycle_now + timedelta(minutes=5))
    await db.set_user_language(_5_OWNER_ID, "en")
    cache.invalidate_user(_5_OWNER_ID)
    u_en2 = FakeUpdate(_5_OWNER_ID)
    await admin_handlers._show_admin_stats(u_en2, ctx)
    txt_en2 = u_en2.effective_message.replies[-1]["text"]
    assert "error (1: timeout)" in txt_en2
    assert "paused (timeout, resumes" in txt_en2

    await db.set_user_language(_5_OWNER_ID, "bn")
    cache.invalidate_user(_5_OWNER_ID)
    u_bn2 = FakeUpdate(_5_OWNER_ID)
    await admin_handlers._show_admin_stats(u_bn2, ctx)
    txt_bn2 = u_bn2.effective_message.replies[-1]["text"]
    assert "ত্রুটি (1টি: timeout)" in txt_bn2
    assert "বিরতিতে (timeout, শুরু" in txt_bn2


# ===========================================================================
# Section 9 (v2.2.1): Individual Acceptance Tests 01-12 (Items A & B)
# ===========================================================================

import asyncio as _v221_asyncio
import logging as _v221_logging
import time as _v221_time
import uuid as _v221_uuid
from datetime import timedelta as _v221_timedelta


async def _v221_seed_spot_event_for_lb(db: InMemoryDatabase, *, ended_hours_ago: float | None = None) -> dict[str, Any]:
    now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
    if ended_hours_ago is not None:
        start_at = now - _v221_timedelta(hours=ended_hours_ago + 168)
        end_at = now - _v221_timedelta(hours=ended_hours_ago)
        status = "ended"
    else:
        start_at = now - _v221_timedelta(days=2)
        end_at = now + _v221_timedelta(days=5)
        status = "running"

    sub = await db.get_subcategory_by_key("spot_trading_tournament")
    ev = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": f"spot-v221-{_v221_uuid.uuid4().hex[:8]}",
            "subcategory_id": sub["id"],
            "event_type": "spot_tournament",
            "status": status,
            "start_at": start_at,
            "end_at": end_at,
            "prize_pool_text": "400 BNB",
            "prize_pool_amount": Decimal("400"),
            "prize_token": "BNB",
            "is_hidden": False,
            "needs_review": False,
            "official_url": "https://www.binance.com/en/support/announcement/detail/v221spot",
            "source_hash": f"h-{_v221_uuid.uuid4().hex[:8]}",
            "locked_fields": [],
        },
        {
            "title": "Spot Tournament S17 (ALLO)",
            "short_title": "Spot S17",
            "how_to_join": "Trade ALLO/USDT",
            "reward_text": "400 BNB",
            "rank_table_json": [
                {"rank_range": "1", "reward": "4 BNB", "note": ""},
                {"rank_range": "201-1000", "reward": "160 BNB pool", "note": ""},
                {"rank_range": "Remaining", "reward": "80 BNB prop", "note": "cap 0.1 BNB"},
            ],
            "extra_json": {
                "leaderboard_resource_id": 100049999,
                "pairs": ["ALLO/USDT"],
                "min_volume": "500 USD",
            },
        },
        {
            "title": "স্পট টুর্নামেন্ট এস১৭",
            "short_title": "স্পট এস১৭",
            "how_to_join": "ট্রেড করুন",
            "reward_text": "৪০০ BNB",
            "rank_table_json": [],
            "extra_json": {},
        },
    )
    return ev


def _v221_make_gp_payload(
    *,
    updated_ms: int = 1797500000000,
    eligible: int = 500,
    total_vol: float = 12345.5,
    rows_count: int | None = None,
    page: int = 1,
    page_size: int = 100,
) -> dict[str, Any]:
    rows = []
    start_idx = (page - 1) * page_size
    remaining = max(0, eligible - start_idx)
    take = min(page_size, remaining) if rows_count is None else min(rows_count, remaining)
    for i in range(take):
        rank = start_idx + i + 1
        vol = round(max(10.0, total_vol / max(eligible, 1) - rank * 0.001), 4)
        rows.append(
            {
                "rank": rank,
                "uid": f"user_{rank:05d}",
                "nickName": f"User**{rank:03d}",
                "volume": f"{vol}",
                "estimatedReward": "10 ALLO",
            }
        )
    return {
        "success": True,
        "data": {
            "eligibleUserCount": eligible,
            "updatedTime": updated_ms,
            "totalVolume": f"{total_vol}",
            "resourceSummaryList": {
                "total": eligible,
                "data": rows,
            },
        },
    }


@pytest.mark.asyncio
async def test_v221_01_lb_probe_state_persists_to_event_extra_and_snapshot_cache() -> None:
    db = InMemoryDatabase()
    ev = await _v221_seed_spot_event_for_lb(db)
    now = datetime(2026, 12, 17, 12, 5, tzinfo=timezone.utc)

    class _Http:
        async def post_json(self, url: str, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            pno = int(json_body.get("pageIndex") or json_body.get("page") or 1)
            psz = int(json_body.get("pageSize") or 100)
            return _v221_make_gp_payload(updated_ms=1797500001000, eligible=120, total_vol=25000.5, page=pno, page_size=psz)

        async def get_json(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"data": {}}

    chk = LeaderboardChecker(db=db, http_client=_Http(), notifier=NotificationService(db=db, bot=FakeBot()))
    await chk.check_event(ev, detected_at=now)
    det_en = await db.get_event_detail(ev["id"], "en")
    state = (det_en.get("extra_json") or {}).get("leaderboard_probe_state") or {}
    snap_cache = await db.load_market_snapshot(f"lb_probe:{ev['id']}")
    assert state.get("eligible_user_count") == 120
    assert state.get("updated_at_iso") is not None
    assert state.get("last_full_hash")
    assert snap_cache is not None
    cached_payload = snap_cache["payload_json"]
    if isinstance(cached_payload, str):
        cached_payload = json.loads(cached_payload)
    assert cached_payload.get("last_full_hash") or state.get("last_full_hash")


@pytest.mark.asyncio
async def test_v221_02_lb_restart_noops_with_zero_full_fetches_when_unchanged() -> None:
    db = InMemoryDatabase()
    ev = await _v221_seed_spot_event_for_lb(db)
    now = datetime(2026, 12, 17, 12, 5, tzinfo=timezone.utc)
    calls: list[int] = []

    class _Http:
        async def post_json(self, url: str, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            pno = int(json_body.get("pageIndex") or json_body.get("page") or 1)
            psz = int(json_body.get("pageSize") or 100)
            calls.append(pno)
            return _v221_make_gp_payload(updated_ms=1797500002000, eligible=150, total_vol=15000.0, page=pno, page_size=psz)

        async def get_json(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"data": {}}

    notif1 = NotificationService(db=db, bot=FakeBot())
    chk1 = LeaderboardChecker(db=db, http_client=_Http(), notifier=notif1)
    await chk1.probe_event(ev, now_utc=now)
    first_cycle_calls = len(calls)
    assert first_cycle_calls >= 2

    # Simulated process restart: brand new LeaderboardChecker with empty in-memory state
    calls.clear()
    chk2 = LeaderboardChecker(db=db, http_client=_Http(), notifier=notif1)
    res2 = await chk2.probe_event(await db.get_event(ev["id"]), now_utc=now + _v221_timedelta(minutes=5))
    assert res2 == "unchanged"
    assert len(calls) == 1  # single light probe only, zero multi-page full fetches!


@pytest.mark.asyncio
async def test_v221_03_lb_full_fetch_same_hash_logs_explicit_diff_fields(caplog) -> None:
    db = InMemoryDatabase()
    ev = await _v221_seed_spot_event_for_lb(db)
    now = datetime(2026, 12, 17, 12, 5, tzinfo=timezone.utc)
    updated_ref = {"ms": 1797500003000}

    class _Http:
        async def post_json(self, url: str, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            pno = int(json_body.get("pageIndex") or json_body.get("page") or 1)
            psz = int(json_body.get("pageSize") or 100)
            return _v221_make_gp_payload(updated_ms=updated_ref["ms"], eligible=60, total_vol=5000.0, page=pno, page_size=psz)

        async def get_json(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"data": {}}

    chk = LeaderboardChecker(db=db, http_client=_Http(), notifier=NotificationService(db=db, bot=FakeBot()))
    await chk.probe_event(ev, now_utc=now)
    updated_ref["ms"] = 1797500099000  # probe timestamp changed while Top-10 rows stayed identical
    with caplog.at_level(_v221_logging.INFO):
        await chk.probe_event(await db.get_event(ev["id"]), now_utc=now + _v221_timedelta(minutes=5))
    assert any("full_fetch_same_hash" in rec.getMessage() and "diff=" in rec.getMessage() and "updatedTime" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_v221_04_lb_ended_event_kept_within_480h_window() -> None:
    db = InMemoryDatabase()
    now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
    ev_in = await _v221_seed_spot_event_for_lb(db, ended_hours_ago=240.0)
    ev_out = await _v221_seed_spot_event_for_lb(db, ended_hours_ago=500.0)
    probed_ids: list[str] = []

    class _Http:
        async def post_json(self, url: str, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            return _v221_make_gp_payload(eligible=50, rows_count=10, page=1)

        async def get_json(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"data": {}}

    chk = LeaderboardChecker(db=db, http_client=_Http(), notifier=NotificationService(db=db, bot=FakeBot()))
    orig_probe = chk.probe_event

    async def _wrapped(e: dict[str, Any], *, detail: dict[str, Any] | None = None, now_utc: datetime | None = None, is_startup_catchup: bool = False) -> Any:
        probed_ids.append(str(e["id"]))
        return await orig_probe(e, detail=detail, now_utc=now_utc, is_startup_catchup=is_startup_catchup)

    chk.probe_event = _wrapped  # type: ignore[method-assign]
    await chk.run_probe_cycle(stagger=False, now_utc=now)
    assert str(ev_in["id"]) in probed_ids
    assert str(ev_out["id"]) not in probed_ids


@pytest.mark.asyncio
async def test_v221_05_lb_probe_failure_fails_honestly_without_mutating_state() -> None:
    db = InMemoryDatabase()
    ev = await _v221_seed_spot_event_for_lb(db)
    now = datetime(2026, 12, 17, 12, 5, tzinfo=timezone.utc)
    fail_flag = {"on": False}

    class _Http:
        async def post_json(self, url: str, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            if fail_flag["on"]:
                raise FetchError("HTTP 503 upstream failure", status_code=503)
            pno = int(json_body.get("pageIndex") or json_body.get("page") or 1)
            psz = int(json_body.get("pageSize") or 100)
            return _v221_make_gp_payload(eligible=40, page=pno, page_size=psz)

        async def get_json(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"data": {}}

    chk = LeaderboardChecker(db=db, http_client=_Http(), notifier=NotificationService(db=db, bot=FakeBot()))
    await chk.check_event(ev, detected_at=now)
    snap_before = await db.get_latest_leaderboard(ev["id"])
    assert snap_before is not None

    fail_flag["on"] = True
    await chk.run_probe_cycle(stagger=False, now_utc=now + _v221_timedelta(minutes=5))
    snap_after = await db.get_latest_leaderboard(ev["id"])
    assert snap_after is not None and snap_after["snapshot_hash"] == snap_before["snapshot_hash"]


def test_v221_06_lb_signal_decimal_normalization_avoids_false_diff() -> None:
    from bot.checkers.leaderboard import LightProbeSignal

    sig = LightProbeSignal(
        resource_id=100049999,
        updated_at=datetime.fromtimestamp(1797500000, tz=timezone.utc),
        eligible_user_count=500,
        list_total=500,
        total_volume=Decimal("12345.5"),
    )
    upd_iso = sig.canonical_tuple()[0]
    diff_same = LeaderboardChecker._signal_diff_fields(
        (upd_iso, 500, 500, "12345.5000"),
        sig,
    )
    assert diff_same == []


@pytest.mark.asyncio
async def test_v221_07_lb_async_dedup_yields_under_pressure_low_loop_lag() -> None:
    from bot.checkers.leaderboard import deduplicate_ranked_rows_async

    rows = [{"rank": i + 1, "uid": f"u{i}", "nickName": f"U**{i}", "volume": f"{10000 - i}.25"} for i in range(4000)]
    lags: list[float] = []
    stop = _v221_asyncio.Event()

    async def _probe_loop() -> None:
        while not stop.is_set():
            t0 = _v221_time.perf_counter()
            await _v221_asyncio.sleep(0.01)
            lags.append(max(0.0, (_v221_time.perf_counter() - t0 - 0.01) * 1000.0))

    probe_task = _v221_asyncio.create_task(_probe_loop())
    deduped = await deduplicate_ranked_rows_async(rows, yield_every_rows=200, yield_every_ms=10.0)
    stop.set()
    await probe_task
    assert len(deduped) == 4000
    assert (max(lags) if lags else 0.0) < 50.0


@pytest.mark.asyncio
async def test_v221_08_lb_async_aggregates_yields_accurately() -> None:
    from bot.checkers.leaderboard import compute_leaderboard_aggregates_async

    entries = [{"rank": i + 1, "user_masked": f"U**{i}", "volume": "100.5", "uid": f"u{i}"} for i in range(2500)]
    agg = await compute_leaderboard_aggregates_async(entries, proportional_pool=Decimal("100"), token="ALLO")
    assert agg["ranked_total"] == 2500
    assert Decimal(str(agg["after_1000_total_volume"])) == Decimal("150750.0")


@pytest.mark.asyncio
async def test_v221_09_lb_multipage_fetch_keeps_low_loop_lag_across_40_pages() -> None:
    class _Http40:
        async def post_json(self, url: str, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            pno = int(json_body.get("pageIndex") or json_body.get("page") or 1)
            if pno > 40:
                return {"success": True, "data": {"eligibleUserCount": 3949, "resourceSummaryList": {"total": 3949, "data": []}}}
            cnt = 100 if pno < 40 else 49
            return _v221_make_gp_payload(eligible=3949, rows_count=cnt, page=pno, page_size=100)

    lags: list[float] = []
    stop = _v221_asyncio.Event()

    async def _ticker() -> None:
        while not stop.is_set():
            t0 = _v221_time.perf_counter()
            await _v221_asyncio.sleep(0.01)
            lags.append(max(0.0, (_v221_time.perf_counter() - t0 - 0.01) * 1000.0))

    tk = _v221_asyncio.create_task(_ticker())
    parsed = await fetch_growth_paas_leaderboard(_Http40(), 100049999, page_size=100)
    stop.set()
    await tk
    assert parsed is not None
    assert parsed.pages_fetched >= 40
    assert (max(lags) if lags else 0.0) < 50.0


@pytest.mark.asyncio
async def test_v221_10_lb_multipage_pauses_cleanly_under_interactive_pressure_without_losing_progress() -> None:
    from bot.perf import GLOBAL_PERF

    fetched_pages: list[int] = []

    class _HttpPress:
        async def post_json(self, url: str, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            pno = int(json_body.get("pageIndex") or json_body.get("page") or 1)
            fetched_pages.append(pno)
            return _v221_make_gp_payload(eligible=300, rows_count=100 if pno <= 3 else 0, page=pno, page_size=100)

    GLOBAL_PERF.active_interactive_taps += 1
    try:
        async def _release_pressure() -> None:
            await _v221_asyncio.sleep(0.03)
            GLOBAL_PERF.active_interactive_taps = max(0, GLOBAL_PERF.active_interactive_taps - 1)

        rel = _v221_asyncio.create_task(_release_pressure())
        parsed = await fetch_growth_paas_leaderboard(_HttpPress(), 100049999, page_size=100)
        await rel
    finally:
        GLOBAL_PERF.active_interactive_taps = 0
    assert parsed is not None
    assert fetched_pages[0] == 1 and set(fetched_pages[:3]) == {1, 2, 3}
    assert fetched_pages.count(1) == 1  # never restarted back at page 1


@pytest.mark.asyncio
async def test_v221_11_http_client_offloads_large_json_parse_to_thread() -> None:
    import bot.checkers.http_client as hc

    big_payload = {"data": [{"idx": i, "pad": "x" * 60} for i in range(600)]}
    raw_bytes = json.dumps(big_payload).encode("utf-8")
    assert len(raw_bytes) >= 32_768

    class _Resp:
        status_code = 200
        headers: dict[str, str] = {}
        content = raw_bytes

        def raise_for_status(self) -> None:
            return None

        async def aread(self) -> bytes:
            return raw_bytes

        async def aiter_bytes(self):
            yield raw_bytes

        @property
        def text(self) -> str:
            return raw_bytes.decode("utf-8")

    class _StreamCtx:
        async def __aenter__(self) -> _Resp:
            return _Resp()

        async def __aexit__(self, *_a: Any) -> bool:
            return False

    class _FakeInnerClient:
        def stream(self, *_a: Any, **_kw: Any) -> _StreamCtx:
            return _StreamCtx()

        async def get(self, *_a: Any, **_kw: Any) -> _Resp:
            return _Resp()

        async def aclose(self) -> None:
            return None

    client = OfficialBinanceClient()
    client._client = _FakeInnerClient()  # type: ignore[assignment]
    called_to_thread: list[bool] = []
    orig_to_thread = hc.asyncio.to_thread

    async def _spy_to_thread(fn: Any, *args: Any, **kwargs: Any) -> Any:
        called_to_thread.append(True)
        return await orig_to_thread(fn, *args, **kwargs)

    hc.asyncio.to_thread = _spy_to_thread  # type: ignore[assignment]
    try:
        res = await client.get_json("https://www.binance.com/bapi/composite/v1/public/cms/article/list/query")
    finally:
        hc.asyncio.to_thread = orig_to_thread  # type: ignore[assignment]
    assert called_to_thread and len(res["data"]) == 600


@pytest.mark.asyncio
async def test_v221_12_lb_hash_unchanged_suppresses_duplicate_broadcast() -> None:
    db = InMemoryDatabase()
    await db.upsert_user(99101, "lbuser")
    await db.set_user_language(99101, "en")
    bot = FakeBot()
    notif = NotificationService(db=db, bot=bot)
    ev = await _v221_seed_spot_event_for_lb(db)
    now = datetime(2026, 12, 17, 12, 5, tzinfo=timezone.utc)

    class _Http:
        async def post_json(self, url: str, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            pno = int(json_body.get("pageIndex") or json_body.get("page") or 1)
            psz = int(json_body.get("pageSize") or 100)
            return _v221_make_gp_payload(eligible=50, page=pno, page_size=psz)

        async def get_json(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"data": {}}

    chk = LeaderboardChecker(db=db, http_client=_Http(), notifier=notif)
    await chk.check_event(ev, detected_at=now)
    sent_first = len(bot.sent_messages)
    await chk.check_event(await db.get_event(ev["id"]), detected_at=now + _v221_timedelta(minutes=5))
    assert len(bot.sent_messages) == sent_first


# ===========================================================================
# v2.2.3 Section 9 — 17 Individual Rank-1,001 Volume & Consistency Tests
# ===========================================================================


def _v223_make_gp_rows(
    total: int,
    resource_id: int,
    *,
    rank_1001_vol: Decimal | str = Decimal("48250"),
    other_after_vol: Decimal = Decimal("500"),
    row_mutator: Any = None,
) -> list[dict[str, Any]]:
    """Build production-shaped Binance growth-paas rows at pageSize=100 precision."""
    rows: list[dict[str, Any]] = []
    for pos in range(1, total + 1):
        if pos <= 1000:
            vol_val: Any = str(Decimal("500000") - Decimal(pos) * Decimal("400"))
        elif pos == 1001:
            vol_val = str(rank_1001_vol) if not isinstance(rank_1001_vol, str) else rank_1001_vol
        else:
            vol_val = str(other_after_vol)
        row: dict[str, Any] = {
            "resourceId": resource_id,
            "sequence": pos,
            "userId": f"{10 + (pos % 89)}****{10 + (pos % 89)}",
            "nickName": f"Trader***{pos}",
            "tradingVolume": vol_val,
            "rewardCount": "0",
            "optInId": f"opt_{resource_id}_{pos}",
        }
        if row_mutator is not None:
            row = row_mutator(pos, row)
        rows.append(row)
    return rows


class _V223PaginatedGpHttp:
    """Stub Binance HTTP server paginating growth-paas responses at pageSize=10 / 100."""

    def __init__(
        self,
        *,
        resource_id: int,
        rows_fn: Any,
        updated_ms_fn: Any,
        eligible_fn: Any | None = None,
    ) -> None:
        self.resource_id = resource_id
        self.rows_fn = rows_fn
        self.updated_ms_fn = updated_ms_fn
        self.eligible_fn = eligible_fn
        self.probe_calls: list[dict[str, Any]] = []
        self.full_page_calls: list[dict[str, Any]] = []

    async def post_json(self, url: str, json_body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        assert "growth-paas" in url
        pno = int(json_body.get("pageIndex") or 1)
        psz = int(json_body.get("pageSize") or 100)
        rows = self.rows_fn()
        if psz <= 10:
            self.probe_calls.append({"pageIndex": pno, "pageSize": psz, "resourceId": self.resource_id})
        else:
            self.full_page_calls.append({"pageIndex": pno, "pageSize": psz, "resourceId": self.resource_id})
        start = (pno - 1) * psz
        end = start + psz
        elig = self.eligible_fn(rows) if self.eligible_fn is not None else len(rows)
        return {
            "success": True,
            "data": {
                "eligibleUserCount": elig,
                "updatedTime": self.updated_ms_fn(),
                "resourceSummaryList": {
                    "total": len(rows),
                    "data": rows[start:end],
                },
            },
        }

    async def get_json(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
        return {"data": {}}


async def _v223_setup_spot_event(
    db: InMemoryDatabase,
    *,
    slug: str = "spot-v223-s17",
    season: int = 17,
    resource_id: int = 100055001,
    status: str = "running",
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    ref_now = now_utc or datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    start_at = ref_now - _v221_timedelta(days=3)
    end_at = ref_now + _v221_timedelta(days=4) if status == "running" else ref_now - _v221_timedelta(days=2)
    await db.ensure_owner(100001)
    svc = EventService(db=db)
    cand = _spot_cand(slug, season, resource_id)
    cand.start_at = start_at
    cand.end_at = ref_now + _v221_timedelta(days=4)
    ev, _ = await svc.ingest_candidate(cand, now_utc=ref_now, notify=False)
    assert ev is not None
    if status == "ended":
        db.store.events[ev["id"]]["status"] = "ended"
        db.store.events[ev["id"]]["end_at"] = ref_now - _v221_timedelta(days=2)
        ev = await db.get_event(ev["id"])
    return ev


@pytest.mark.asyncio
async def test_v223_01_large_leaderboard_3949_rows_40_pages_bn_line() -> None:
    _AFTER_1000_RAW_BY_HASH.clear()
    _AFTER_1000_COMPUTE_CACHE.clear()
    db = InMemoryDatabase()
    rid = 100055001
    ev = await _v223_setup_spot_event(db, slug="spot-v223-t01", resource_id=rid)
    rows = _v223_make_gp_rows(3949, rid, rank_1001_vol=Decimal("48250"), other_after_vol=Decimal("500"))
    upd_ms = int(datetime(2026, 12, 18, 8, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: rows, updated_ms_fn=lambda: upd_ms)
    lb = LeaderboardChecker(http, db, notifier=None, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))

    changed = await lb.check_event(ev)
    assert changed is True
    assert len(http.full_page_calls) == 40
    res = lb._last_fetch_result.get(ev["id"])
    assert res is not None and res.after_1000_count == 2949 and res.rank_1001_volume == Decimal("48250")

    det_bn = await db.get_event_detail(ev["id"], "bn")
    snap = await db.get_latest_leaderboard(ev["id"])
    bn_card = render_event_detail(ev, det_bn, "bn", snapshot=snap)
    assert "👥 Top 1,000-এর পরে: <b>2,949 জন</b> · Rank 1,001-এর volume: <b>$48,250</b>" in bn_card


@pytest.mark.asyncio
async def test_v223_02_large_leaderboard_en_mirror_line() -> None:
    db = InMemoryDatabase()
    rid = 100055002
    ev = await _v223_setup_spot_event(db, slug="spot-v223-t02", resource_id=rid)
    rows = _v223_make_gp_rows(3949, rid, rank_1001_vol=Decimal("48250"), other_after_vol=Decimal("500"))
    upd_ms = int(datetime(2026, 12, 18, 8, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: rows, updated_ms_fn=lambda: upd_ms)
    lb = LeaderboardChecker(http, db, notifier=None, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))
    await lb.check_event(ev)
    det_en = await db.get_event_detail(ev["id"], "en")
    snap = await db.get_latest_leaderboard(ev["id"])
    en_card = render_event_detail(ev, det_en, "en", snapshot=snap)
    assert "👥 After Top 1,000: <b>2,949 users</b> · Rank 1,001 volume: <b>$48,250</b>" in en_card


@pytest.mark.asyncio
async def test_v223_03_notification_style_a_bn_en_carry_extended_line() -> None:
    db = InMemoryDatabase()
    await db.upsert_user(71001, "user_en")
    await db.set_user_language(71001, "en")
    await db.upsert_user(71002, "user_bn")
    await db.set_user_language(71002, "bn")
    bot = FakeBot()
    notif = NotificationService(db=db, bot=bot)
    rid = 100055003
    ev = await _v223_setup_spot_event(db, slug="spot-v223-t03", resource_id=rid)
    rows = _v223_make_gp_rows(3949, rid, rank_1001_vol=Decimal("48250"), other_after_vol=Decimal("500"))
    upd_ms = int(datetime(2026, 12, 18, 8, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: rows, updated_ms_fn=lambda: upd_ms)
    lb = LeaderboardChecker(http, db, notifier=notif, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))

    assert await lb.check_event(ev) is True
    assert len(bot.sent_messages) == 2
    en_msg = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 71001)
    bn_msg = next(m["text"] for m in bot.sent_messages if m["chat_id"] == 71002)
    assert "👥 After Top 1,000: <b>2,949 users</b> · Rank 1,001 volume: <b>$48,250</b>" in en_msg
    assert "👥 Top 1,000-এর পরে: <b>2,949 জন</b> · Rank 1,001-এর volume: <b>$48,250</b>" in bn_msg


@pytest.mark.asyncio
async def test_v223_04_exact_1001_ranked_users_count_1_and_cutoff() -> None:
    db = InMemoryDatabase()
    rid = 100055004
    ev = await _v223_setup_spot_event(db, slug="spot-v223-t04", resource_id=rid)
    rows = _v223_make_gp_rows(1001, rid, rank_1001_vol=Decimal("48250"))
    upd_ms = int(datetime(2026, 12, 18, 8, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: rows, updated_ms_fn=lambda: upd_ms)
    lb = LeaderboardChecker(http, db, notifier=None, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))
    await lb.check_event(ev)
    snap = await db.get_latest_leaderboard(ev["id"])
    en_card = render_event_detail(ev, await db.get_event_detail(ev["id"], "en"), "en", snapshot=snap)
    bn_card = render_event_detail(ev, await db.get_event_detail(ev["id"], "bn"), "bn", snapshot=snap)
    assert "👥 After Top 1,000: <b>1 users</b> · Rank 1,001 volume: <b>$48,250</b>" in en_card
    assert "👥 Top 1,000-এর পরে: <b>1 জন</b> · Rank 1,001-এর volume: <b>$48,250</b>" in bn_card


@pytest.mark.asyncio
async def test_v223_05_exact_1000_ranked_users_omits_rank_1001_text() -> None:
    db = InMemoryDatabase()
    await db.upsert_user(71005, "u5")
    await db.set_user_language(71005, "en")
    bot = FakeBot()
    notif = NotificationService(db=db, bot=bot)
    rid = 100055005
    ev = await _v223_setup_spot_event(db, slug="spot-v223-t05", resource_id=rid)
    rows = _v223_make_gp_rows(1000, rid)
    upd_ms = int(datetime(2026, 12, 18, 8, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: rows, updated_ms_fn=lambda: upd_ms)
    lb = LeaderboardChecker(http, db, notifier=notif, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))
    await lb.check_event(ev)
    snap = await db.get_latest_leaderboard(ev["id"])
    en_card = render_event_detail(ev, await db.get_event_detail(ev["id"], "en"), "en", snapshot=snap)
    bn_card = render_event_detail(ev, await db.get_event_detail(ev["id"], "bn"), "bn", snapshot=snap)
    assert "Rank 1,001" not in en_card
    assert "Rank 1,001" not in bn_card
    assert bot.sent_messages and "Rank 1,001" not in bot.sent_messages[0]["text"]


def test_v223_06_below_1000_ranked_users_598_count_only_structure() -> None:
    from bot.formatting import format_after_1000_users_line

    en_line = format_after_1000_users_line(598, "en", rank_1001_volume=None)
    bn_line = format_after_1000_users_line(598, "bn", rank_1001_volume=None)
    assert en_line == "👥 After Top 1,000: <b>598 users</b>"
    assert bn_line == "👥 Top 1,000-এর পরে: <b>৫৯৮ জন</b>"
    rows = _v223_make_gp_rows(598, 100055006)
    agg = compute_leaderboard_aggregates(rows)
    assert agg["after_1000_count"] == 0 and agg["rank_1001_volume"] is None


def test_v223_07_tie_at_boundary_ranks_1000_and_1001_equal_volume() -> None:
    rows = _v223_make_gp_rows(1200, 100055007)
    rows[999]["sequence"] = 1000
    rows[999]["tradingVolume"] = "12345.00"
    rows[1000]["sequence"] = 1000
    rows[1000]["tradingVolume"] = "12345.00"
    rows[1001]["sequence"] = 1002
    rows[1001]["tradingVolume"] = "11000.00"
    agg = compute_leaderboard_aggregates(rows)
    assert agg["ranked_total"] == 1200
    assert agg["after_1000_count"] == 200
    assert agg["rank_1001_volume"] == Decimal("12345.00")


def test_v223_08_tie_group_spanning_positions_998_to_1005() -> None:
    rows = _v223_make_gp_rows(1100, 100055008)
    for pos in range(998, 1006):
        rows[pos - 1]["sequence"] = 998
        rows[pos - 1]["tradingVolume"] = "33333.25"
    agg = compute_leaderboard_aggregates(rows)
    assert agg["ranked_total"] == 1100
    assert agg["after_1000_count"] == 100
    assert agg["rank_1001_volume"] == Decimal("33333.25")


@pytest.mark.asyncio
async def test_v223_09_duplicate_optin_id_straddling_page_10_and_11() -> None:
    db = InMemoryDatabase()
    rid = 100055009
    ev = await _v223_setup_spot_event(db, slug="spot-v223-t09", resource_id=rid)
    rows = _v223_make_gp_rows(1101, rid, rank_1001_vol=Decimal("41000"))
    # Page 10 last row (idx 999) and Page 11 first row (idx 1000) share exact optInId;
    # distinct position 1,001 after dedupe becomes old idx 1001 (tradingVolume=40555).
    rows[1000]["optInId"] = rows[999]["optInId"]
    rows[1000]["tradingVolume"] = rows[999]["tradingVolume"]
    rows[1001]["optInId"] = f"opt_{rid}_distinct_1001"
    rows[1001]["tradingVolume"] = "40555"

    upd_ms = int(datetime(2026, 12, 18, 9, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: rows, updated_ms_fn=lambda: upd_ms)
    lb = LeaderboardChecker(http, db, notifier=None, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))
    await lb.check_event(ev)
    res = lb._last_fetch_result.get(ev["id"])
    assert res is not None
    assert res.ranked_total == 1100
    assert res.after_1000_count == 100
    assert res.rank_1001_volume == Decimal("40555")
    en_card = render_event_detail(ev, await db.get_event_detail(ev["id"], "en"), "en", snapshot=await db.get_latest_leaderboard(ev["id"]))
    assert "👥 After Top 1,000: <b>100 users</b> · Rank 1,001 volume: <b>$40,555</b>" in en_card


@pytest.mark.asyncio
async def test_v223_10_malformed_rank_1001_row_logs_warning_no_zero_and_still_notifies(caplog: Any) -> None:
    db = InMemoryDatabase()
    await db.upsert_user(71010, "u10")
    await db.set_user_language(71010, "en")
    bot = FakeBot()
    notif = NotificationService(db=db, bot=bot)
    rid = 100055010
    ev = await _v223_setup_spot_event(db, slug="spot-v223-t10", resource_id=rid)
    rows = _v223_make_gp_rows(1200, rid, rank_1001_vol="NOT_A_NUMBER", other_after_vol=Decimal("500"))
    upd_ms = int(datetime(2026, 12, 18, 8, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: rows, updated_ms_fn=lambda: upd_ms)
    lb = LeaderboardChecker(http, db, notifier=notif, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))

    with caplog.at_level("WARNING"):
        changed = await lb.check_event(ev)
    assert changed is True
    assert any("leaderboard_rank_1001_malformed_volume" in r.message for r in caplog.records)
    assert len(bot.sent_messages) == 1
    msg = bot.sent_messages[0]["text"]
    assert "👥 After Top 1,000: <b>200 users</b>" in msg
    assert "Rank 1,001" not in msg
    assert "$0" not in msg


@pytest.mark.parametrize(
    ("raw_cutoff", "expected"),
    [
        (Decimal("500"), "$500"),
        (Decimal("48250"), "$48,250"),
        (Decimal("1250000"), "$1,250,000"),
        (Decimal("48250.75"), "$48,251"),
    ],
)
def test_v223_11_formatting_cutoffs_exact_whole_usd_both_langs(raw_cutoff: Decimal, expected: str) -> None:
    from bot.formatting import format_after_1000_users_line

    en_line = format_after_1000_users_line(2949, "en", rank_1001_volume=raw_cutoff)
    bn_line = format_after_1000_users_line(2949, "bn", rank_1001_volume=raw_cutoff)
    assert en_line == f"👥 After Top 1,000: <b>2,949 users</b> · Rank 1,001 volume: <b>{expected}</b>"
    assert bn_line == f"👥 Top 1,000-এর পরে: <b>2,949 জন</b> · Rank 1,001-এর volume: <b>{expected}</b>"
    assert not SCI_NOTATION_RE.search(en_line)
    assert not SCI_NOTATION_RE.search(bn_line)


@pytest.mark.asyncio
async def test_v223_12_unavailable_after_1000_state_clears_previous_rank_1001() -> None:
    db = InMemoryDatabase()
    rid = 100055012
    ev = await _v223_setup_spot_event(db, slug="spot-v223-t12", resource_id=rid)
    state = {"rows": _v223_make_gp_rows(1500, rid, rank_1001_vol=Decimal("48250"))}
    upd_ms = [int(datetime(2026, 12, 18, 8, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)]
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: state["rows"], updated_ms_fn=lambda: upd_ms[0])
    lb = LeaderboardChecker(http, db, notifier=None, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))

    assert await lb.check_event(ev) is True
    snap1 = await db.get_latest_leaderboard(ev["id"])
    assert "$48,250" in render_event_detail(ev, await db.get_event_detail(ev["id"], "en"), "en", snapshot=snap1)

    # Now transition to unavailable/under-1000 snapshot
    state["rows"] = _v223_make_gp_rows(800, rid)
    upd_ms[0] += 3_600_000
    assert await lb.check_event(ev) is True
    snap2 = await db.get_latest_leaderboard(ev["id"])
    en_card2 = render_event_detail(ev, await db.get_event_detail(ev["id"], "en"), "en", snapshot=snap2)
    assert "Rank 1,001" not in en_card2
    assert "$48,250" not in en_card2


@pytest.mark.asyncio
async def test_v223_13_cross_surface_snapshot_consistency_card_notify_countdown_advisor() -> None:
    from bot.formatting import render_leaderboard_notification_short, render_spot_countdown_alert
    from bot.services.advisor_analytics import build_advisor_snapshot, invalidate_advisor_snapshot_cache

    invalidate_advisor_snapshot_cache()
    db = InMemoryDatabase()
    rid = 100055013
    ev = await _v223_setup_spot_event(db, slug="spot-v223-t13", resource_id=rid)
    rows = _v223_make_gp_rows(2000, rid, rank_1001_vol=Decimal("48250"), other_after_vol=Decimal("500"))
    upd_dt = datetime(2026, 12, 18, 8, 59, 59, tzinfo=timezone.utc)
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: rows, updated_ms_fn=lambda: int(upd_dt.timestamp() * 1000))
    lb = LeaderboardChecker(http, db, notifier=None, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))
    await lb.check_event(ev)

    det_en = await db.get_event_detail(ev["id"], "en")
    snap = await db.get_latest_leaderboard(ev["id"])
    card = render_event_detail(ev, det_en, "en", snapshot=snap)
    notif_live = render_leaderboard_notification_short(ev, det_en, "en", snapshot=snap, binance_updated_at=upd_dt, is_final=False)
    notif_final = render_leaderboard_notification_short(ev, det_en, "en", snapshot=snap, binance_updated_at=upd_dt, is_final=True)
    countdown = render_spot_countdown_alert(ev, det_en, "en", 120, snapshot=snap)
    adv_snap = await build_advisor_snapshot(db=db, now_utc=upd_dt + _v221_timedelta(minutes=5))
    adv_ev = adv_snap.by_id[ev["id"]]

    assert "$48,250" in card
    assert "$48,250" in notif_live
    assert "$48,250" in notif_final
    assert "$48,250" in countdown
    assert adv_ev.rank_1001_volume == Decimal("48250")


@pytest.mark.asyncio
async def test_v223_14_hash_change_on_rank_1001_only_notifies_once_and_identical_sends_zero() -> None:
    db = InMemoryDatabase()
    await db.upsert_user(71014, "u14")
    await db.set_user_language(71014, "en")
    bot = FakeBot()
    notif = NotificationService(db=db, bot=bot)
    rid = 100055014
    ev = await _v223_setup_spot_event(db, slug="spot-v223-t14", resource_id=rid)
    rows1 = _v223_make_gp_rows(1200, rid, rank_1001_vol=Decimal("48250"), other_after_vol=Decimal("500"))
    state = {"rows": rows1}
    upd_ms = int(datetime(2026, 12, 18, 8, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: state["rows"], updated_ms_fn=lambda: upd_ms)
    lb = LeaderboardChecker(http, db, notifier=notif, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))

    assert await lb.check_event(ev) is True
    assert len(bot.sent_messages) == 1
    assert "$48,250" in bot.sent_messages[0]["text"]
    hash1 = (await db.get_latest_leaderboard(ev["id"]))["snapshot_hash"]

    # Byte-identical snapshot -> 0 notifications
    assert await lb.check_event(ev) is False
    assert len(bot.sent_messages) == 1

    # Change ONLY Rank 1,001 volume while keeping after-1,000 total equal (shift 750 between 1001 & 1002)
    rows2 = _v223_make_gp_rows(1200, rid, rank_1001_vol=Decimal("49000"), other_after_vol=Decimal("500"))
    rows2[1001]["tradingVolume"] = "0"  # keep sum equal across after_rows while changing rank 1,001!
    rows1[1001]["tradingVolume"] = "750"
    from bot.checkers.leaderboard import compute_leaderboard_hash

    h_with_diff_r1001 = compute_leaderboard_hash(
        top_10=[{"rank": r["sequence"], "user_masked": r["nickName"], "volume": r["tradingVolume"], "reward": r["rewardCount"]} for r in rows2[:10]],
        total_participants=1200,
        total_volume=Decimal("148250"),
        after_1000_count=200,
        after_1000_total_volume=Decimal("148250"),
        rank_1001_volume=Decimal("49000"),
    )
    assert h_with_diff_r1001 != hash1

    state["rows"] = rows2
    assert await lb.check_event(ev) is True
    assert len(bot.sent_messages) == 2
    assert "$49,000" in bot.sent_messages[1]["text"]


@pytest.mark.asyncio
async def test_v223_15_no_extra_upstream_calls_probe_unchanged_and_card_render_zero() -> None:
    db = InMemoryDatabase()
    rid = 100055015
    ev = await _v223_setup_spot_event(db, slug="spot-v223-t15", resource_id=rid)
    rows = _v223_make_gp_rows(1500, rid, rank_1001_vol=Decimal("48250"))
    upd_ms = int(datetime(2026, 12, 18, 8, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: rows, updated_ms_fn=lambda: upd_ms)
    lb = LeaderboardChecker(http, db, notifier=None, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))

    # First probe builds stored snapshot
    assert await lb.probe_event(ev) == "updated"
    http.probe_calls.clear()
    http.full_page_calls.clear()

    # Unchanged probe cycle: 1 light probe (pageSize=10), 0 full pagination calls
    assert await lb.probe_event(ev) == "unchanged"
    assert len(http.probe_calls) == 1
    assert len(http.full_page_calls) == 0

    # Rendering BN and EN cards performs 0 upstream calls
    snap = await db.get_latest_leaderboard(ev["id"])
    render_event_detail(ev, await db.get_event_detail(ev["id"], "en"), "en", snapshot=snap)
    render_event_detail(ev, await db.get_event_detail(ev["id"], "bn"), "bn", snapshot=snap)
    assert len(http.probe_calls) == 1
    assert len(http.full_page_calls) == 0


@pytest.mark.asyncio
async def test_v223_16_ended_event_final_update_within_20_day_window() -> None:
    now_ref = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    db = InMemoryDatabase()
    await db.upsert_user(71016, "u16")
    await db.set_user_language(71016, "en")
    bot = FakeBot()
    notif = NotificationService(db=db, bot=bot)
    rid = 100055016
    ev = await _v223_setup_spot_event(db, slug="spot-v223-t16", resource_id=rid, status="ended", now_utc=now_ref)
    rows = _v223_make_gp_rows(1500, rid, rank_1001_vol=Decimal("48250"))
    upd_ms = int((now_ref - _v221_timedelta(hours=1)).timestamp() * 1000)
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: rows, updated_ms_fn=lambda: upd_ms)
    lb = LeaderboardChecker(http, db, notifier=notif, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))

    assert await lb.probe_event(ev, now_utc=now_ref) == "updated"
    assert len(bot.sent_messages) == 1
    final_msg = bot.sent_messages[0]["text"]
    assert "👥 After Top 1,000: <b>500 users</b> · Rank 1,001 volume: <b>$48,250</b>" in final_msg
    # Past 20-day window -> settled
    assert await lb.probe_event(ev, now_utc=now_ref + _v221_timedelta(days=25)) == "skipped_post_end_settled"


@pytest.mark.asyncio
async def test_v223_17_admin_preview_equals_user_view_bn_and_en() -> None:
    from bot.handlers.admin import _show_admin_preview_card

    db = InMemoryDatabase()
    await db.ensure_owner(100001)
    rid = 100055017
    ev = await _v223_setup_spot_event(db, slug="spot-v223-t17", resource_id=rid)
    rows = _v223_make_gp_rows(1500, rid, rank_1001_vol=Decimal("48250"))
    upd_ms = int(datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc).timestamp() * 1000)
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: rows, updated_ms_fn=lambda: upd_ms)
    lb = LeaderboardChecker(http, db, notifier=None, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))
    await lb.check_event(ev)

    snap = await db.get_latest_leaderboard(ev["id"])
    for lang in ("en", "bn"):
        await db.set_user_language(100001, lang)
        det = await db.get_event_detail(ev["id"], lang)
        user_card = render_event_detail(ev, det, lang, snapshot=snap)
        bot = FakeBot()
        upd = FakeUpdate(user_id=100001, text="/admin", callback_data=f"adm:ev:preview:{ev['id']}")
        ctx = FakeContext(bot=bot, bot_data={"db": db})
        await _show_admin_preview_card(upd, ctx, ev["id"], lang)
        admin_text = (
            upd.callback_query.edits[-1]["text"]
            if (upd.callback_query and upd.callback_query.edits)
            else upd.effective_message.replies[-1]["text"]
        )
        user_line = next(ln for ln in user_card.splitlines() if ln.startswith("👥"))
        admin_line = next(ln for ln in admin_text.splitlines() if ln.startswith("👥"))
        assert admin_line == user_line



@pytest.mark.asyncio
async def test_v224_41_rank_1001_line_and_leaderboard_hash_unchanged() -> None:
    """Rank 1,001 line in Spot BN+EN cards & identical SHA256 leaderboard snapshot dedupe remain intact."""
    db = InMemoryDatabase()
    await db.ensure_owner(100001)
    rid = 100055224
    ev = await _v223_setup_spot_event(db, slug="spot-v224-t41", resource_id=rid)
    rows = _v223_make_gp_rows(1500, rid, rank_1001_vol=Decimal("48250"))
    upd_ms = int(datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc).timestamp() * 1000)
    http = _V223PaginatedGpHttp(resource_id=rid, rows_fn=lambda: rows, updated_ms_fn=lambda: upd_ms)
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    lb = LeaderboardChecker(http, db, notifier=notifier, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))

    changed1 = await lb.check_event(ev)
    assert changed1 is True
    snap1 = await db.get_latest_leaderboard(ev["id"])
    assert snap1 is not None
    # Identical payload on 2nd check produces exact same hash -> zero duplicate snapshot/notifications!
    changed2 = await lb.check_event(ev)
    assert changed2 is False

    for lang in ("en", "bn"):
        det = await db.get_event_detail(ev["id"], lang)
        card = render_event_detail(ev, det, lang, snapshot=snap1)
        assert "$48,250" in card
        if lang == "en":
            assert "After Top 1,000:" in card
            assert "Rank 1,001 volume: <b>$48,250</b>" in card
        else:
            assert "১,০০০" in card or "Rank 1,001" in card
