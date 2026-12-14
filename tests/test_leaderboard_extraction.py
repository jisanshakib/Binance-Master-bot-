"""Tests for real Binance growth-paas leaderboard pagination, After-Top-1,000 Decimal math,
failure isolation, restart durability, Main vs Sprint separation, and Step 3a admin manual fallback.
"""

from __future__ import annotations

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
from tests.test_spot_short_card import SEASON_15_SENT_ANNOUNCEMENT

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
    assert "🕐 Binance data:" in en_card and "18:00 Dhaka" in en_card and "Received" in en_card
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
        assert "🕐 Binance data:" in en_card and "23:59 Dhaka" in en_card and "Received" in en_card
        assert "👥 Top 1,000-এর পরে: <b>৫০ জন</b>" in bn_card
        assert "📈 মোট volume: <b>$26,000</b>" in bn_card
        assert "🎁 প্রতি 1,000 volume-এ: <b>~61,538 SENT</b>" in bn_card
        assert "🔒 Cap: 2,000 SENT" in bn_card
        assert "🕐 Binance data:" in bn_card and "23:59 Dhaka" in bn_card and "Update পেয়েছি" in bn_card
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
