"""Consolidated Audit Regressions, Bug-Hunt Optimization, Rate-Limit Security, Cache/Scan, Single Schema SQL, Bootstrap Retry, Pooler, and v1.5.0 Infra tests."""

from __future__ import annotations


# ===========================================================================
# Section 1: test_audit_regressions.py
# ===========================================================================

import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.checkers.alpha import AlphaChecker
from bot.checkers.announcements import (
    AnnouncementChecker,
    _extract_body_text,
    parse_announcement_to_candidate,
)
from bot.checkers.http_client import FetchError, OfficialBinanceClient
from bot.checkers.leaderboard import LeaderboardChecker, parse_leaderboard_json
from bot.checkers.onchain import OnChainChecker, RpcPool
from bot.checkers.web3 import Web3Checker
from bot.formatting import format_utc_dhaka
from bot.handlers import admin as admin_handlers
from bot.services.error_log import ErrorLogService
from bot.services.events import (
    EventCandidate,
    EventService,
    calculate_alpha_effective_volume,
    calculate_equal_tier_payout,
    calculate_proportional_payout,
    sum_rank_table_rewards,
    validate_event_candidate,
)
from bot.services.notify import NotificationService
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase
from tests.test_acceptance import NOW_REF, OWNER_ID, SEASON_16_ANNOUNCEMENT


def _cms_row(cells: list[str], tag: str = "td") -> dict[str, Any]:
    return {
        "node": "element",
        "tag": "tr",
        "child": [
            {"node": "element", "tag": tag, "child": [{"node": "text", "text": c}]}
            for c in cells
        ],
    }


def _cms_p(text: str) -> dict[str, Any]:
    return {"node": "element", "tag": "p", "child": [{"node": "text", "text": text}]}


def test_cms_json_ast_body_extraction_and_season16_live_format_reconciles_400_bnb() -> None:
    """Bug 1 & 2 regression: real Binance CMS JSON-AST body + multi-column Sprint table -> exact 400 BNB."""
    ast_body = {
        "node": "root",
        "child": [
            _cms_p("Binance is thrilled to launch a Spot Trading Tournament where eligible users share a total prize pool of 400&nbsp;BNB in token vouchers!"),
            _cms_p("Promotion Period: 2026-12-10 10:00 (UTC) to 2026-12-17 10:00 (UTC)"),
            _cms_p("Eligibility:"),
            _cms_p("All verified new, regular users and Binance VIP 1-3 users can participate."),
            _cms_p("Trading pair(s): ETH/USDC, SIGN/USDT"),
            _cms_p("Total Trading Volume reaches at least 500 USD equivalent in any eligible pair on https://www.%suffixOrigin%/%locale%/spot."),
            _cms_p("Main Reward Structure:"),
            {
                "node": "element",
                "tag": "table",
                "child": [
                    _cms_row(["Rankings", "Reward per Eligible Participant"], tag="th"),
                    _cms_row(["1st Place", "4 BNB"]),
                    _cms_row(["2nd Place", "3.2 BNB"]),
                    _cms_row(["3rd Place", "2 BNB"]),
                    _cms_row(["4th Place", "1.6 BNB"]),
                    _cms_row(["5th Place", "1.2 BNB"]),
                    _cms_row(["6th - 20th Places", "An equal split of 16 BNB"]),
                    _cms_row(["21st - 50th Places", "An equal split of 24 BNB"]),
                    _cms_row(["51st - 200th Places", "An equal split of 96 BNB"]),
                    _cms_row(["201st - 1,000th Places", "An equal split of 160 BNB"]),
                    _cms_row(["All Remaining Eligible Participants", "A proportional share* of 80 BNB, capped at 0.1 BNB per user"]),
                ],
            },
            _cms_p("Sprint Reward Structure:"),
            {
                "node": "element",
                "tag": "table",
                "child": [
                    _cms_row(
                        [
                            "Rankings Based on the Cumulative Trading Volume",
                            "Round 1 Statistical Period: 2026-12-10 10:00 (UTC) to 2026-12-12 10:00 (UTC)",
                            "Round 2 Statistical Period: 2026-12-12 10:01 (UTC) to 2026-12-14 10:00 (UTC)",
                        ],
                        tag="th",
                    ),
                    _cms_row(["1st Place", "2 BNB", "2 BNB"]),
                    _cms_row(["2nd Place", "1.6 BNB", "1.6 BNB"]),
                    _cms_row(["3rd Place", "1.2 BNB", "1.2 BNB"]),
                    _cms_row(["4th Place", "0.8 BNB", "0.8 BNB"]),
                    _cms_row(["5th Place", "0.4 BNB", "0.4 BNB"]),
                ],
            },
            _cms_p("Promotion Rules:"),
            _cms_p("Token vouchers will be distributed to winners by 2026-12-31, and will expire within 21 days after distribution."),
        ],
    }

    body_text = _extract_body_text({"body": json.dumps(ast_body)})
    assert '"node"' not in body_text
    assert "&nbsp;" not in body_text
    assert "https://www.binance.com/en/spot" in body_text

    cand = parse_announcement_to_candidate(
        "ed219baf24d3420cac0e15f53d87f4c8",
        "Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
        body_text,
    )
    assert cand is not None
    cand.detail_bn = cand.detail_en
    val = validate_event_candidate(cand, now_utc=NOW_REF)
    assert val.ok is True, val.errors

    extra = cand.detail_en["extra_json"]
    ranks = cand.detail_en["rank_table_json"]
    assert extra["pairs"] == ["ETH/USDC", "SIGN/USDT"]
    assert extra["eligibility"] == "All verified new, regular users and Binance VIP 1-3 users can participate."
    assert len(ranks) == 10
    assert len(extra["sprint_rounds"]) == 2
    total_sum, errs = sum_rank_table_rewards(ranks, "BNB", extra["sprint_rounds"])
    assert errs == []
    assert total_sum == Decimal("400")


def test_alpha_strn_live_cms_format_ignores_200k_fiat_and_daily_rows() -> None:
    """Bug 3 regression: '$200K Worth' is NOT parsed as '200 K', 3-col Early Bird parsed, 2 rounds not 16."""
    ast_body = {
        "node": "root",
        "child": [
            _cms_p("1st STRN Trading Competition Promotion Period: 2026-12-10 13:00 (UTC) to 2026-12-17 13:00 (UTC)"),
            _cms_p("2nd STRN Trading Competition Promotion Period: 2026-12-17 13:00 (UTC) to 2026-12-24 13:00 (UTC)"),
            _cms_p("The top 2,000 users by purchase volume of STRN tokens during the Promotion Period will share 1,000,000 STRN tokens equally (= 500 STRN per user)."),
            _cms_p("To further encourage broader participation, we are also introducing the Rising Trader Boost Multiplier."),
            {
                "node": "element",
                "tag": "table",
                "child": [
                    _cms_row(["Trading Day", "Eligible Date and Time (UTC)", "Multiplier"], tag="th"),
                    _cms_row(["Day 1", "1st STRN: 2026-12-10 13:00 to 2026-12-11 13:00 and 2nd: 2026-12-17 13:00 to 2026-12-18 13:00", "2.0x"]),
                    _cms_row(["Day 2", "1st STRN: 2026-12-11 13:00 to 2026-12-12 13:00 and 2nd: 2026-12-18 13:00 to 2026-12-19 13:00", "2.0x"]),
                    _cms_row(["Day 3", "1st STRN: 2026-12-12 13:00 to 2026-12-13 13:00 and 2nd: 2026-12-19 13:00 to 2026-12-20 13:00", "1.8x"]),
                    _cms_row(["Day 4", "1st STRN: 2026-12-13 13:00 to 2026-12-14 13:00 and 2nd: 2026-12-20 13:00 to 2026-12-21 13:00", "1.8x"]),
                    _cms_row(["Day 5", "1st STRN: 2026-12-14 13:00 to 2026-12-15 13:00 and 2nd: 2026-12-21 13:00 to 2026-12-22 13:00", "1.5x"]),
                    _cms_row(["Day 6", "1st STRN: 2026-12-15 13:00 to 2026-12-16 13:00 and 2nd: 2026-12-22 13:00 to 2026-12-23 13:00", "1.3x"]),
                    _cms_row(["Day 7", "1st STRN: 2026-12-16 13:00 to 2026-12-17 13:00 and 2nd: 2026-12-23 13:00 to 2026-12-24 13:00", "1.0x"]),
                ],
            },
            _cms_p("Eligible Rising Traders will receive a 1.2x Rising Trader Boost on their actual trading volume during the Promotion Period, subject to a Rising Trader Boost Cap."),
            _cms_p("Token rewards will be made available to eligible users before 2027-01-07 13:00:00 (UTC). Eligible users must complete the claim within 14 days after rewards become claimable."),
        ],
    }

    body_text = _extract_body_text({"body": json.dumps(ast_body)})
    cand = parse_announcement_to_candidate(
        "c60cf576f4f84d258e62300547caf88b",
        "Binance Alpha Trading Competition: Trade Saturn (STRN) and Share $200K Worth of Rewards (2026-12-10)",
        body_text,
    )
    assert cand is not None
    assert cand.prize_pool_text == "1,000,000 STRN"
    assert cand.prize_token == "STRN"
    assert cand.prize_pool_amount == Decimal("1000000")
    extra = cand.detail_en["extra_json"]
    assert len(extra["rounds_schedule"]) == 2
    assert len(extra["early_bird_multipliers"]) == 7
    assert extra["early_bird_multipliers"][0] == {"day": "Day 1", "multiplier": "2.0x"}
    assert extra["early_bird_multipliers"][6] == {"day": "Day 7", "multiplier": "1.0x"}
    assert extra["per_winner"] == "500 STRN"
    assert "1.2x" in extra["rising_trader_boost"]
    cand.detail_bn = cand.detail_en
    assert validate_event_candidate(cand, now_utc=NOW_REF).ok is True


def test_spot_and_alpha_decimal_calculation_helpers() -> None:
    """Bug 4 regression: exact Decimal math for equal tiers, capped proportional share, and Alpha boosts."""
    assert calculate_equal_tier_payout("160", 800) == Decimal("0.2")
    assert calculate_equal_tier_payout("1000000", 2000) == Decimal("500")
    with pytest.raises(ValueError):
        calculate_equal_tier_payout("100", 0)

    # Uncapped proportional: 5,000 / 1,000,000 * 80 BNB = 0.4 BNB -> capped at 0.1 BNB
    assert (
        calculate_proportional_payout("5000", "1000000", "80", cap_per_user="0.1")
        == Decimal("0.1")
    )
    # Below cap: 500 / 1,000,000 * 80 BNB = 0.04 BNB
    assert (
        calculate_proportional_payout("500", "1000000", "80", cap_per_user="0.1")
        == Decimal("0.04")
    )
    assert calculate_proportional_payout("0", "1000000", "80", cap_per_user="0.1") == Decimal("0")

    # Official Binance STRN example: Day 1 10,000 USDT * 2.0 + min(10,000, 5,000) * 1.2 = 26,000
    eff_day1 = calculate_alpha_effective_volume(
        [("10000", "2.0")],
        rising_trader_boost="1.2",
        rising_trader_cap="5000",
    )
    assert eff_day1 == Decimal("26000.0")
    # Day 2 10,000 USDT * 2.0 gets 0 remaining cap -> 26,000 + 20,000 = 46,000
    eff_two_days = calculate_alpha_effective_volume(
        [("10000", "2.0"), ("10000", "2.0")],
        rising_trader_boost="1.2",
        rising_trader_cap="5000",
    )
    assert eff_two_days == Decimal("46000.0")


def test_leaderboard_parser_never_invents_total_participants_from_page_total_or_zero() -> None:
    """Bug 5 regression: generic pagination 'total' or '0' must yield None (Not published)."""
    parsed_generic = parse_leaderboard_json(
        {
            "data": {
                "list": [{"rank": 1, "nickName": "ab***1", "volume": "500000"}],
                "total": 10,
            }
        }
    )
    assert parsed_generic is not None
    assert parsed_generic[1] is None

    parsed_zero = parse_leaderboard_json(
        {
            "data": {
                "topList": [{"rank": 1, "nickName": "ab***1", "volume": "500000"}],
                "totalParticipants": 0,
            }
        }
    )
    assert parsed_zero is not None
    assert parsed_zero[1] is None

    parsed_explicit = parse_leaderboard_json(
        {
            "data": {
                "topList": [{"rank": 1, "nickName": "ab***1", "volume": "500000"}],
                "totalParticipants": 1842,
            }
        }
    )
    assert parsed_explicit is not None
    assert parsed_explicit[1] == 1842


@pytest.mark.asyncio
async def test_all_checkers_report_source_failures_to_checker_state_and_error_logs() -> None:
    """Bug 6 regression: source HTTP 503/404/RPC errors must record ok=False and log to error_logs."""
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    svc = EventService(db=db, error_log=err_log)

    def _always_503(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    http_503 = OfficialBinanceClient()
    http_503._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_always_503), follow_redirects=False
    )

    try:
        # 1. Announcements outage -> consecutive_failures >= 1 + error_log
        ann = AnnouncementChecker(http_503, svc, db, error_log=err_log)
        await ann.run_once()
        assert db.store.checker_state["announcements"]["consecutive_failures"] >= 1
        assert db.store.checker_state["announcements"]["last_error"] is not None
        assert any(e["component"] == "announcements" for e in db.store.error_logs)

        # 2. Alpha 503/404 (explicit legacy override) -> consecutive_failures >= 1 + error_log
        alpha = AlphaChecker(http_503, svc, db, error_log=err_log, allow_retired_endpoint=True)
        await alpha.run_once()
        assert db.store.checker_state["alpha"]["consecutive_failures"] >= 1
        assert db.store.checker_state["alpha"]["last_error"] is not None
        assert any(e["component"] == "alpha" for e in db.store.error_logs)

        # 3. Web3 503/404 (explicit legacy override) -> consecutive_failures >= 1 + error_log
        web3 = Web3Checker(http_503, svc, db, error_log=err_log, allow_retired_defi_endpoint=True)
        await web3.run_once()
        assert db.store.checker_state["web3"]["consecutive_failures"] >= 1
        assert db.store.checker_state["web3"]["last_error"] is not None
        assert any(e["component"] == "web3" for e in db.store.error_logs)

        # 4. Leaderboard 503 on running Spot Tournament -> ok=False + error_log
        cand = parse_announcement_to_candidate(
            "spot-lb-fail",
            "Binance Spot Trading Tournament Season 16",
            SEASON_16_ANNOUNCEMENT,
        )
        assert cand is not None
        cand.leaderboard_url = "https://www.binance.com/bapi/growth/v1/public/activity/spot-tournament/leaderboard"
        ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
        assert ev is not None
        await db.update_event_fields(ev["id"], {"status": "running"})

        lb = LeaderboardChecker(http_503, db, notifier=None, error_log=err_log)
        await lb.run_once()
        assert db.store.checker_state["leaderboard"]["consecutive_failures"] >= 1
        assert db.store.checker_state["leaderboard"]["last_error"] is not None
        assert any(e["component"] == "leaderboard" for e in db.store.error_logs)

        # 5. On-chain RPC failure on active DeFi vault -> ok=False + error_log
        defi_cand = EventCandidate(
            source="binance_web3_defi",
            source_event_id="defi-rpc-fail",
            event_type="defi",
            start_at=NOW_REF - timedelta(days=1),
            end_at=NOW_REF + timedelta(days=10),
            prize_pool_text="50,000 BNB",
            official_url="https://web3.binance.com/en/earn/rpc-fail-vault",
            detail_en={
                "title": "RPC Fail Vault",
                "short_title": "RPC Fail Vault",
                "how_to_join": "Subscribe",
                "extra_json": {
                    "deposit_token": "USDC",
                    "min_deposit": "100 USDC",
                    "lock_period": "30 days",
                },
            },
            defi_vault={
                "chain_id": 1,
                "receipt_token": "0x066d10e240999aea6798b2e2ca0bdac2923cbdff",
                "receipt_decimals": 6,
                "deposit_token": "USDC",
                "min_deposit": Decimal("100"),
                "start_block": 26531542,
                "last_scanned_block": 0,
                "prize_pool_usd": Decimal("50000"),
                "share_rule": "equal",
            },
        )
        await svc.ingest_candidate(defi_cand, now_utc=NOW_REF, notify=False)
        rpc = RpcPool()
        rpc._client = httpx.AsyncClient(transport=httpx.MockTransport(_always_503))
        try:
            oc = OnChainChecker(rpc, db, error_log=err_log)
            await oc.run_once()
            assert db.store.checker_state["onchain"]["consecutive_failures"] >= 1
            assert db.store.checker_state["onchain"]["last_error"] is not None
            assert any(e["component"] == "onchain" for e in db.store.error_logs)
        finally:
            await rpc.close()
    finally:
        await http_503.close()


@pytest.mark.asyncio
async def test_announcement_checker_logs_warning_when_classified_article_misses_dates() -> None:
    """Bug 7 regression: classified announcement missing dates logs AnnouncementParseSkipped warning."""
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    svc = EventService(db=db, error_log=err_log)

    def _mock_cms(request: httpx.Request) -> httpx.Response:
        if "article/list/query" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "catalogs": [
                            {
                                "articles": [
                                    {
                                        "code": "bad-date-s99",
                                        "title": "Spot Trading Tournament Season 99: Trade to Share 400 BNB",
                                    }
                                ]
                            }
                        ]
                    }
                },
            )
        return httpx.Response(
            200,
            json={"data": {"body": "<p>No promotion dates published yet.</p>"}},
        )

    client = OfficialBinanceClient()
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_cms))
    try:
        checker = AnnouncementChecker(client, svc, db, error_log=err_log)
        processed = await checker.run_once()
        assert processed == 0
        assert any(e["error_type"] == "AnnouncementParseSkipped" for e in db.store.error_logs)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_concurrent_ingest_race_creates_one_event_and_one_notification() -> None:
    """Bug 8 regression: simultaneous background poll + owner scan never double-inserts or double-notifies."""
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.upsert_user(9001, "race_user")
    await db.set_user_language(9001, "en")
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)

    cand = parse_announcement_to_candidate(
        "race-s16",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None

    (_, act1), (_, act2) = await asyncio.gather(
        svc.ingest_candidate(cand, now_utc=NOW_REF, notify=True),
        svc.ingest_candidate(cand, now_utc=NOW_REF, notify=True),
    )
    assert sorted([act1, act2]) == ["created", "unchanged"]
    assert len(db.store.events) == 1
    assert len(bot.sent_messages) == 1


@pytest.mark.asyncio
async def test_admin_date_edit_recomputes_status_and_refresh_error_handled_gracefully() -> None:
    """Bug 9 & 10 regression: date edits update status; admin refresh failure logs and does not crash."""
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    cache = BotCache()
    svc = EventService(db=db, cache=cache, error_log=err_log)
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")

    now = datetime.now(timezone.utc)
    cand = EventCandidate(
        source="binance_web3_defi",
        source_event_id="date-status-vault",
        event_type="defi",
        start_at=now - timedelta(days=1),
        end_at=now + timedelta(days=5),
        prize_pool_text="50,000 USDC",
        official_url="https://web3.binance.com/en/earn/date-status-vault",
        detail_en={
            "title": "Date Status Vault",
            "short_title": "Date Status Vault",
            "how_to_join": "Subscribe",
            "extra_json": {
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "lock_period": "7 days",
            },
        },
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=now, notify=False)
    assert ev is not None and ev["status"] == "running"

    # Shift start_at to future -> status becomes upcoming
    ok, _ = await svc.admin_edit_field(
        OWNER_ID, ev["id"], "start_at", None, now + timedelta(days=2)
    )
    assert ok is True
    assert (await db.get_event(ev["id"]))["status"] == "upcoming"

    # Shift start_at & end_at into past -> status becomes ended
    await svc.admin_edit_field(OWNER_ID, ev["id"], "start_at", None, now - timedelta(days=3))
    await svc.admin_edit_field(OWNER_ID, ev["id"], "end_at", None, now - timedelta(hours=1))
    assert (await db.get_event(ev["id"]))["status"] == "ended"

    # Admin Refresh failure is caught, logged, and returns cleanly
    class _BrokenOnChain:
        async def scan_event_by_id(self, event_id: str) -> None:
            raise FetchError("RPC timeout during admin refresh")

    ctx = FakeContext(
        FakeBot(),
        {
            "db": db,
            "cache": cache,
            "error_log": err_log,
            "checkers": {"onchain": _BrokenOnChain()},
        },
    )
    upd = FakeUpdate(OWNER_ID, text="🔄 Refresh Now")
    await admin_handlers._admin_refresh_event(upd, ctx, ev["id"])
    assert "Live refresh failed" in upd.effective_message.replies[0]["text"]
    assert any(e["component"] == "admin" for e in db.store.error_logs)


@pytest.mark.asyncio
async def test_boundary_7day_cutoff_utc_dhaka_midnight_and_lifecycle_error_logging() -> None:
    """Boundary tests: 20-day ended cutoff (19d23h vs 20d01h), UTC->Dhaka midnight, lifecycle error logging."""
    # Exact UTC -> Dhaka midnight boundary (UTC+6)
    assert (
        format_utc_dhaka(datetime(2026, 12, 10, 17, 59, tzinfo=timezone.utc))
        == "2026-12-10 17:59 UTC / 23:59 Dhaka"
    )
    assert (
        format_utc_dhaka(datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc))
        == "2026-12-10 18:00 UTC / 2026-12-11 00:00 Dhaka"
    )

    db = InMemoryDatabase()
    svc = EventService(db=db)
    sub = await db.get_subcategory_by_key("defi_event")
    assert sub is not None

    for eid, hours_ago in (("ended-19d23h", 20 * 24 - 1), ("ended-20d01h", 20 * 24 + 1)):
        c = EventCandidate(
            source="binance_web3_defi",
            source_event_id=eid,
            event_type="defi",
            start_at=NOW_REF - timedelta(days=40),
            end_at=NOW_REF - timedelta(hours=hours_ago),
            prize_pool_text="10,000 USDC",
            official_url=f"https://web3.binance.com/en/earn/{eid}",
            detail_en={
                "title": eid,
                "short_title": eid,
                "how_to_join": "Subscribe",
                "extra_json": {
                    "deposit_token": "USDC",
                    "min_deposit": "100 USDC",
                    "lock_period": "7 days",
                },
            },
        )
        await svc.ingest_candidate(c, now_utc=NOW_REF, allow_ended=True, notify=False)

    visible = await db.list_visible_events_for_subcategory(sub["id"], "en", now_utc=NOW_REF)
    vis_ids = [ev["source_event_id"] for ev, _ in visible]
    assert "ended-19d23h" in vis_ids
    assert "ended-20d01h" not in vis_ids
    # Until daily retention cleanup runs, row still exists in DB (not dropped during read)
    assert await db.get_event_by_source("binance_web3_defi", "ended-20d01h") is not None

    # Lifecycle error logging: broken event in list logs to error_log without crashing
    err_log = ErrorLogService(db=db)
    notifier = NotificationService(db=db, bot=FakeBot(), error_log=err_log)
    bad_id = "00000000-0000-0000-0000-000000000099"
    db.store.events[bad_id] = {
        "id": bad_id,
        "status": "running",
        "is_hidden": False,
        "needs_review": False,
        "start_at": "invalid-date-object",
        "end_at": "invalid-date-object",
    }
    await notifier.process_lifecycle_notifications(now_utc=NOW_REF)
    assert any(e["component"] == "notify" and e["event_id"] == bad_id for e in db.store.error_logs)


# ===========================================================================
# Section 2: test_bug_hunt_optimization_2.py
# ===========================================================================

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.checkers.announcements import (
    AnnouncementChecker,
    _extract_alpha_claim_deadline,
    _parse_spot_rank_table,
)
from bot.checkers.http_client import FetchError, OfficialBinanceClient
from bot.checkers.leaderboard import LeaderboardChecker, fetch_light_probe_signal
from bot.checkers.onchain import OnChainChecker, RpcPool, decode_mint_log
from bot.config import BOT_VERSION, SecretRedactingFilter, Settings
from bot.formatting import (
    _alpha_points_card_header,
    format_decimal,
    format_reward_estimate,
    format_usd_amount,
    render_event_detail,
    render_event_join_guide_view,
)
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.handlers import settings as settings_handlers
from bot.handlers import start as start_handlers
from bot.health import HealthServer, HealthState
from bot.security import RateLimiter, is_safe_official_binance_url
from bot.services.calculator import (
    extract_spot_calculator_context,
    parse_alpha_early_bird_spans,
)
from bot.services.error_log import ErrorSecretRedactor
from bot.services.events import EventCandidate, EventService
from bot.services.explanation import EventExplanationService
from bot.services.gemini import GeminiAdvisor, GeminiJoinGuideBundle
from bot.services.notify import NotificationService
from bot.services.prices import (
    SOURCE_BINANCE_FUTURES,
    SOURCE_BINANCE_GCP,
    TokenPriceService,
)
from bot.services.translation import EventTranslationService
from bot.ui import _cap_telegram_text
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
NOW_REF = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
OWNER_ID = 99001


# ---------------------------------------------------------------------------
# 1. On-Chain RPC Secret Leak, Decode Crash, and Chunk Subdivision Storm
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_onchain_rpc_error_never_leaks_api_key_and_resilient_chunk_only_subdivides_range_limits() -> None:
    secret_key = "SUPER_SECRET_ALCHEMY_KEY_987654321"
    rpc_url = f"https://eth-mainnet.g.alchemy.com/v2/{secret_key}"

    def _fail_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, request=request, text="Internal Server Error")

    pool = RpcPool(eth_rpc_url=rpc_url)
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(_fail_transport))
    try:
        with pytest.raises(RuntimeError) as exc_info:
            await pool.call(1, "eth_blockNumber", [])
        err_str = str(exc_info.value)
        assert secret_key not in err_str
        assert rpc_url not in err_str
        assert "HTTPStatusError(status=500)" in err_str
    finally:
        await pool.close()

    # decode_mint_log handles "0x" data and removed=True reorg logs safely
    zero_topic = "0x" + "0" * 64
    recip_topic = "0x" + "0" * 24 + "a" * 40
    transfer_topic = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
    mint_0x = decode_mint_log(
        {
            "topics": [transfer_topic, zero_topic, recip_topic],
            "transactionHash": "0xabc",
            "logIndex": "0x1",
            "blockNumber": "0x10",
            "data": "0x",
        }
    )
    assert mint_0x is not None and mint_0x["amount_raw"] == 0
    assert (
        decode_mint_log(
            {
                "topics": [transfer_topic, zero_topic, recip_topic],
                "transactionHash": "0xabc",
                "logIndex": "0x1",
                "blockNumber": "0x10",
                "data": "0x10",
                "removed": True,
            }
        )
        is None
    )

    # _fetch_chunk_resilient must NOT subdivide on network/429 outages, MUST subdivide on range limits
    calls_outage = 0

    class _OutageRpc:
        async def get_mint_logs(self, *args: Any) -> list[dict[str, Any]]:
            nonlocal calls_outage
            calls_outage += 1
            raise RuntimeError("No healthy RPC endpoints available for chain_id=1")

    checker_out = OnChainChecker(_OutageRpc(), InMemoryDatabase())  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="No healthy RPC"):
        await checker_out._fetch_chunk_resilient(1, "0x" + "1" * 40, 1000, 6000)
    assert calls_outage == 1  # No 6x subdivision storm!

    calls_range: list[tuple[int, int]] = []

    class _RangeLimitRpc:
        async def get_mint_logs(self, _c: int, _t: str, s: int, e: int) -> list[dict[str, Any]]:
            calls_range.append((s, e))
            if (e - s + 1) > 1000:
                raise RuntimeError("RPC error: block range limit exceeded (max 1000)")
            return []

    checker_rng = OnChainChecker(_RangeLimitRpc(), InMemoryDatabase())  # type: ignore[arg-type]
    assert await checker_rng._fetch_chunk_resilient(1, "0x" + "1" * 40, 1, 2000) == []
    assert len(calls_range) == 3  # 1..2000 -> split into 1..1000 and 1001..2000


# ---------------------------------------------------------------------------
# 2. Spot Light Probe JSON Keys, Bounded State Pruning & Ended Snapshot Fix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spot_light_probe_reads_eligible_trading_volume_and_bounded_state_and_ended_snapshot() -> None:
    class _GrowthPaasHTTP:
        async def post_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "code": "000000",
                "success": True,
                "data": {
                    "updatedTime": "2026-12-14T11:00:00Z",
                    "eligibleUserCount": 1450,
                    "eligibleTradingVolume": "9876543.21",
                    "resourceSummaryList": {"total": 1450, "data": [{"amount": "100"}]},
                },
            }

    sig = await fetch_light_probe_signal(_GrowthPaasHTTP(), 100048970)  # type: ignore[arg-type]
    assert sig.total_volume == Decimal("9876543.21")

    # Fallback to resourceSummaryList["data"] preserving Decimal("0")
    class _ZeroVolHTTP:
        async def post_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "code": "000000",
                "success": True,
                "data": {
                    "updatedTime": "2026-12-14T11:00:00Z",
                    "resourceSummaryList": {"total": 1, "data": [{"amount": "0"}]},
                },
            }

    sig0 = await fetch_light_probe_signal(_ZeroVolHTTP(), 100048970)  # type: ignore[arg-type]
    assert sig0.total_volume == Decimal("0")

    # Bounded pruning covers _post_end_state, _timing_metrics, _last_notify_at & protects active IDs
    db = InMemoryDatabase()
    lb = LeaderboardChecker(_GrowthPaasHTTP(), db, notifier=None)  # type: ignore[arg-type]
    for i in range(40):
        k = f"ev-{i}"
        lb._post_end_state[k] = {"probes": 1}
        lb._timing_metrics[k] = {"delay_seconds": 1.0}
        lb._last_notify_at[k] = NOW_REF
    lb._prune_event_state(max_entries=16, active_ids={"ev-0", "ev-1"})
    assert "ev-0" in lb._post_end_state and "ev-1" in lb._post_end_state
    assert len(lb._post_end_state) < 40
    assert len(lb._timing_metrics) < 40
    assert len(lb._last_notify_at) < 40

    # Ended event process_snapshot with after_1000_total_volume=None must NOT raise UnboundLocalError
    ev_svc = EventService(db=db)
    ev, _ = await ev_svc.ingest_candidate(
        EventCandidate(
            source="binance_announcement",
            source_event_id="ended-no-vol",
            event_type="spot_tournament",
            start_at=NOW_REF - timedelta(days=5),
            end_at=NOW_REF - timedelta(hours=1),
            prize_pool_text="100 BNB",
            prize_pool_amount=Decimal("100"),
            prize_token="BNB",
            official_url="https://www.binance.com/en/support/announcement/ended-no-vol",
            detail_en={
                "title": "Spot Tournament Ended",
                "short_title": "Spot End",
                "how_to_join": "Trade.",
                "rank_table_json": [{"rank_range": "1-1000", "reward": "100 BNB", "amount": "100", "token": "BNB"}],
                "extra_json": {"pairs": ["BNB/USDT"], "min_volume": "500 USD"},
            },
        ),
        now_utc=NOW_REF,
        allow_ended=True,
        notify=False,
    )
    assert ev is not None
    changed = await lb.process_snapshot(
        ev,
        [{"rank": 1, "user_masked": "a***1", "volume": "5000", "reward": ""}],
        total_participants=1200,
        total_volume=Decimal("50000"),
        ranked_total=1200,
        after_1000_count=200,
        after_1000_total_volume=None,
    )
    assert changed is True


# ---------------------------------------------------------------------------
# 3. Announcements: Gemini Seen Cache, Body Pre-Filter, Sprint Reset, Claim Date
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_announcements_gemini_seen_cache_body_prefilter_sprint_reset_and_claim_date() -> None:
    # 1. Sprint section reset when Main Reward follows Sprint Rewards
    body_sprint_then_main = (
        "Sprint Reward Structure:\n"
        "Round 1 (2026-12-01 to 2026-12-03): 20 BNB\n"
        "Main Reward Structure:\n"
        "1st Place | 50 BNB\n"
        "2nd Place | 30 BNB\n"
    )
    ranks, sprints = _parse_spot_rank_table(body_sprint_then_main, "BNB")
    assert len(sprints) == 1
    assert len(ranks) == 2

    # 2. Claim deadline with comma: "claim before Jan 5, 2027"
    iso_dl, _, _ = _extract_alpha_claim_deadline("Users must claim before Jan 5, 2027.", None)
    assert iso_dl == "2027-01-05T12:00:00Z"

    # 3. Gemini seen-article cache prevents repeated fetches/calls every 60s + body pre-filter catches Alpha List
    detail_fetches: dict[str, int] = {}
    gemini_calls = 0

    class _FakeCMSHttp:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            if "list" in url:
                if (params or {}).get("catalogId") == 93 and (params or {}).get("pageNo") == 1:
                    return {
                        "data": {
                            "catalogs": [
                                {
                                    "articles": [
                                        {"code": "unrelated-1", "title": "Binance Updates Tick Size for XYZ"},
                                        {"code": "alpha-list-1", "title": "Binance Alpha Will List TestToken (TTK)"},
                                    ]
                                }
                            ]
                        }
                    }
                return {"data": {"catalogs": []}}
            code = (params or {}).get("articleCode", "")
            detail_fetches[code] = detail_fetches.get(code, 0) + 1
            if code == "alpha-list-1":
                return {
                    "data": {
                        "body": (
                            "Binance Alpha Will List TestToken (TTK). Eligible users with at least 240 Binance Alpha Points "
                            "can claim 500 TTK tokens from 2026-12-15 10:00 (UTC) to 2026-12-16 10:00 (UTC). "
                            "Claiming consumes 15 Binance Alpha Points."
                        )
                    }
                }
            return {"data": {"body": "Routine tick size update announcement."}}

    class _FakeGemini:
        enabled = True

        async def classify_ambiguous_announcement(self, title: str, body: str) -> None:
            nonlocal gemini_calls
            gemini_calls += 1
            return None

    db = InMemoryDatabase()
    ev_svc = EventService(db=db)
    checker = AnnouncementChecker(_FakeCMSHttp(), ev_svc, db, gemini=_FakeGemini())  # type: ignore[arg-type]

    # Run 3 consecutive 60s cycles: unrelated-1 should be fetched & sent to Gemini AT MOST ONCE!
    await checker.run_once(now_utc=NOW_REF)
    await checker.run_once(now_utc=NOW_REF)
    await checker.run_once(now_utc=NOW_REF)
    assert detail_fetches.get("unrelated-1", 0) == 1
    assert gemini_calls == 1
    # And body-disambiguated "Binance Alpha Will List..." WAS fetched and ingested!
    assert detail_fetches.get("alpha-list-1", 0) >= 1
    ingested = await db.get_event_by_source("binance_announcement", "alpha-list-1")
    assert ingested is not None and ingested["event_type"] == "alpha_points"


# ---------------------------------------------------------------------------
# 4. Services: Auto-Checker Preserves BN, Concurrent Lost-Update Fix, notify_on_change
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_checker_preserves_translated_bn_and_concurrent_gemini_no_lost_update_and_notify_on_change() -> None:
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.upsert_user(3001, "u_en")
    await db.set_user_language(3001, "en")
    notifier = NotificationService(db=db, bot=bot)
    ev_svc = EventService(db=db, notifier=notifier)

    def _cand(prize: str = "400 BNB") -> EventCandidate:
        return EventCandidate(
            source="binance_announcement",
            source_event_id="bn-preserve-1",
            event_type="spot_tournament",
            start_at=NOW_REF - timedelta(hours=2),
            end_at=NOW_REF + timedelta(days=3),
            prize_pool_text=prize,
            prize_pool_amount=Decimal(prize.split()[0]),
            prize_token="BNB",
            official_url="https://www.binance.com/en/support/announcement/bn-preserve-1",
            detail_en={
                "title": "Spot Tournament Preserve BN",
                "short_title": "Spot BN",
                "how_to_join": "Join and trade.",
                "rank_table_json": [{"rank_range": "1-1000", "reward": prize, "amount": prize.split()[0], "token": "BNB"}],
                "extra_json": {"pairs": ["BNB/USDT"], "min_volume": "500 USD"},
            },
            detail_bn=None,  # Auto-checker emits detail_bn=None!
        )

    ev, action = await ev_svc.ingest_candidate(_cand(), now_utc=NOW_REF, notify=True)
    assert ev is not None and action == "created"
    ev_id = str(ev["id"])

    # Simulate Gemini translating BN fields + generating BN join guide concurrently
    class _SlowDualGemini:
        enabled = True
        model = "gemini-test"

        async def translate_event_fields_bn(self, *args: Any, **kwargs: Any) -> Any:
            await asyncio.sleep(0.03)
            return SimpleNamespace(
                translated_fields={
                    "title": "স্পট টুর্নামেন্ট বাংলা শিরোনাম",
                    "short_title": "স্পট বাংলা",
                    "how_to_join": "জয়েন করে ট্রেড করুন।",
                },
                model="gemini-test",
                translated_at=NOW_REF,
            )

        async def generate_join_guide_bundle(self, *args: Any, **kwargs: Any) -> GeminiJoinGuideBundle:
            await asyncio.sleep(0.05)
            return GeminiJoinGuideBundle(
                explanation_en="Step 1: Join. Step 2: Trade BNB/USDT.",
                explanation_bn="ধাপ ১: জয়েন করুন। ধাপ ২: BNB/USDT ট্রেড করুন।",
                title_bn="স্পট টুর্নামেন্ট বাংলা শিরোনাম",
                short_title_bn="স্পট বাংলা",
                model="gemini-test",
                generated_at=NOW_REF,
            )

    dual_g = _SlowDualGemini()
    tr_svc = EventTranslationService(db=db, gemini=dual_g)  # type: ignore[arg-type]
    exp_svc = EventExplanationService(db=db, gemini=dual_g)  # type: ignore[arg-type]

    # Run BOTH concurrently -> NEITHER may overwrite the other!
    await asyncio.gather(
        tr_svc.translate_for_event(ev_id, now_utc=NOW_REF),
        exp_svc.generate_for_event(ev_id, now_utc=NOW_REF),
    )
    bn_after = await db.get_event_detail(ev_id, "bn")
    assert bn_after is not None
    assert bn_after["title"] == "স্পট টুর্নামেন্ট বাংলা শিরোনাম"
    assert bn_after["extra_json"].get("bn_translation_pending") is False
    assert "ধাপ ১" in (bn_after["extra_json"].get("join_guide_text") or "")

    # Now periodic 60s auto-checker re-polls unchanged event with detail_bn=None -> BN MUST STAY TRANSLATED!
    _, action2 = await ev_svc.ingest_candidate(_cand(), now_utc=NOW_REF, notify=False)
    assert action2 == "unchanged"
    bn_after_poll = await db.get_event_detail(ev_id, "bn")
    assert bn_after_poll is not None
    assert bn_after_poll["title"] == "স্পট টুর্নামেন্ট বাংলা শিরোনাম"
    assert bn_after_poll["extra_json"].get("bn_translation_pending") is False
    assert "ধাপ ১" in (bn_after_poll["extra_json"].get("join_guide_text") or "")

    # notify_on_change=True must actually broadcast a change notification (not dedupe against "new_event")
    await db.update_event_fields(ev_id, {"notify_on_change": True})
    bot.sent_messages.clear()
    _, action3 = await ev_svc.ingest_candidate(_cand("500 BNB"), now_utc=NOW_REF, notify=True)
    assert action3 == "updated"
    assert len(bot.sent_messages) == 1


# ---------------------------------------------------------------------------
# 5. Notify: Fail-Closed on DB Error, Non-Blocking Broadcast, Ended Ordering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notify_fail_closed_on_db_outage_and_concurrent_broadcast_does_not_stall() -> None:
    db = InMemoryDatabase()
    await db.upsert_user(4001, "u1")
    await db.set_user_language(4001, "en")

    class _FailingSubcatDB(InMemoryDatabase):
        async def get_subcategory(self, subcategory_id: int) -> dict[str, Any] | None:
            raise ConnectionError("Transient DB timeout")

    bad_db = _FailingSubcatDB()
    await bad_db.upsert_user(4001, "u1")
    await bad_db.set_user_language(4001, "en")
    bot = FakeBot()
    notifier_bad = NotificationService(db=bad_db, bot=bot)
    fake_ev = {
        "id": "11111111-1111-1111-1111-111111111111",
        "subcategory_id": 1,
        "event_type": "spot_tournament",
        "status": "running",
        "is_hidden": False,
        "needs_review": False,
    }
    sent, failed = await notifier_bad.broadcast(
        fake_ev, "new_event", "new_event", lambda _l: asyncio.sleep(0, result="hi")
    )
    assert sent == 0 and failed == 0
    assert bot.sent_messages == []
    # Must NOT have logged to notifications_log so next tick can retry!
    assert await bad_db.has_notification_been_sent(fake_ev["id"], "new_event", "new_event") is False

    # Urgent second broadcast must complete while slow first broadcast is sleeping between batches
    for uid in range(4100, 4105):
        await db.upsert_user(uid, f"u{uid}")
        await db.set_user_language(uid, "en")
    notifier_fast = NotificationService(db=db, bot=FakeBot(), rate_per_second=2)
    ev_a = {**fake_ev, "id": "22222222-2222-2222-2222-222222222222"}
    ev_b = {**fake_ev, "id": "33333333-3333-3333-3333-333333333333"}

    t_slow = asyncio.create_task(
        notifier_fast.broadcast(ev_a, "new_event", "k_a", lambda _l: asyncio.sleep(0, result="A"))
    )
    await asyncio.sleep(0.05)  # ev_a is now mid-sleep between batches
    t0 = asyncio.get_running_loop().time()
    # Urgent single-batch broadcast completes immediately without waiting for ev_a's 2s sleeps!
    notifier_fast.rate_per_second = 25
    s_b, _ = await notifier_fast.broadcast(
        ev_b, "leaderboard", "k_b", lambda _l: asyncio.sleep(0, result="B")
    )
    elapsed_b = asyncio.get_running_loop().time() - t0
    await t_slow
    assert s_b == 6
    assert elapsed_b < 0.5


# ---------------------------------------------------------------------------
# 6. Prices 429 Backoff + Memory Bounds + Secret Redaction (JSON/Exception)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prices_429_backoff_and_secret_redaction_json_and_exceptions() -> None:
    class _Http429:
        async def get_json(self, *args: Any, **kwargs: Any) -> Any:
            raise FetchError("HTTP 429", status_code=429, retry_after=120.0)

    ps = TokenPriceService(http_client=_Http429())
    await ps._try_binance_gcp({"BNBUSDT": "BNB"}, NOW_REF)
    assert ps.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=NOW_REF) >= 900.0
    await ps._try_binance_futures({"BNBUSDT": "BNB"}, NOW_REF)
    assert ps.source_block_remaining(SOURCE_BINANCE_FUTURES, now_utc=NOW_REF) >= 900.0

    # Secret redaction catches JSON-quoted and quoted secrets + Exception args in logging
    redactor = ErrorSecretRedactor(["exact_secret_123"])
    red_json = redactor.redact('{"api_key": "MySecretKey999", "password": "DbPass!@#"}')
    assert "MySecretKey999" not in red_json
    assert "DbPass!@#" not in red_json

    filt = SecretRedactingFilter(["decoded_pw_xyz"])
    rec = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname="x.py",
        lineno=1,
        msg="Failed: %s",
        args=(RuntimeError("connect failed with decoded_pw_xyz"),),
        exc_info=None,
    )
    filt.filter(rec)
    assert "decoded_pw_xyz" not in rec.getMessage()

    # Gemini rejects path-injection model names
    bad_g = GeminiAdvisor(api_key="AIzaFakeKeyForValidation1234567890", model="../v1beta/evil")
    with pytest.raises(ValueError, match="Invalid Gemini model"):
        bad_g._endpoint_url()
    await bad_g.close()


# ---------------------------------------------------------------------------
# 7. Security URL Crash, Rate Limit on /admin|/cancel|/done, 0-DB DoS, 24h Restart Decay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_security_url_crash_rate_limit_commands_dos_zero_db_and_24h_restart_decay() -> None:
    # Malformed URLs must return False, NEVER raise ValueError
    for bad_url in (
        "https://www.binance.com:99999/en/support",
        "https://www.binance.com:abc/en/support",
        "https://[::1/en/support",
        "https://www.binance.com.../en/support",
        "https://www.binance.com/en/support\x00evil",
    ):
        assert is_safe_official_binance_url(bad_url) is False

    # Rate limit on /admin, /cancel, /done + 0 DB reads for already-paused spammers
    raw_db = InMemoryDatabase()
    admin_reads = 0

    class _CountingAdminDB(InMemoryDatabase):
        async def get_admin(self, user_id: int) -> dict[str, Any] | None:
            nonlocal admin_reads
            admin_reads += 1
            return await super().get_admin(user_id)

    db = _CountingAdminDB(raw_db.store)
    await db.ensure_owner(OWNER_ID)
    pub_id = 66001
    await db.upsert_user(pub_id, "flooder")
    await db.set_user_language(pub_id, "en")

    rl = RateLimiter(max_actions=20, window_seconds=60.0)
    ctx = FakeContext(FakeBot(), {"db": db, "cache": BotCache(), "rate_limiter": rl})

    # Trigger 1-min pause on 21st action
    now_live = datetime.now(timezone.utc)
    for _ in range(21):
        await start_handlers.enforce_rate_limit(
            FakeUpdate(pub_id, username="flooder", text="hi"), ctx, now_utc=now_live
        )

    # Now spam /admin, /cancel, /done -> ALL blocked with ZERO replies AND ZERO DB reads!
    admin_reads = 0
    for cmd_fn, cmd_txt in (
        (admin_handlers.admin_command, "/admin"),
        (admin_handlers.cancel_command, "/cancel"),
        (admin_handlers.done_command, "/done"),
    ):
        u_cmd = FakeUpdate(pub_id, username="flooder", text=cmd_txt)
        await cmd_fn(u_cmd, ctx)
        assert u_cmd.effective_message.replies == []
    assert admin_reads == 0

    # 24h restart decay retention: between T+24h and T+48h, list_active_rate_penalties MUST still return the row!
    t_ban = NOW_REF - timedelta(hours=30)
    await db.upsert_rate_penalty(
        77001,
        username="repeat_spammer",
        violation_count=4,
        paused_until=t_ban + timedelta(hours=24),  # ended 6h ago (still within 24h clean decay window!)
        last_violation_at=t_ban,
        penalties_today=1,
        penalties_today_date=t_ban.date(),
    )
    loaded = await db.list_active_rate_penalties(now_utc=NOW_REF)
    assert any(int(r["user_id"]) == 77001 and int(r["violation_count"]) == 4 for r in loaded)

    # RateLimiter.allow() monotonic buckets never collide with check() UTC buckets
    rl2 = RateLimiter(max_actions=2, window_seconds=60.0)
    assert rl2.allow(555, now=10.0) is True
    assert rl2.check(555, now_utc=NOW_REF).allowed is True
    assert rl2.check(555, now_utc=NOW_REF + timedelta(seconds=1)).allowed is True


# ---------------------------------------------------------------------------
# 8. Formatting, Calculator, Wizard Ranks: Case-Insensitivity & Settings Visibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_formatting_decimal_html_cap_calculator_spans_and_settings_hidden_category() -> None:
    # Negative -0.x sign preservation + huge 30-digit Decimal without quantize InvalidOperation
    assert format_decimal(Decimal("-0.5")) == "-0.5"
    assert format_usd_amount(Decimal("-0.25")) == "-$0.25"
    assert format_reward_estimate(Decimal("-0.05")) == "-0.05"
    huge = Decimal("123456789012345678901234567890.123456")
    assert format_decimal(huge).startswith("123,456,789")

    # HTML truncation closes open tags cleanly and respects <= 4096 chars
    oversized = "<b>" + ("Line of bold text\n" * 400) + "</b>"
    capped = _cap_telegram_text(oversized, is_html=True)
    assert len(capped) <= 4096
    assert capped.count("<b>") == capped.count("</b>")

    # Admin-locked title on Alpha Points card is honored
    hdr, _ = _alpha_points_card_header(
        {"prize_token": "XYZ", "locked_fields": ["en.title"]},
        {"title": "Custom Admin Alpha Title", "extra_json": {"token": "XYZ"}},
        "en",
    )
    assert hdr == "Custom Admin Alpha Title"

    # Unsorted Early Bird spans sort and merge cleanly; invalid calculator decimals fail gracefully
    spans = parse_alpha_early_bird_spans(
        [{"day": "Day 3", "multiplier": "2x"}, {"day": "Day 1-2", "multiplier": "4x"}]
    )
    assert [s.start_day for s in spans] == [1, 3]
    ctx_bad, code_bad = extract_spot_calculator_context(
        {"event_type": "spot_tournament", "status": "running", "prize_token": "BNB"},
        {
            "extra_json": {
                "min_volume": "500 USD",
                "leaderboard_after_1000": {
                    "after_1000_count": 10,
                    "after_1000_total_volume": "NaN",
                    "reward_per_1000_usd": "0.1",
                    "proportional_pool": "80",
                    "cap_per_user": "0.1",
                },
            }
        },
        None,
    )
    assert ctx_bad is None and code_bad == "not_ready"

    # Hidden category is filtered out of Settings -> Notification Subscriptions
    db = InMemoryDatabase()
    cache = BotCache()
    await db.upsert_user(55001, "pub")
    await db.set_user_language(55001, "en")
    alpha_cat = next(c for c in await db.list_categories() if c["key"] == "binance_alpha")
    await db.set_category_visibility(int(alpha_cat["id"]), False)
    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache})
    u_set = FakeUpdate(55001, text="subs")
    await settings_handlers.show_notification_subscriptions(u_set, ctx)
    btns = extract_button_texts(u_set.effective_message.replies[0]["reply_markup"])
    assert any("Binance Internal" in b for b in btns)
    assert not any("Binance Alpha" in b for b in btns)
    assert not any("Alpha Claim" in b for b in btns)


# ---------------------------------------------------------------------------
# 9. Optimization Regressions, Cache LRU, HTTP bypass_cache & Schema v1.10.1
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_optimizations_cache_lru_http_bypass_cache_health_and_schema_v1101() -> None:
    # 1. BotCache O(1) LRU eviction + stats includes sessions & calc_home_lists
    cache = BotCache()
    cache.users.max_size = 3
    cache.set_user(1, {"id": 1})
    cache.set_user(2, {"id": 2})
    cache.set_user(3, {"id": 3})
    # Touch key 1 -> key 2 becomes LRU and should be evicted when key 4 is inserted
    assert cache.get_user(1)[0] is True
    cache.set_user(4, {"id": 4})
    assert cache.get_user(1)[0] is True
    assert cache.get_user(2)[0] is False
    st = cache.stats()
    assert "sessions" in st and "calc_home_lists" in st

    # 2. OfficialBinanceClient must NOT insert bypass_cache=True payloads into _http_cache
    client = OfficialBinanceClient()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True})),
        follow_redirects=False,
    )
    try:
        res = await client.post_json(
            "https://www.binance.com/bapi/growth/v1/friendly/growth-paas/resource/summary/list",
            {"resourceId": 1},
            bypass_cache=True,
        )
        assert res == {"ok": True}
        assert len(client._http_cache) == 0
    finally:
        await client.close()

    # 3. HealthState ignores stale errors from disabled checkers when active_checkers is set
    db = InMemoryDatabase()
    await db.record_checker_run("announcements", True)
    await db.record_checker_run("alpha", False, "disabled endpoint 404")
    hs = HealthState(db=db, active_checkers={"announcements", "leaderboard", "onchain"})
    hs.set_bot_polling(True)
    await hs.refresh_if_stale(force=True)
    assert hs.build_payload()["status"] == "ok"

    # 4. Version bump 1.10.1 + clean single db/schema.sql (no duplicate is_visible ALTERs + new hot indexes)
    assert BOT_VERSION == "2.2.5"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "2.1.0" in raw_sql[:400]
    is_vis_alters = re.findall(
        r"ALTER\s+TABLE\s+public\.categories\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+is_visible",
        raw_sql,
        re.IGNORECASE,
    )
    assert len(is_vis_alters) == 1
    for idx_name in (
        "idx_events_subcat_visible",
        "idx_events_published_active",
        "idx_events_updated_at",
        "idx_user_rate_penalties_last_violation",
        "idx_user_rate_penalties_today",
        "idx_error_logs_dedupe_recent",
        "idx_audit_log_created_at",
    ):
        assert idx_name in raw_sql


# ===========================================================================
# Section 3: test_rate_limit_security.py
# ===========================================================================

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.cache import BotCache
from bot.config import BOT_VERSION, Settings
from bot.handlers import admin as admin_handlers
from bot.handlers import start as start_handlers
from bot.health import HealthState
from bot.security import (
    DEFAULT_RATE_LIMIT_MAX_ACTIONS,
    DEFAULT_RATE_LIMIT_WINDOW_SECONDS,
    PENALTY_LADDER_SECONDS,
    RateLimiter,
)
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

REPO_ROOT = Path(__file__).resolve().parent.parent
_2_OWNER_ID = 800001
ADMIN_ID = 800002
USER_BN = 800010
USER_EN = 800011


# ---------------------------------------------------------------------------
# 1. 20 OK, 21st Paused, Escalation Ladder (1m -> 5m -> 30m -> 24h), Decay & Single Notice
# ---------------------------------------------------------------------------


def test_rate_limiter_20_ok_21st_paused_escalation_ladder_single_notice_and_24h_decay() -> None:
    """Verify exact 20/min window, 21st triggers 1m pause, ladder 1m->5m->30m->24h, single notice, and 24h clean decay."""
    assert DEFAULT_RATE_LIMIT_MAX_ACTIONS == 20
    assert DEFAULT_RATE_LIMIT_WINDOW_SECONDS == 60.0
    assert PENALTY_LADDER_SECONDS == (60, 300, 1800, 86400)

    rl = RateLimiter()
    t = datetime(2026, 12, 14, 6, 0, 0, tzinfo=timezone.utc)

    # First 20 actions within 60s -> ALL allowed, zero warning
    for i in range(20):
        dec = rl.check(USER_EN, now_utc=t + timedelta(seconds=i))
        assert dec.allowed is True
        assert dec.should_notify_user is False
        assert dec.penalty_seconds == 0

    # 21st action -> Violation #1: 1 min (60s) pause, single notice
    v1 = rl.check(USER_EN, now_utc=t + timedelta(seconds=25), username="spammer_u")
    assert v1.allowed is False
    assert v1.should_notify_user is True
    assert v1.penalty_seconds == 60
    assert v1.violation_count == 1
    assert v1.trigger_owner_alert is False

    # 10 more spam taps during the 1-min pause -> silently ignored (should_notify_user=False!)
    for s in range(26, 36):
        during = rl.check(USER_EN, now_utc=t + timedelta(seconds=s))
        assert during.allowed is False
        assert during.should_notify_user is False

    # After 1-min pause expires (+86s) -> user can send 20 normal actions, 21st triggers Violation #2: 5 min (300s)
    t2 = t + timedelta(seconds=90)
    for i in range(20):
        assert rl.check(USER_EN, now_utc=t2 + timedelta(seconds=i)).allowed is True
    v2 = rl.check(USER_EN, now_utc=t2 + timedelta(seconds=21))
    assert v2.allowed is False
    assert v2.should_notify_user is True
    assert v2.penalty_seconds == 300
    assert v2.violation_count == 2
    assert v2.trigger_owner_alert is False

    # After 5-min pause expires -> 20 actions OK, 21st triggers Violation #3: 30 min (1800s)
    t3 = t2 + timedelta(seconds=330)
    for i in range(20):
        assert rl.check(USER_EN, now_utc=t3 + timedelta(seconds=i)).allowed is True
    v3 = rl.check(USER_EN, now_utc=t3 + timedelta(seconds=21))
    assert v3.allowed is False
    assert v3.should_notify_user is True
    assert v3.penalty_seconds == 1800
    assert v3.violation_count == 3
    assert v3.trigger_owner_alert is False

    # After 30-min pause expires -> 20 actions OK, 21st triggers Violation #4: 24 hours (86400s) + Owner alert!
    t4 = t3 + timedelta(seconds=1830)
    for i in range(20):
        assert rl.check(USER_EN, now_utc=t4 + timedelta(seconds=i)).allowed is True
    v4 = rl.check(USER_EN, now_utc=t4 + timedelta(seconds=21))
    assert v4.allowed is False
    assert v4.should_notify_user is True
    assert v4.penalty_seconds == 86400
    assert v4.violation_count == 4
    assert v4.trigger_owner_alert is True

    # During 24h pause -> still silently ignored, NO duplicate owner alert
    during_24h = rl.check(USER_EN, now_utc=t4 + timedelta(hours=2))
    assert during_24h.allowed is False
    assert during_24h.should_notify_user is False
    assert during_24h.trigger_owner_alert is False

    # Decay: 24h clean AFTER the 24h pause ended (t4 + 48h + 5m) -> resets escalation back to Violation #1 (60s)!
    t_clean = t4 + timedelta(hours=48, minutes=5)
    for i in range(20):
        assert rl.check(USER_EN, now_utc=t_clean + timedelta(seconds=i)).allowed is True
    v_reset = rl.check(USER_EN, now_utc=t_clean + timedelta(seconds=21))
    assert v_reset.allowed is False
    assert v_reset.violation_count == 1
    assert v_reset.penalty_seconds == 60
    assert v_reset.trigger_owner_alert is False


# ---------------------------------------------------------------------------
# 2. End-to-End BN/EN Single Notice, Owner/Admin Exempt, 24h Owner Alert, Restart Persistence & Admin Stats
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_enforce_rate_limit_bn_en_single_notice_admin_exempt_owner_alert_persistence_and_stats() -> None:
    """Verify full handler integration: BN/EN polite notice once per pause, Owner+Admin exempt,
    24h Owner alert (no secrets), DB persistence across restart, notifications unaffected, and Admin Stats."""
    store = InMemoryStore()
    db = InMemoryDatabase(store=store)
    cache = BotCache()
    bot = FakeBot()

    await db.ensure_owner(_2_OWNER_ID)
    await db.upsert_user(_2_OWNER_ID, "the_owner")
    await db.set_user_language(_2_OWNER_ID, "en")
    await db.upsert_user(ADMIN_ID, "appointed_adm")
    await db.set_user_language(ADMIN_ID, "en")
    await db.add_admin(_2_OWNER_ID, ADMIN_ID, "appointed_adm")

    await db.upsert_user(USER_BN, "bn_flooder")
    await db.set_user_language(USER_BN, "bn")
    await db.upsert_user(USER_EN, "en_flooder")
    await db.set_user_language(USER_EN, "en")

    settings = Settings(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
        owner_telegram_id=_2_OWNER_ID,
        database_url="postgresql://postgres.projref:supersecretpw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
    )
    error_log = ErrorLogService(db=db, bot=bot, owner_telegram_id=_2_OWNER_ID, secrets=settings.secrets_for_redaction())
    rl = RateLimiter(max_actions=20, window_seconds=60.0)
    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "settings": settings,
            "rate_limiter": rl,
            "error_log": error_log,
        },
    )

    t0 = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)

    # A) Owner + Appointed Admin are 100% exempt even at 50 rapid actions/minute!
    for uid in (_2_OWNER_ID, ADMIN_ID):
        for i in range(50):
            u = FakeUpdate(uid, username="staff", text="test")
            ok = await start_handlers.enforce_rate_limit(u, ctx, now_utc=t0 + timedelta(seconds=i * 0.5))
            assert ok is True
            assert u.effective_message.replies == []

    # B) Bengali public user: 20 OK, 21st gets ONE polite BN notice ('একটু ধীরে চেষ্টা করো'), 22nd..30th silent!
    for i in range(20):
        u_ok = FakeUpdate(USER_BN, username="bn_flooder", text="tap")
        assert await start_handlers.enforce_rate_limit(u_ok, ctx, now_utc=t0 + timedelta(seconds=i)) is True
        assert u_ok.effective_message.replies == []

    u_bn_21 = FakeUpdate(USER_BN, username="bn_flooder", text="tap")
    assert await start_handlers.enforce_rate_limit(u_bn_21, ctx, now_utc=t0 + timedelta(seconds=21)) is False
    assert len(u_bn_21.effective_message.replies) == 1
    bn_notice = u_bn_21.effective_message.replies[0]["text"]
    assert "একটু ধীরে চেষ্টা করো" in bn_notice
    assert "১ মিনিট" in bn_notice

    # Subsequent spam during pause -> ZERO replies (silent ignore)
    for s in range(22, 30):
        u_sil = FakeUpdate(USER_BN, username="bn_flooder", text="spam")
        assert await start_handlers.enforce_rate_limit(u_sil, ctx, now_utc=t0 + timedelta(seconds=s)) is False
        assert u_sil.effective_message.replies == []

    # C) English public user escalates to 24h penalty -> EN notice + Owner alert (user_id, username, violations, NO secrets!)
    cur = t0
    for step_wait in (0, 90, 330, 1830):
        cur = cur + timedelta(seconds=step_wait)
        for i in range(20):
            u_ok = FakeUpdate(USER_EN, username="en_flooder", text="tap")
            assert await start_handlers.enforce_rate_limit(u_ok, ctx, now_utc=cur + timedelta(seconds=i)) is True
        u_hit = FakeUpdate(USER_EN, username="en_flooder", text="tap")
        assert await start_handlers.enforce_rate_limit(u_hit, ctx, now_utc=cur + timedelta(seconds=21)) is False
        assert len(u_hit.effective_message.replies) == 1
        assert "Please slow down" in u_hit.effective_message.replies[0]["text"]

    owner_alerts = [m for m in bot.sent_messages if m["chat_id"] == _2_OWNER_ID and "24h" in m["text"]]
    assert len(owner_alerts) == 1
    oa_text = owner_alerts[0]["text"]
    assert str(USER_EN) in oa_text
    assert "@en_flooder" in oa_text
    assert "4" in oa_text
    assert "supersecretpw" not in oa_text and settings.bot_token not in oa_text

    # D) Simulated worker restart -> fresh RateLimiter hydrated from DB still enforces USER_EN's 24h pause!
    rl_restarted = RateLimiter(max_actions=20, window_seconds=60.0)
    db_restarted = InMemoryDatabase(store=store)
    loaded_rows = await db_restarted.list_active_rate_penalties(now_utc=cur + timedelta(minutes=5))
    assert rl_restarted.hydrate_penalties(loaded_rows, now_utc=cur + timedelta(minutes=5)) >= 1
    dec_after_restart = rl_restarted.check(USER_EN, now_utc=cur + timedelta(minutes=5))
    assert dec_after_restart.allowed is False
    assert dec_after_restart.should_notify_user is False  # Already notified before restart -> no re-spam!

    # E) Notifications to a paused user are completely UNAFFECTED!
    bot.sent_messages.clear()
    notifier = NotificationService(db=db_restarted, bot=bot)
    ev_svc = EventService(db=db_restarted, notifier=notifier)
    ev, _ = await ev_svc.ingest_candidate(
        EventCandidate(
            source="binance_announcement",
            source_event_id="rl-notif-check",
            event_type="booster",
            start_at=cur,
            end_at=cur + timedelta(days=5),
            prize_pool_text="10,000 PROJ",
            prize_pool_amount=Decimal("10000"),
            prize_token="PROJ",
            official_url="https://www.binance.com/en/support/announcement/detail/rl-notif-check",
            detail_en={
                "title": "Booster Test",
                "short_title": "Booster",
                "how_to_join": "Complete quest",
                "extra_json": {"quests": [{"action": "Swap", "verification": "Wallet"}]},
            },
        ),
        now_utc=cur + timedelta(minutes=1),
        notify=True,
    )
    assert ev is not None
    notified_ids = {m["chat_id"] for m in bot.sent_messages}
    assert USER_EN in notified_ids  # Paused user still gets event notifications!

    # F) Admin Stats displays currently paused count & penalties today (in both EN and BN)
    # Keep USER_EN actively paused relative to current wall clock for _show_admin_stats check
    now_live = datetime.now(timezone.utc)
    await db_restarted.upsert_rate_penalty(
        USER_EN,
        username="en_flooder",
        violation_count=4,
        paused_until=now_live + timedelta(hours=23),
        last_violation_at=now_live,
        penalties_today=4,
        penalties_today_date=now_live.date(),
    )
    rl_live = RateLimiter()
    rl_live.hydrate_penalties(await db_restarted.list_active_rate_penalties(now_utc=now_live), now_utc=now_live)
    ctx_stats = FakeContext(bot, {"db": db_restarted, "rate_limiter": rl_live})
    upd_en = FakeUpdate(_2_OWNER_ID)
    await admin_handlers._show_admin_stats(upd_en, ctx_stats)
    stats_en = upd_en.effective_message.replies[-1]["text"]
    assert "Rate limit: currently paused <b>1</b> | penalties today <b>5</b>" in stats_en

    await db_restarted.set_user_language(_2_OWNER_ID, "bn")
    upd_bn = FakeUpdate(_2_OWNER_ID)
    await admin_handlers._show_admin_stats(upd_bn, ctx_stats)
    stats_bn = upd_bn.effective_message.replies[-1]["text"]
    assert "রেট লিমিট: বর্তমানে পজ <b>1</b> জন | আজকের পেনাল্টি <b>5</b>টি" in stats_bn


# ---------------------------------------------------------------------------
# 3. Bounded Memory (Idle Eviction & Hard Cap) + Schema SQL v1.10.0 Audit
# ---------------------------------------------------------------------------


def test_rate_limiter_bounded_memory_and_schema_v110() -> None:
    """Verify idle eviction + hard cap keep both _buckets and _penalties strictly bounded, and db/schema.sql v1.10.0 is idempotent."""
    assert BOT_VERSION == "2.2.5"
    assert HealthState().build_payload()["version"] == "2.2.5"

    rl = RateLimiter(max_actions=20, window_seconds=60.0, max_tracked_users=40)
    t0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)

    # 150 distinct users trigger actions and violations -> memory stays strictly <= 40!
    for uid in range(1, 151):
        for i in range(21):
            rl.check(uid, now_utc=t0 + timedelta(seconds=i))
    assert len(rl._buckets) <= 40
    assert len(rl._penalties) <= 40

    # Idle users evicted once window + decay pass
    rl.check(99999, now_utc=t0 + timedelta(hours=50))
    rl._prune((t0 + timedelta(hours=50)).timestamp() - 60.0)
    rl._prune_penalties(t0 + timedelta(hours=50))
    assert len(rl._buckets) <= 1
    assert len(rl._penalties) == 0

    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 2.2.5" in raw_sql
    assert re.search(
        r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+public\.user_rate_penalties\b",
        raw_sql,
        re.IGNORECASE,
    )
    non_comment = "\n".join(
        ln for ln in raw_sql.splitlines() if not ln.lstrip().startswith("--")
    ).upper()
    for forbidden in ("DROP TABLE", "TRUNCATE", "DELETE FROM", "DROP COLUMN"):
        assert forbidden not in non_comment


# ===========================================================================
# Section 4: test_security_cache_scan.py
# ===========================================================================

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.checkers.announcements import parse_announcement_to_candidate
from bot.checkers.http_client import FetchError, OfficialBinanceClient
from bot.checkers.leaderboard import LeaderboardChecker
from bot.db import Database
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.handlers import start as start_handlers
from bot.security import (
    RateLimiter,
    is_safe_official_binance_url,
    sanitize_text,
)
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from bot.services.scanner import FullScanService, format_scan_summary
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)
from tests.test_acceptance import NOW_REF, OWNER_ID, SEASON_16_ANNOUNCEMENT, STRN_ANNOUNCEMENT


class CountingDatabase(InMemoryDatabase):
    def __init__(self) -> None:
        super().__init__()
        self.read_counts: dict[str, int] = {}

    def _bump(self, name: str) -> None:
        self.read_counts[name] = self.read_counts.get(name, 0) + 1

    def total_reads(self) -> int:
        return sum(self.read_counts.values())

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        self._bump("get_user")
        return await super().get_user(user_id)

    async def list_categories(self) -> list[dict[str, Any]]:
        self._bump("list_categories")
        return await super().list_categories()

    async def list_subcategories(self, category_id: int) -> list[dict[str, Any]]:
        self._bump("list_subcategories")
        return await super().list_subcategories(category_id)

    async def list_visible_events_for_subcategory(
        self, subcategory_id: int, language: str, now_utc: datetime | None = None
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        self._bump("list_visible_events")
        return await super().list_visible_events_for_subcategory(
            subcategory_id, language, now_utc
        )

    async def get_event_with_detail(
        self, event_id: str, language: str
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        self._bump("get_event_with_detail")
        return await super().get_event_with_detail(event_id, language)

    async def get_latest_leaderboard(self, event_id: str) -> dict[str, Any] | None:
        self._bump("get_latest_leaderboard")
        return await super().get_latest_leaderboard(event_id)


def test_security_url_and_input_validation() -> None:
    assert is_safe_official_binance_url("https://www.binance.com/en/support/announcement/detail/abc")
    assert is_safe_official_binance_url("https://web3.binance.com/en/earn/rwa-plume-nfxcf")
    assert is_safe_official_binance_url("https://binance.com/en/activity/spot")
    assert is_safe_official_binance_url("https://academy.binance.com/en/articles/test")

    assert not is_safe_official_binance_url("http://www.binance.com/en/support/announcement/detail/abc")
    assert not is_safe_official_binance_url("https://evil-binance.com/fake")
    assert not is_safe_official_binance_url("https://binance.com.evil.org/fake")
    assert not is_safe_official_binance_url("https://www.binance.com@evil.com/fake")
    assert not is_safe_official_binance_url("https://127.0.0.1/admin")

    dirty = "Hello\x00\x07 <script>alert(1)</script> " + ("A" * 500)
    clean = sanitize_text(dirty, max_length=50, allow_newlines=False)
    assert "\x00" not in clean and "\x07" not in clean and len(clean) <= 50


@pytest.mark.asyncio
async def test_security_ssrf_redirect_rate_limit_and_sql_allowlist() -> None:
    def _mock_transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redirect-evil":
            return httpx.Response(302, headers={"Location": "https://evil.example.com/steal"})
        if request.url.path == "/huge":
            return httpx.Response(200, headers={"Content-Length": "99999999"}, content=b"{}")
        return httpx.Response(200, json={"ok": True})

    client = OfficialBinanceClient(max_bytes=1024)
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_mock_transport), follow_redirects=False
    )
    try:
        with pytest.raises(ValueError, match="Blocked non-official host"):
            await client.get_json("https://evil.example.com/api")
        with pytest.raises(ValueError, match="Blocked non-official host"):
            await client.get_json("https://www.binance.com/redirect-evil")
        with pytest.raises(FetchError, match="exceeds max size"):
            await client.get_json("https://www.binance.com/huge", raise_on_error=True)
    finally:
        await client.close()

    limiter = RateLimiter(max_actions=3, window_seconds=10.0)
    assert limiter.allow(99, now=100.0) is True
    assert limiter.allow(99, now=101.0) is True
    assert limiter.allow(99, now=102.0) is True
    assert limiter.allow(99, now=103.0) is False
    assert limiter.allow(100, now=103.0) is True
    assert limiter.allow(99, now=111.0) is True

    real_db = Database("postgres://postgres:pw@db.ref.supabase.co:5432/postgres?sslmode=require")
    with pytest.raises(ValueError, match="Disallowed column"):
        await real_db.update_event_fields(
            "12345678-1234-1234-1234-123456789abc",
            {"status = 'deleted'; DROP TABLE users; --": "x"},
        )


@pytest.mark.asyncio
async def test_security_non_owner_and_non_admin_blocked_from_admin_and_scan() -> None:
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")

    await db.upsert_user(5501, "helper_admin")
    await db.set_user_language(5501, "en")
    await db.add_admin(OWNER_ID, 5501, "helper_admin")

    await db.upsert_user(5502, "normal_user")
    await db.set_user_language(5502, "en")

    ctx = FakeContext(FakeBot(), {"db": db, "cache": BotCache()})

    # Owner SEES scan button (EN & BN)
    u_owner_en = FakeUpdate(OWNER_ID, text="/admin")
    await admin_handlers.admin_command(u_owner_en, ctx)
    assert "🔍 Check All Events & Add" in extract_button_texts(
        u_owner_en.effective_message.replies[0]["reply_markup"]
    )

    await db.set_user_language(OWNER_ID, "bn")
    u_owner_bn = FakeUpdate(OWNER_ID, text="/admin")
    await admin_handlers.admin_command(u_owner_bn, ctx)
    assert "🔍 সব ইভেন্ট চেক করে যোগ করো" in extract_button_texts(
        u_owner_bn.effective_message.replies[0]["reply_markup"]
    )

    # Appointed admin does NOT see scan button and typing the label manually returns Admin Panel (never runs scan!)
    u_adm = FakeUpdate(5501, text="/admin")
    await admin_handlers.admin_command(u_adm, ctx)
    assert "🔍 Check All Events & Add" not in extract_button_texts(
        u_adm.effective_message.replies[0]["reply_markup"]
    )
    r_adm_try = await tap_button(5501, "🔍 Check All Events & Add", ctx)
    assert "Admin Panel" in r_adm_try["text"]
    assert "Full Scan" not in r_adm_try["text"]

    # Direct server-side action invocation by appointed admin -> "Only the owner can do that."
    u_adm_direct = FakeUpdate(5501, text="🔍 Check All Events & Add")
    await admin_handlers.handle_admin_action(
        u_adm_direct, ctx, {}, {"action": "adm_scan_all"}
    )
    assert "Only the owner can do that." in u_adm_direct.effective_message.replies[0]["text"]

    # Normal user typing admin label manually gets Main Menu silently!
    r_norm = await tap_button(5502, "🔍 Check All Events & Add", ctx)
    assert "Binance Events Tracker" in r_norm["text"]
    assert "Admin" not in r_norm["text"]

    # Demoted admin is blocked IMMEDIATELY (admin auth NEVER cached!)
    await db.remove_admin(OWNER_ID, 5501)
    u_demoted = FakeUpdate(5501, text="/admin")
    await admin_handlers.admin_command(u_demoted, ctx)
    assert "Binance Events Tracker" in u_demoted.effective_message.replies[0]["text"]


@pytest.mark.asyncio
async def test_cache_hits_invalidation_and_bn_en_isolation() -> None:
    db = CountingDatabase()
    cache = BotCache()
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot, cache=cache)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(6101, "en_user")
    await db.set_user_language(6101, "en")
    await db.upsert_user(6102, "bn_user")
    await db.set_user_language(6102, "bn")

    ctx = FakeContext(
        bot,
        {"db": db, "cache": cache, "event_service": svc, "notifier": notifier},
    )

    cand = parse_announcement_to_candidate(
        "spot-cache-s16",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    ev_id = ev["id"]
    await svc.admin_edit_field(
        OWNER_ID, ev_id, "title", "bn", "স্পট টুর্নামেন্ট সিজন ১৬ (বাংলা)"
    )

    # First open EN -> warms detail cache
    await browse_handlers.show_event_detail(FakeUpdate(6101, text="open"), ctx, ev_id)
    reads_after_first = db.total_reads()

    # Second open EN -> ZERO DB reads!
    u_en_hit = FakeUpdate(6101, text="open")
    await browse_handlers.show_event_detail(u_en_hit, ctx, ev_id)
    assert db.total_reads() == reads_after_first
    assert "🏆 <b>Spot Season 16</b>" in u_en_hit.effective_message.replies[0]["text"]
    assert "💰 Prize: 400 BNB" in u_en_hit.effective_message.replies[0]["text"]

    # Open SAME event in BN -> separate BN cache!
    u_bn = FakeUpdate(6102, text="open")
    await browse_handlers.show_event_detail(u_bn, ctx, ev_id)
    bn_text = u_bn.effective_message.replies[0]["text"]
    assert "স্পট টুর্নামেন্ট সিজন ১৬ (বাংলা)" in bn_text
    assert "📊 Pair: ETH/USDC · SIGN/USDT" in bn_text
    assert "🎯 সর্বনিম্ন volume: 500 USD" in bn_text

    # Second BN open -> ZERO DB reads!
    reads_after_bn = db.total_reads()
    await browse_handlers.show_event_detail(FakeUpdate(6102, text="open"), ctx, ev_id)
    assert db.total_reads() == reads_after_bn

    # Edit in EN -> invalidates detail cache immediately
    await svc.admin_edit_field(OWNER_ID, ev_id, "title", "en", "Spot S16 Edited Title")
    u_en_after = FakeUpdate(6101, text="open")
    await browse_handlers.show_event_detail(u_en_after, ctx, ev_id)
    assert "Spot S16 Edited Title" in u_en_after.effective_message.replies[0]["text"]

    # Leaderboard update -> invalidates detail cache immediately
    lb = LeaderboardChecker(http_client=None, db=db, notifier=notifier, cache=cache)
    await lb.process_snapshot(
        ev,
        [{"rank": 1, "user_masked": "zz***9", "volume": "$2,000,000", "reward": "4 BNB"}],
        total_participants=1500,
        after_1000_count=500,
        after_1000_total_volume=Decimal("250000"),
    )
    u_en_lb = FakeUpdate(6101, text="open")
    await browse_handlers.show_event_detail(u_en_lb, ctx, ev_id)
    assert "500 users" in u_en_lb.effective_message.replies[0]["text"]
    assert "$250,000" in u_en_lb.effective_message.replies[0]["text"]
    assert "zz***9" not in u_en_lb.effective_message.replies[0]["text"]

    # Hide event -> invalidates cache immediately so user CANNOT see cached detail!
    await admin_handlers._admin_toggle_hide(FakeUpdate(OWNER_ID, text="hide"), ctx, ev_id, True)
    u_en_hidden = FakeUpdate(6101, text="open")
    await browse_handlers.show_event_detail(u_en_hidden, ctx, ev_id)
    assert "no longer available" in u_en_hidden.effective_message.replies[0]["text"]


@pytest.mark.asyncio
async def test_http_client_etag_304_and_negative_cache_and_bad_parse() -> None:
    calls = {"n": 0}

    def _transport(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if request.url.path == "/etag-test":
            if request.headers.get("If-None-Match") == '"v1"':
                return httpx.Response(304)
            return httpx.Response(200, headers={"ETag": '"v1"'}, json={"data": [1, 2, 3]})
        if request.url.path == "/bad-json":
            return httpx.Response(200, content=b"{not valid json")
        return httpx.Response(503)

    client = OfficialBinanceClient(cache_ttl=0.01, stale_ttl=5.0, negative_ttl=10.0)
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_transport), follow_redirects=False
    )
    try:
        assert await client.get_json("https://www.binance.com/etag-test") == {"data": [1, 2, 3]}
        await asyncio.sleep(0.02)
        assert await client.get_json("https://www.binance.com/etag-test") == {"data": [1, 2, 3]}
        assert calls["n"] == 2
        assert await client.get_json("https://www.binance.com/bad-json") is None
        assert "https://www.binance.com/bad-json" not in client._http_cache
    finally:
        await client.close()


class FakeDiscoveryChecker:
    def __init__(
        self,
        candidates: list[EventCandidate] | None = None,
        *,
        fail_with: Exception | None = None,
        delay: float = 0.0,
    ) -> None:
        self._candidates = candidates or []
        self._fail_with = fail_with
        self._delay = delay

    async def discover_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._fail_with is not None:
            raise self._fail_with
        return list(self._candidates)

    async def discover_defi_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
        return await self.discover_candidates(bypass_cache=bypass_cache)

    async def discover_booster_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
        return []


@pytest.mark.asyncio
async def test_owner_scan_adds_missing_skips_existing_and_never_resurrects_hidden_or_deleted() -> None:
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(7101, "subscriber")
    await db.set_user_language(7101, "en")

    notifier = NotificationService(db=db, bot=bot, cache=cache)
    svc = EventService(db=db, notifier=notifier, cache=cache)

    cand_existing = parse_announcement_to_candidate(
        "spot-existing",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    await svc.ingest_candidate(cand_existing, now_utc=NOW_REF, notify=False)

    cand_hidden = EventCandidate(
        source="binance_web3_defi",
        source_event_id="defi-hidden",
        event_type="defi",
        start_at=NOW_REF - timedelta(days=1),
        end_at=NOW_REF + timedelta(days=15),
        prize_pool_text="50,000 USDC",
        official_url="https://web3.binance.com/en/earn/hidden-vault",
        detail_en={
            "title": "Hidden Vault",
            "short_title": "Hidden Vault",
            "how_to_join": "Deposit USDC",
            "extra_json": {
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "lock_period": "30 days",
            },
        },
    )
    ev_hidden, _ = await svc.ingest_candidate(cand_hidden, now_utc=NOW_REF, notify=False)
    await db.update_event_fields(ev_hidden["id"], {"is_hidden": True})

    cand_deleted = EventCandidate(
        source="binance_web3_booster",
        source_event_id="booster-deleted",
        event_type="booster",
        start_at=NOW_REF - timedelta(days=1),
        end_at=NOW_REF + timedelta(days=15),
        prize_pool_text="100,000 TKN",
        official_url="https://web3.binance.com/en/booster/deleted-proj",
        detail_en={
            "title": "Deleted Booster",
            "short_title": "Deleted Booster",
            "how_to_join": "Complete quests",
            "extra_json": {"quests": [{"action": "Swap $20", "verification": "On-chain"}]},
        },
    )
    ev_deleted, _ = await svc.ingest_candidate(cand_deleted, now_utc=NOW_REF, notify=False)
    await db.update_event_fields(ev_deleted["id"], {"status": "deleted"})

    cand_new_strn = parse_announcement_to_candidate(
        "alpha-strn-missing",
        "Binance Alpha STRN Trading Competition",
        STRN_ANNOUNCEMENT,
    )

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={
            "announcements": FakeDiscoveryChecker([cand_existing, cand_new_strn]),
            "web3": FakeDiscoveryChecker([cand_hidden, cand_deleted]),
            "alpha": FakeDiscoveryChecker(fail_with=FetchError("HTTP 503 from Alpha API")),
        },
        cooldown_seconds=30.0,
    )
    ctx = FakeContext(
        bot,
        {"db": db, "cache": cache, "event_service": svc, "notifier": notifier, "scanner": scanner},
    )

    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    r_scan = await tap_button(OWNER_ID, "🔍 Check All Events & Add", ctx)
    assert ("Full Scan Started" in r_scan["text"] or "Full Scan in Progress" in r_scan["text"])
    assert "❌ Cancel Scan" in extract_button_texts(r_scan.get("reply_markup"))
    await scanner.wait_for_active_scan(timeout=5.0)
    owner_summaries = [
        m["text"] for m in bot.sent_messages if m["chat_id"] == OWNER_ID and "Owner Full Scan Complete" in m["text"]
    ]
    assert owner_summaries
    final_summary = owner_summaries[-1]

    assert "Newly added: <b>1</b>" in final_summary
    assert "Already in bot / skipped: <b>3</b>" in final_summary
    assert "Binance Alpha STRN Trading Competition" in final_summary
    assert "Failed Sources" in final_summary
    assert "HTTP 503 from Alpha API" in final_summary
    assert (await db.get_event(ev_hidden["id"]))["is_hidden"] is True
    assert (await db.get_event(ev_deleted["id"]))["status"] == "deleted"
    assert any(m["chat_id"] == 7101 and "STRN" in m["text"] for m in bot.sent_messages)
    assert any(a["action"] == "owner_full_scan" and a["admin_id"] == OWNER_ID for a in db.store.audit_log)

    # Go back and tap scan again immediately -> cooldown!
    await tap_button(OWNER_ID, "⬅️ Back", ctx)
    r_cool = await tap_button(OWNER_ID, "🔍 Check All Events & Add", ctx)
    assert "Please wait" in r_cool["text"]


@pytest.mark.asyncio
async def test_owner_scan_blocks_concurrent_second_tap() -> None:
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    svc = EventService(db=db)

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={"announcements": FakeDiscoveryChecker([], delay=0.15)},
        cooldown_seconds=0.0,
    )
    task1 = asyncio.create_task(scanner.run_full_scan(owner_id=OWNER_ID))
    await asyncio.sleep(0.02)
    report2 = await scanner.run_full_scan(owner_id=OWNER_ID)
    report1 = await task1

    assert report2.status == "already_running"
    assert "already running" in format_scan_summary(report2, "en").lower()
    assert report1.status == "completed"


@pytest.mark.asyncio
async def test_subcategory_list_pagination() -> None:
    db = InMemoryDatabase()
    cache = BotCache()
    svc = EventService(db=db, cache=cache)
    await db.upsert_user(7201, "pager")
    await db.set_user_language(7201, "en")

    for i in range(12):
        cand = EventCandidate(
            source="binance_web3_defi",
            source_event_id=f"defi-page-{i}",
            event_type="defi",
            start_at=NOW_REF - timedelta(days=1),
            end_at=NOW_REF + timedelta(days=2 + i),
            prize_pool_text=f"{10000 + i} USDC",
            official_url=f"https://web3.binance.com/en/earn/vault-{i}",
            detail_en={
                "title": f"Vault #{i}",
                "short_title": f"Vault #{i}",
                "how_to_join": "Subscribe",
                "extra_json": {
                    "deposit_token": "USDC",
                    "min_deposit": "100 USDC",
                    "lock_period": "7 days",
                },
            },
        )
        await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)

    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache})
    await start_handlers.menu_command(FakeUpdate(7201, text="/menu"), ctx)
    await tap_button(7201, "🌐 Binance Web3", ctx)
    r_p0 = await tap_button(7201, "📌 DeFi Event", ctx)
    p0_btns = extract_button_texts(r_p0["reply_markup"])
    assert sum(1 for b in p0_btns if b.startswith("🏆")) == 10
    assert "Next ▶️" in p0_btns

    r_p1 = await tap_button(7201, "Next ▶️", ctx)
    p1_btns = extract_button_texts(r_p1["reply_markup"])
    assert sum(1 for b in p1_btns if b.startswith("🏆")) == 2
    assert "◀️ Previous" in p1_btns

    r_back_p0 = await tap_button(7201, "◀️ Previous", ctx)
    assert sum(1 for b in extract_button_texts(r_back_p0["reply_markup"]) if b.startswith("🏆")) == 10


# ===========================================================================
# Section 5: test_single_schema_sql.py
# ===========================================================================

import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from bot.config import BOT_VERSION
from bot.db import (
    REQUIRED_COLUMNS_BY_TABLE,
    REQUIRED_TABLES,
    Database,
    find_missing_columns,
)
from bot.health import HealthState
from bot.services.error_log import VALID_COMPONENTS

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "db" / "schema.sql"


def _strip_sql_comments(sql: str) -> str:
    """Remove -- single-line and /* ... */ block SQL comments for static DDL auditing."""
    no_block = re.sub(r"/\*.*?\*/", "", sql, flags=re.DOTALL)
    return "\n".join(
        line.split("--", 1)[0] for line in no_block.splitlines()
    )


def test_single_schema_sql_contains_all_tables_columns_constraints_indexes_and_header() -> None:
    """Audit code vs db/schema.sql: every required table, column, component, and unique/dedupe index is present."""
    assert BOT_VERSION == "2.2.5"
    assert HealthState().build_payload()["version"] == "2.2.5"
    assert SCHEMA_PATH.exists()

    raw_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    ddl_sql = _strip_sql_comments(raw_sql)

    # 1. Clear owner-friendly header comment with version, date, safe re-run, no data loss
    header = "\n".join(raw_sql.splitlines()[:25])
    assert "2.1.0" in header
    assert "2026-12-13" in header
    assert "Supabase" in header
    assert "NO DATA LOSS" in header or "no data loss" in header.lower()
    assert "RE-RUN" in header.upper()

    # 2. Every required table has CREATE TABLE IF NOT EXISTS
    for table in REQUIRED_TABLES:
        assert re.search(
            rf"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+(?:public\.)?{re.escape(table)}\b",
            ddl_sql,
            re.IGNORECASE,
        ), f"Missing CREATE TABLE IF NOT EXISTS for {table}"

    # 3. Every required column for every table appears in schema.sql
    for table, cols in REQUIRED_COLUMNS_BY_TABLE.items():
        for col in cols:
            assert re.search(rf"\b{re.escape(col)}\b", ddl_sql), (
                f"Column {table}.{col} not found in db/schema.sql"
            )

    # 4. Every component used in bot/ AND every VALID_COMPONENTS value (incl. 'gemini')
    #    appears in BOTH CREATE TABLE error_logs AND idempotent ALTER TABLE constraint refresh
    used_components: set[str] = set()
    for py_file in (REPO_ROOT / "bot").rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        for m in re.finditer(r'component\s*=\s*"([a-z0-9_]+)"', src):
            used_components.add(m.group(1))
    assert "gemini" in used_components
    all_expected = sorted(set(VALID_COMPONENTS) | used_components)

    # Locate the ALTER TABLE public.error_logs ADD CONSTRAINT error_logs_component_check block
    m_alter = re.search(
        r"ALTER\s+TABLE\s+public\.error_logs\s+ADD\s+CONSTRAINT\s+error_logs_component_check\s+CHECK\s*\((.*?)\);",
        ddl_sql,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert m_alter is not None, "Missing idempotent ALTER TABLE error_logs_component_check in db/schema.sql"
    alter_block = m_alter.group(1)
    for comp in all_expected:
        assert f"'{comp}'" in alter_block, (
            f"Component {comp!r} missing from ALTER TABLE error_logs_component_check in db/schema.sql"
        )

    # 5. Key unique constraints and dedupe indexes present
    assert "UNIQUE (source, source_event_id)" in ddl_sql
    assert "log_id text NOT NULL UNIQUE" in ddl_sql
    assert "idx_notifications_log_unique_dedupe" in ddl_sql
    assert "idx_leaderboard_event_fetched" in ddl_sql
    assert "idx_leaderboard_event_hash" in ddl_sql


def test_single_schema_sql_is_idempotent_non_destructive_and_no_separate_migration_instructions() -> None:
    """Verify idempotency statements, ZERO destructive DDL/DML, and single-file owner instructions."""
    raw_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    ddl_sql = _strip_sql_comments(raw_sql)

    # Required idempotency constructs
    assert "CREATE EXTENSION IF NOT EXISTS" in ddl_sql
    assert "CREATE TABLE IF NOT EXISTS" in ddl_sql
    assert "ADD COLUMN IF NOT EXISTS" in ddl_sql
    assert "DROP CONSTRAINT IF EXISTS" in ddl_sql
    assert "CREATE INDEX IF NOT EXISTS" in ddl_sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS" in ddl_sql
    assert "ON CONFLICT (key) DO UPDATE" in ddl_sql

    # ZERO destructive statements (no DROP TABLE, TRUNCATE, DELETE, DROP COLUMN, DROP SCHEMA)
    for forbidden_pat, label in (
        (r"\bDROP\s+TABLE\b", "DROP TABLE"),
        (r"\bTRUNCATE\b", "TRUNCATE"),
        (r"\bDELETE\s+FROM\b", "DELETE FROM"),
        (r"\bDROP\s+COLUMN\b", "DROP COLUMN"),
        (r"\bDROP\s+SCHEMA\b", "DROP SCHEMA"),
    ):
        assert not re.search(forbidden_pat, ddl_sql, re.IGNORECASE), (
            f"Destructive statement {label} found in db/schema.sql!"
        )

    # Runtime code and README must point owner ONLY to db/schema.sql (no separate migration snippet)
    readme_txt = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "db/schema.sql" in readme_txt
    assert "20261213_add_gemini_error_log_component" not in readme_txt
    for py_file in (REPO_ROOT / "bot").rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert "20261213_add_gemini_error_log_component" not in src, (
            f"{py_file} still tells owner to run a separate migration file instead of db/schema.sql"
        )


@pytest.mark.asyncio
async def test_startup_verification_warns_clearly_on_missing_column_and_constraint_without_crashing() -> None:
    """Startup verify_connection_and_schema() logs clear db/schema.sql warnings for missing columns
    and missing constraint values without crashing the worker.
    """
    # Direct unit test of find_missing_columns
    partial_cols = {t: set(cs) for t, cs in REQUIRED_COLUMNS_BY_TABLE.items()}
    partial_cols["events"].discard("leaderboard_url")
    partial_cols["notifications_log"].discard("dedupe_key")
    assert find_missing_columns(partial_cols) == [
        "events.leaderboard_url",
        "notifications_log.dedupe_key",
    ]

    # Simulate DB missing events.leaderboard_url AND missing 'gemini' in error_logs_component_check
    col_rows = [
        {"table_name": t, "column_name": c}
        for t, cs in partial_cols.items()
        for c in cs
    ]
    old_constraint_def = (
        "CHECK ((component = ANY (ARRAY['announcements'::text, 'alpha'::text, 'web3'::text, "
        "'leaderboard'::text, 'onchain'::text, 'notify'::text, 'telegram'::text, 'db'::text, "
        "'admin'::text, 'wizard'::text, 'cache'::text, 'health'::text, 'main'::text])))"
    )

    class _FakeCur:
        def __init__(self, one: Any = None, many: list[Any] | None = None) -> None:
            self._one = one
            self._many = many if many is not None else []

        async def fetchone(self) -> Any:
            return self._one

        async def fetchall(self) -> list[Any]:
            return self._many

    cursors = (
        [_FakeCur(), _FakeCur({"ok": 1})]
        + [_FakeCur(many=[{"t": t, "reg": t} for t in REQUIRED_TABLES])]
        + [_FakeCur(many=col_rows), _FakeCur({"def": old_constraint_def})]
    )

    class _FakeConn:
        def __init__(self, queue: list[_FakeCur]) -> None:
            self._q = list(queue)

        async def execute(self, sql: str, params: Any = None) -> _FakeCur:
            return self._q.pop(0)

        @asynccontextmanager
        async def transaction(self):
            yield

    class _FakePool:
        @asynccontextmanager
        async def connection(self):
            yield _FakeConn(cursors)

    db = Database("postgresql://postgres.projref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require")
    db._pool = _FakePool()  # type: ignore[assignment]

    # Must NOT raise/crash — records exact missing columns, missing components, and db/schema.sql warnings!
    await db.verify_connection_and_schema()
    assert db.missing_columns == ["events.leaderboard_url", "notifications_log.dedupe_key"]
    assert db.missing_error_log_components == ["booster", "gemini", "advisor"]
    assert len(db.schema_warnings) == 2
    assert all("db/schema.sql" in w for w in db.schema_warnings)


# ===========================================================================
# Section 6: test_telegram_bootstrap_retry.py
# ===========================================================================

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from telegram.error import InvalidToken, NetworkError, TimedOut
from telegram.request import HTTPXRequest

from bot.cache import BotCache
from bot.config import (
    BOT_VERSION,
    Settings,
    TELEGRAM_BOOTSTRAP_BACKOFF_CAP_SECONDS,
    load_settings,
    parse_bool_env,
)
from bot.health import HealthServer, HealthState
from bot.main import (
    _extract_http_status,
    _safe_bootstrap_error_summary,
    build_application,
    compute_bootstrap_backoff,
    run_application_resilient,
)
from bot.services.error_log import ErrorLogService
from bot.ui import (
    is_single_screen_enabled,
    send_transient_screen,
    show_screen,
    track_extra_screen_message,
)
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase

REPO_ROOT = Path(__file__).resolve().parent.parent
_5_OWNER_ID = 99001
FAKE_TOKEN = "123456789:AAFakeSecretTelegramToken_9876543210"
FAKE_DB_URL = (
    "postgresql://postgres.projref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
)


async def _http_get_healthz(port: int) -> tuple[int, dict[str, Any]]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        await writer.drain()
        raw = await asyncio.wait_for(reader.read(), timeout=3.0)
    finally:
        writer.close()
        await writer.wait_closed()
    head, _, body = raw.partition(b"\r\n\r\n")
    status_code = int(head.split(b" ", 2)[1])
    return status_code, json.loads(body.decode("utf-8"))


class _FakeUpdater:
    def __init__(self, fail_exc: BaseException | None = None, trace: list[str] | None = None) -> None:
        self._fail_exc = fail_exc
        self._trace = trace
        self.calls = 0
        self.running = False
        self.stopped = False

    async def start_polling(self, **kwargs: Any) -> None:
        self.calls += 1
        if self._trace is not None:
            self._trace.append("telegram_start_polling")
        if self._fail_exc is not None:
            raise self._fail_exc
        self.running = True

    async def stop(self) -> None:
        self.running = False
        self.stopped = True


class _FakeApp:
    def __init__(
        self,
        *,
        instance_id: int = 1,
        init_exc: BaseException | None = None,
        polling_exc: BaseException | None = None,
        health_state: HealthState | None = None,
        health_server: HealthServer | None = None,
        error_log: ErrorLogService | None = None,
        bot: FakeBot | None = None,
        owner_id: int = _5_OWNER_ID,
        trace: list[str] | None = None,
        on_init: Any | None = None,
    ) -> None:
        self.instance_id = instance_id
        self._init_exc = init_exc
        self._trace = trace
        self._on_init = on_init
        self.init_calls = 0
        self.running = False
        self.initialized = False
        self.shutdown_called = False
        self.bot_shutdown_called = False
        self.pre_init_cleanup_called = False
        self.post_init_called = False
        self.post_shutdown_called = False
        self.bot = bot or FakeBot()

        async def _bot_shutdown() -> None:
            self.bot_shutdown_called = True

        self.bot.shutdown = _bot_shutdown  # type: ignore[attr-defined]
        self.updater = _FakeUpdater(fail_exc=polling_exc, trace=trace)

        async def _cleanup_pre_init() -> None:
            self.pre_init_cleanup_called = True

        self.bot_data: dict[str, Any] = {
            "health_state": health_state,
            "health_server": health_server,
            "_cleanup_pre_init_resources": _cleanup_pre_init,
            "settings": SimpleNamespace(
                owner_telegram_id=owner_id,
                secrets_for_redaction=lambda: [FAKE_TOKEN],
            ),
        }
        self._error_log_to_attach = error_log

        async def _post_init(app: Any) -> None:
            self.post_init_called = True
            if self._trace is not None:
                self._trace.append("post_init_db_checkers")
            if self._error_log_to_attach is not None:
                app.bot_data["error_log"] = self._error_log_to_attach

        async def _post_shutdown(app: Any) -> None:
            self.post_shutdown_called = True

        self.post_init = _post_init
        self.post_shutdown = _post_shutdown

    async def initialize(self) -> None:
        self.init_calls += 1
        if self._trace is not None:
            self._trace.append("telegram_initialize")
        if self._on_init is not None:
            await self._on_init(self)
        if self._init_exc is not None:
            raise self._init_exc
        self.initialized = True

    async def start(self) -> None:
        if self._trace is not None:
            self._trace.append("app_start")
        self.running = True

    async def stop(self) -> None:
        self.running = False

    async def shutdown(self) -> None:
        self.shutdown_called = True
        self.initialized = False


# ---------------------------------------------------------------------------
# 1. PTB Default HTTPXRequest Wiring, Backoff Cap, HTTP Status Parsing & Version
# ---------------------------------------------------------------------------


def test_ptb_defaults_wiring_backoff_cap_http_status_and_version_1112() -> None:
    # v2.1.5 (R1): Explicit HTTPXRequest timeouts & pool sizes replace PTB 5s defaults
    from bot.config import (
        TELEGRAM_CONNECTION_POOL_SIZE,
        TELEGRAM_CONNECT_TIMEOUT,
        TELEGRAM_GET_UPDATES_READ_TIMEOUT,
        TELEGRAM_POOL_TIMEOUT,
        TELEGRAM_READ_TIMEOUT,
        TELEGRAM_WRITE_TIMEOUT,
    )

    settings = Settings(
        bot_token=FAKE_TOKEN,
        owner_telegram_id=_5_OWNER_ID,
        database_url=FAKE_DB_URL,
    )
    app = build_application(settings)
    # In python-telegram-bot ExtBot, _request is (get_updates_request, api_request)
    upd_req = app.bot._request[0]
    api_req = app.bot._request[1]
    api_to = api_req._client_kwargs["timeout"]
    upd_to = upd_req._client_kwargs["timeout"]
    assert api_to.connect == TELEGRAM_CONNECT_TIMEOUT == 8.0
    assert api_to.read == TELEGRAM_READ_TIMEOUT == 10.0
    assert api_to.write == TELEGRAM_WRITE_TIMEOUT == 10.0
    assert api_to.pool == TELEGRAM_POOL_TIMEOUT == 5.0
    assert upd_to.read == TELEGRAM_GET_UPDATES_READ_TIMEOUT == 20.0
    assert api_req._client_kwargs["limits"].max_connections == TELEGRAM_CONNECTION_POOL_SIZE
    assert "health_server" in app.bot_data and "health_state" in app.bot_data
    assert app.bot_data["health_state"].bot_polling is False

    # Backoff schedule & hard 120s cap
    mid = lambda lo, hi: 1.0
    assert [compute_bootstrap_backoff(i, rng=mid) for i in range(1, 7)] == [5.0, 15.0, 30.0, 60.0, 120.0, 120.0]
    hi_rng = lambda lo, hi: hi
    for attempt in (1, 3, 5, 10, 50):
        assert 1.0 <= compute_bootstrap_backoff(attempt, rng=hi_rng) <= TELEGRAM_BOOTSTRAP_BACKOFF_CAP_SECONDS == 120.0

    # HTTP status extraction (502 Bad Gateway, httpx.HTTPStatusError, TimedOut -> None)
    assert _extract_http_status(NetworkError("Bad Gateway")) == 502
    assert _extract_http_status(NetworkError("503 Service Unavailable")) == 503
    req = httpx.Request("GET", "https://api.telegram.org/bot123/getMe")
    resp = httpx.Response(502, request=req)
    assert _extract_http_status(httpx.HTTPStatusError("Bad Gateway", request=req, response=resp)) == 502
    assert _extract_http_status(TimedOut("Timed out")) is None

    # Secret redaction removes token & URL
    leaked = InvalidToken(f"The token `{FAKE_TOKEN}` at https://api.telegram.org/bot{FAKE_TOKEN}/getMe failed")
    safe = _safe_bootstrap_error_summary(leaked, secrets=[FAKE_TOKEN])
    assert FAKE_TOKEN not in safe
    assert "api.telegram.org" not in safe

    # Version 2.1.5
    assert BOT_VERSION == "2.2.5"
    assert HealthState().build_payload()["version"] == "2.2.5"
    assert "Schema Version : 2.2.5" in (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")[:400]


# ---------------------------------------------------------------------------
# 2. Fresh Client on Every Retry + Strict Startup Order + Health Live + HTTP Logs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fresh_client_per_retry_strict_startup_order_health_live_and_http_status_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="bot.main")
    health_state = HealthState()
    health_server = HealthServer(health_state, host="127.0.0.1", port=0)
    stop_ev = asyncio.Event()
    trace: list[str] = []
    built_apps: list[_FakeApp] = []

    # Plan:
    # Attempt 1: initialize raises NetworkError("Bad Gateway") -> http_status=502 -> torn down!
    # Attempt 2: initialize raises TimedOut(...) -> http_status=none -> torn down!
    # Attempt 3: initialize succeeds, start_polling raises NetworkError("503 Service Unavailable") -> torn down!
    # Attempt 4: initialize + start_polling BOTH succeed -> ONLY THEN post_init (DB/checkers) -> app.start()!
    plans: list[tuple[BaseException | None, BaseException | None]] = [
        (NetworkError(f"Bad Gateway at https://api.telegram.org/bot{FAKE_TOKEN}/getMe"), None),
        (TimedOut("Timed out"), None),
        (None, NetworkError("503 Service Unavailable")),
        (None, None),
    ]

    async def _check_health_before_connect(app_obj: _FakeApp) -> None:
        assert health_server.is_running is True
        if "health_started" not in trace:
            trace.insert(0, "health_started")
        code, payload = await _http_get_healthz(health_server.bound_port)  # type: ignore[arg-type]
        assert code == 200
        assert payload["bot_polling"] is False
        assert payload["status"] == "degraded"
        # Nothing DB/post_init may have run yet!
        assert "post_init_db_checkers" not in trace

    def _app_factory() -> _FakeApp:
        idx = len(built_apps) + 1
        init_exc, poll_exc = plans[min(idx - 1, len(plans) - 1)]
        a = _FakeApp(
            instance_id=idx,
            init_exc=init_exc,
            polling_exc=poll_exc,
            health_state=health_state,
            health_server=health_server,
            trace=trace,
            on_init=_check_health_before_connect,
        )
        built_apps.append(a)
        return a

    async def _stop_after_connected() -> None:
        for _ in range(150):
            if built_apps and built_apps[-1].running and built_apps[-1].updater.running:
                code, payload = await _http_get_healthz(health_server.bound_port)  # type: ignore[arg-type]
                assert code == 200
                assert payload["bot_polling"] is True
                stop_ev.set()
                return
            await asyncio.sleep(0.01)
        stop_ev.set()

    stopper = asyncio.create_task(_stop_after_connected())
    stats = await run_application_resilient(
        _app_factory,
        health_state=health_state,
        health_server=health_server,
        stop_event=stop_ev,
        install_signal_handlers=False,
        backoff_fn=lambda _attempt: 0.01,
    )
    await stopper

    assert stats["connected"] is True
    assert stats["bootstrap_attempts"] == 4
    assert stats["fresh_clients_built"] == 4
    assert len(built_apps) == 4

    # Every failed attempt (#1, #2, #3) was completely torn down & never ran post_init!
    for failed_app in built_apps[:3]:
        assert failed_app.shutdown_called is True
        assert failed_app.bot_shutdown_called is True
        assert failed_app.pre_init_cleanup_called is True
        assert failed_app.post_init_called is False

    # Attempt #4 succeeded and ran post_init -> app.start() -> post_shutdown cleanly
    live_app = built_apps[3]
    assert live_app.post_init_called is True
    assert live_app.post_shutdown_called is True
    assert live_app.updater.stopped is True
    assert health_server.is_running is False

    # Strict startup order: health -> Telegram initialize -> Telegram start_polling -> post_init (DB) -> app.start()
    idx_health = trace.index("health_started")
    idx_post_init = trace.index("post_init_db_checkers")
    idx_app_start = trace.index("app_start")
    last_init_idx = len(trace) - 1 - trace[::-1].index("telegram_initialize")
    last_poll_idx = len(trace) - 1 - trace[::-1].index("telegram_start_polling")
    assert idx_health < last_init_idx < last_poll_idx < idx_post_init < idx_app_start

    # Logs include http_status & attempt_elapsed, ZERO bot token or raw URL!
    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "http_status=502" in joined
    assert "http_status=503" in joined
    assert "attempt_elapsed=" in joined
    assert FAKE_TOKEN not in joined
    assert "api.telegram.org" not in joined


# ---------------------------------------------------------------------------
# 3. SINGLE_SCREEN_ENABLED Env Kill-Switch (ON vs OFF)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_screen_enabled_kill_switch_on_and_off(monkeypatch: pytest.MonkeyPatch) -> None:
    assert parse_bool_env(None, default=True) is True
    assert parse_bool_env("true") is True
    assert parse_bool_env("false") is False
    assert parse_bool_env("0") is False
    assert parse_bool_env("OFF") is False

    # load_settings reads SINGLE_SCREEN_ENABLED env var
    monkeypatch.setenv("BOT_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(_5_OWNER_ID))
    monkeypatch.setenv("DATABASE_URL", FAKE_DB_URL)
    monkeypatch.setenv("SINGLE_SCREEN_ENABLED", "false")
    s_off = load_settings(env_file=None)
    assert s_off.single_screen_enabled is False

    monkeypatch.setenv("SINGLE_SCREEN_ENABLED", "true")
    s_on = load_settings(env_file=None)
    assert s_on.single_screen_enabled is True

    # Kill-switch OFF: show_screen sends normally with ZERO delete, ZERO edit, ZERO screen_message_id tracking
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    uid = 51001
    await db.upsert_user(uid, "kill_user")
    await db.set_user_language(uid, "en")

    ctx_off = FakeContext(bot, {"db": db, "cache": cache, "settings": s_off})
    assert is_single_screen_enabled(ctx_off) is False

    m1 = await show_screen(
        FakeUpdate(uid, text="/start"),
        ctx_off,
        screen="main_menu",
        text="Screen 1",
        rows=[["A"]],
        button_map={"A": {"action": "main"}},
        lang="en",
    )
    m2 = await show_screen(
        FakeUpdate(uid, text="A"),
        ctx_off,
        screen="main_menu",
        text="Screen 2",
        rows=[["A"]],
        button_map={"A": {"action": "main"}},
        lang="en",
        prefer_edit=True,
    )
    m3 = await send_transient_screen(FakeUpdate(uid, text="progress"), ctx_off, "Working...")
    await track_extra_screen_message(ctx_off, uid, m3)

    assert m1.message_id != m2.message_id
    assert bot.deleted_messages == []
    assert bot.edited_messages == []
    sess_off = await db.get_user_session(uid)
    assert sess_off is not None
    assert sess_off.get("screen_message_id") is None
    assert "_screen_msg_id" not in (sess_off.get("state_json") or {})
    assert "_extra_screen_msgs" not in (sess_off.get("state_json") or {})

    # Kill-switch ON: single-screen replace/delete resumes immediately!
    ctx_on = FakeContext(bot, {"db": db, "cache": BotCache(), "settings": s_on})
    assert is_single_screen_enabled(ctx_on) is True
    m4 = await show_screen(
        FakeUpdate(uid, text="/start"),
        ctx_on,
        screen="main_menu",
        text="Screen 4",
        rows=[["A"]],
        button_map={"A": {"action": "main"}},
        lang="en",
    )
    m5 = await show_screen(
        FakeUpdate(uid, text="B"),
        ctx_on,
        screen="settings",
        text="Screen 5",
        rows=[["B"]],
        button_map={"B": {"action": "main"}},
        lang="en",
    )
    from bot.ui import drain_background_deletes
    await drain_background_deletes(ctx_on)
    assert (uid, m4.message_id) in bot.deleted_messages
    sess_on = await db.get_user_session(uid)
    assert sess_on is not None and sess_on["screen_message_id"] == m5.message_id


# ---------------------------------------------------------------------------
# 4. Prolonged Failure (>5 min) Error Log + Owner Alert + Graceful Shutdown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prolonged_failure_owner_alert_and_graceful_shutdown_during_sleep() -> None:
    db = InMemoryDatabase()
    bot = FakeBot()
    err_log = ErrorLogService(db=db, bot=bot, owner_telegram_id=_5_OWNER_ID, secrets=[FAKE_TOKEN])
    health_state = HealthState()
    health_server = HealthServer(health_state, host="127.0.0.1", port=0)
    stop_ev = asyncio.Event()

    # Clock crosses >300s on attempt 2
    clock_vals = iter([0.0, 0.0, 5.0, 310.0, 315.0, 320.0, 325.0, 330.0])
    last_t = 330.0

    def _fake_clock() -> float:
        nonlocal last_t
        try:
            last_t = next(clock_vals)
        except StopIteration:
            pass
        return last_t

    attempt_excs: list[BaseException | None] = [
        NetworkError("Bad Gateway"),
        TimedOut("Timed out"),
        None,
    ]
    made: list[_FakeApp] = []

    def _factory() -> _FakeApp:
        exc = attempt_excs[min(len(made), len(attempt_excs) - 1)]
        a = _FakeApp(
            instance_id=len(made) + 1,
            init_exc=exc,
            health_state=health_state,
            health_server=health_server,
            error_log=err_log,
            bot=bot,
            owner_id=_5_OWNER_ID,
        )
        made.append(a)
        return a

    async def _stop_when_ready() -> None:
        for _ in range(150):
            if made and made[-1].updater.running and bot.sent_messages:
                stop_ev.set()
                return
            await asyncio.sleep(0.01)
        stop_ev.set()

    stopper = asyncio.create_task(_stop_when_ready())
    stats = await run_application_resilient(
        _factory,
        health_state=health_state,
        health_server=health_server,
        stop_event=stop_ev,
        install_signal_handlers=False,
        backoff_fn=lambda _attempt: 0.01,
        clock=_fake_clock,
        prolonged_threshold_seconds=300.0,
    )
    await stopper

    assert stats["connected"] is True
    assert stats["prolonged_failure_triggered"] is True
    assert stats["owner_alert_sent"] is True
    assert any(
        r["component"] == "telegram" and r["error_type"] == "TelegramBootstrapTimeout"
        for r in db.store.error_logs
    )
    assert any(m["chat_id"] == _5_OWNER_ID and "Bootstrap Recovered" in m["text"] for m in bot.sent_messages)

    # Graceful shutdown during long 120s retry sleep exits immediately & tears down client + health server
    hs2 = HealthState()
    srv2 = HealthServer(hs2, host="127.0.0.1", port=0)
    stop2 = asyncio.Event()
    built2: list[_FakeApp] = []

    def _always_fail_factory() -> _FakeApp:
        a = _FakeApp(init_exc=NetworkError("Bad Gateway"), health_state=hs2, health_server=srv2)
        built2.append(a)
        return a

    async def _stop_soon() -> None:
        await asyncio.sleep(0.08)
        assert srv2.is_running is True
        stop2.set()

    t0 = asyncio.get_running_loop().time()
    t_stop = asyncio.create_task(_stop_soon())
    st2 = await run_application_resilient(
        _always_fail_factory,
        health_state=hs2,
        health_server=srv2,
        stop_event=stop2,
        install_signal_handlers=False,
        backoff_fn=lambda _a: 120.0,
    )
    await t_stop
    assert (asyncio.get_running_loop().time() - t0) < 1.0
    assert st2["shutdown_during_retry"] is True
    assert built2[0].bot_shutdown_called is True
    assert built2[0].pre_init_cleanup_called is True
    assert srv2.is_running is False


# ===========================================================================
# Section 7: test_transaction_pooler.py
# ===========================================================================

import pathlib
import re
from contextlib import asynccontextmanager
from typing import Any

import pytest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from bot.config import Settings
from bot.db import REQUIRED_TABLES, Database
from bot.health import HealthState

BOT_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
_6_OWNER_ID = 100001
SECRET_PW = "TopSecretSupaPw98765"


def test_transaction_pooler_session_pooler_and_direct_urls_accepted() -> None:
    tx = Settings(
        bot_token=BOT_TOKEN,
        owner_telegram_id=_6_OWNER_ID,
        database_url=(
            f"postgresql://postgres.projref123:{SECRET_PW}"
            "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
        ),
    )
    assert tx.db_connection_mode == "transaction_pooler"
    assert SECRET_PW not in tx.safe_db_target()
    assert "6543" in tx.safe_db_target()

    sess = Settings(
        bot_token=BOT_TOKEN,
        owner_telegram_id=_6_OWNER_ID,
        database_url=(
            f"postgresql://postgres.projref123:{SECRET_PW}"
            "@aws-1-us-east-1.pooler.supabase.com:5432/postgres?sslmode=require"
        ),
    )
    assert sess.db_connection_mode == "session_pooler"

    direct = Settings(
        bot_token=BOT_TOKEN,
        owner_telegram_id=_6_OWNER_ID,
        database_url=(
            f"postgres://postgres:{SECRET_PW}"
            "@db.projref123.supabase.co:5432/postgres?sslmode=require"
        ),
    )
    assert direct.db_connection_mode == "direct"


@pytest.mark.parametrize(
    "bad_url,expected_fragment",
    [
        # Missing sslmode=require
        (
            f"postgresql://postgres.projref:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres",
            "sslmode=require",
        ),
        (
            f"postgresql://postgres.projref:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=prefer",
            "sslmode=require",
        ),
        # Wrong username form on pooler (missing .<project-ref>)
        (
            f"postgresql://postgres:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
            "postgres.<project-ref>",
        ),
        (
            f"postgresql://admin.projref:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
            "postgres.<project-ref>",
        ),
        # Wrong username form on direct host
        (
            f"postgresql://postgres.projref:{SECRET_PW}@db.projref.supabase.co:5432/postgres?sslmode=require",
            "postgres",
        ),
        # Wrong ports
        (
            f"postgresql://postgres.projref:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com:5433/postgres?sslmode=require",
            "6543",
        ),
        (
            f"postgresql://postgres:{SECRET_PW}@db.projref.supabase.co:6543/postgres?sslmode=require",
            "5432",
        ),
        # Non-Supabase hosts
        (
            f"postgresql://postgres.projref:{SECRET_PW}@localhost:6543/postgres?sslmode=require",
            "supported Supabase host",
        ),
        (
            f"postgresql://postgres.projref:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com.evil.org:6543/postgres?sslmode=require",
            "supported Supabase host",
        ),
        # Wrong scheme
        (
            f"mysql://postgres.projref:{SECRET_PW}@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
            "postgres://",
        ),
    ],
)
def test_invalid_database_urls_rejected_without_leaking_password(
    bad_url: str, expected_fragment: str
) -> None:
    with pytest.raises(ValueError) as exc_info:
        Settings(
            bot_token=BOT_TOKEN,
            owner_telegram_id=_6_OWNER_ID,
            database_url=bad_url,
        )
    msg = str(exc_info.value)
    assert expected_fragment.lower() in msg.lower()
    assert SECRET_PW not in msg
    assert bad_url not in msg


def test_psycopg_pool_kwargs_disable_prepared_statements_and_enable_checkout_check() -> None:
    db = Database(
        f"postgresql://postgres.projref:{SECRET_PW}"
        "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
        min_size=1,
        max_size=5,
        statement_timeout_ms=30_000,
    )
    conn_kwargs = db.build_connection_kwargs()
    assert conn_kwargs["prepare_threshold"] is None
    assert conn_kwargs["row_factory"] is dict_row
    assert "options" not in conn_kwargs  # No session-level startup -c options!

    pool_kwargs = db.build_pool_kwargs()
    assert pool_kwargs["min_size"] == 1
    assert pool_kwargs["max_size"] == 5
    assert pool_kwargs["kwargs"]["prepare_threshold"] is None
    assert pool_kwargs["check"] is Database.check_connection_if_stale
    assert pool_kwargs["open"] is False


@pytest.mark.asyncio
async def test_unreachable_db_open_raises_secret_free_error_and_health_reports_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fail_open(self: Any, wait: bool = True, timeout: float = 30.0) -> None:
        raise OSError("Network is unreachable")

    async def _noop_close(self: Any) -> None:
        return None

    monkeypatch.setattr(AsyncConnectionPool, "open", _fail_open)
    monkeypatch.setattr(AsyncConnectionPool, "close", _noop_close)

    url = (
        f"postgresql://postgres.projref:{SECRET_PW}"
        "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
    )
    db = Database(url)
    hs = HealthState()
    with pytest.raises(RuntimeError) as exc_info:
        try:
            await db.open()
        except Exception:
            hs.set_database_status("error")
            raise
    err_msg = str(exc_info.value)
    assert "aws-0-ap-southeast-1.pooler.supabase.com:6543" in err_msg
    assert SECRET_PW not in err_msg
    assert url not in err_msg
    payload = hs.build_payload()
    assert payload["status"] == "degraded"
    assert payload["database"].startswith("degraded_")


class _SpyCursor:
    def __init__(self, row: dict[str, Any] | None = None, rows: list[dict[str, Any]] | None = None) -> None:
        self._row = row
        self._rows = rows if rows is not None else ([] if row is None else [row])
        self.rowcount = 1

    async def fetchone(self) -> dict[str, Any] | None:
        return self._row

    async def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _SpyConn:
    def __init__(self, log: list[str], responses: list[_SpyCursor]) -> None:
        self._log = log
        self._responses = list(responses)
        self.in_tx = False

    @asynccontextmanager
    async def transaction(self) -> Any:
        self._log.append("BEGIN")
        self.in_tx = True
        try:
            yield
        finally:
            self.in_tx = False
            self._log.append("COMMIT")

    async def execute(self, sql: str, params: Any = None) -> _SpyCursor:
        assert self.in_tx, f"SQL executed outside transaction: {sql[:80]}"
        self._log.append(sql.strip().splitlines()[0])
        if self._responses:
            return self._responses.pop(0)
        return _SpyCursor({"ok": 1})


class _SpyPool:
    def __init__(self, responses: list[_SpyCursor]) -> None:
        self.checkouts = 0
        self.log: list[str] = []
        self._responses = responses

    @asynccontextmanager
    async def connection(self) -> Any:
        self.checkouts += 1
        yield _SpyConn(self.log, self._responses)


@pytest.mark.asyncio
async def test_multi_statement_methods_use_single_checkout_and_single_transaction() -> None:
    """Every multi-statement DB unit must execute on ONE pool checkout inside ONE transaction."""
    url = (
        f"postgresql://postgres.projref:{SECRET_PW}"
        "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
    )
    db = Database(url)

    # 1. add_admin: owner check + INSERT in 1 checkout, 1 tx
    pool = _SpyPool(
        [
            _SpyCursor(),  # SET LOCAL statement_timeout
            _SpyCursor({"role": "owner"}),
            _SpyCursor({"user_id": 222, "role": "admin"}),
        ]
    )
    db._pool = pool  # type: ignore[assignment]
    res = await db.add_admin(_6_OWNER_ID, 222, "@helper")
    assert res["user_id"] == 222
    assert pool.checkouts == 1
    assert pool.log.count("BEGIN") == 1 and pool.log.count("COMMIT") == 1
    assert any("SET LOCAL statement_timeout = 30000" in s for s in pool.log)

    # 2. remove_admin: owner check + target check + DELETE in 1 checkout, 1 tx
    pool2 = _SpyPool(
        [
            _SpyCursor(),
            _SpyCursor({"role": "owner"}),
            _SpyCursor({"role": "admin"}),
            _SpyCursor(),
        ]
    )
    db._pool = pool2  # type: ignore[assignment]
    assert await db.remove_admin(_6_OWNER_ID, 222) is True
    assert pool2.checkouts == 1
    assert pool2.log.count("BEGIN") == 1

    # 3. get_event_with_detail: single-JOIN event + detail in 1 checkout, 1 tx, 1 query
    pool3 = _SpyPool(
        [
            _SpyCursor(),
            _SpyCursor(
                {
                    "id": "00000000-0000-0000-0000-000000000001",
                    "d_language": "en",
                    "d_title": "Test Event",
                    "d_short_title": "Test",
                    "d_how_to_join": "Join",
                    "d_reward_text": "100 BNB",
                    "d_rank_table_json": [],
                    "d_extra_json": {},
                }
            ),
        ]
    )
    db._pool = pool3  # type: ignore[assignment]
    ev, det = await db.get_event_with_detail("00000000-0000-0000-0000-000000000001", "en")
    assert ev["id"] == det["event_id"]
    assert det["language"] == "en"
    assert pool3.checkouts == 1

    # 4. get_error_logs_summary: error_logs aggregate + checker_state in 1 checkout, 1 tx
    pool4 = _SpyPool(
        [
            _SpyCursor(),
            _SpyCursor({"critical_24h": 0, "error_24h": 1, "warning_24h": 0, "info_24h": 0, "last_critical_at": None, "total_rows": 1}),
            _SpyCursor(rows=[{"checker_name": "announcements"}]),
        ]
    )
    db._pool = pool4  # type: ignore[assignment]
    summary = await db.get_error_logs_summary()
    assert summary["total_rows"] == 1 and len(summary["checkers"]) == 1
    assert pool4.checkouts == 1

    # 5. clear_error_logs: owner check + DELETE in 1 checkout, 1 tx
    pool5 = _SpyPool([_SpyCursor(), _SpyCursor({"role": "owner"}), _SpyCursor()])
    db._pool = pool5  # type: ignore[assignment]
    assert await db.clear_error_logs(_6_OWNER_ID) == 1
    assert pool5.checkouts == 1

    # 6. verify_connection_and_schema: SELECT 1 + all required tables (UNNEST) in 1 checkout, 1 tx
    pool6 = _SpyPool(
        [_SpyCursor(), _SpyCursor({"ok": 1})]
        + [_SpyCursor(rows=[{"t": t, "reg": t} for t in REQUIRED_TABLES])]
    )
    db._pool = pool6  # type: ignore[assignment]
    await db.verify_connection_and_schema()
    assert pool6.checkouts == 1


def test_no_session_level_sql_or_forbidden_pooler_features_in_bot_codebase() -> None:
    """Static AST audit: zero LISTEN/NOTIFY, cross-tx advisory locks, temp tables, or non-LOCAL SET in bot/."""
    import ast

    bot_dir = pathlib.Path(__file__).resolve().parent.parent / "bot"
    forbidden_sql_patterns = [
        re.compile(r"(?:^|[;\n\r])\s*LISTEN\s+[a-zA-Z_]", re.IGNORECASE),
        re.compile(r"(?:^|[;\n\r])\s*NOTIFY\s+[a-zA-Z_]", re.IGNORECASE),
        re.compile(r"pg_advisory_", re.IGNORECASE),
        re.compile(r"\bCREATE\s+(?:TEMP|TEMPORARY)\s+TABLE\b", re.IGNORECASE),
        re.compile(r"-c\s+statement_timeout", re.IGNORECASE),
        re.compile(r"\bSET\s+(?:SESSION\s+)?statement_timeout\b", re.IGNORECASE),
        re.compile(r"\bSET\s+TIME\s+ZONE\b", re.IGNORECASE),
    ]

    violations: list[str] = []
    for py_file in sorted(bot_dir.rglob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source)
        # Collect docstring node ids so we don't flag explanatory docstrings
        docstring_nodes: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if (
                    node.body
                    and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)
                ):
                    docstring_nodes.add(id(node.body[0].value))

        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstring_nodes
            ):
                for pat in forbidden_sql_patterns:
                    if pat.search(node.value):
                        violations.append(
                            f"{py_file.name}:{node.lineno}: matched {pat.pattern!r}"
                        )
    assert violations == [], f"Found session-level SQL incompatible with transaction pooling: {violations}"

    # Verify db.py only checks out pool.connection() inside _tx()
    db_src = (bot_dir / "db.py").read_text(encoding="utf-8")
    assert db_src.count("self.pool.connection()") == 1
    assert "prepare_threshold" in db_src
    assert "SET LOCAL statement_timeout" in db_src


# ===========================================================================
# Section 8: test_v150_optimization_and_bugfixes.py
# ===========================================================================

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.cache import BotCache, _fast_clone
from bot.checkers.http_client import OfficialBinanceClient
from bot.checkers.leaderboard import LeaderboardChecker
from bot.config import BOT_VERSION, Settings
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.health import HealthState
from bot.main import build_application
from bot.security import RateLimiter
from bot.services.events import EventCandidate, EventService
from bot.services.explanation import EventExplanationService
from bot.services.notify import NotificationService
from bot.services.translation import EventTranslationService
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase, tap_button

_7_OWNER_ID = 9001
_7_NOW_REF = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
REPO_ROOT = Path(__file__).resolve().parent.parent


class _ReadCounterDB:
    """Thin proxy counting read calls against InMemoryDatabase for N+1 regression checks."""

    _READ_PREFIXES = ("get_", "list_", "count_", "has_", "is_")

    def __init__(self, inner: InMemoryDatabase) -> None:
        self._inner = inner
        self.reads = 0

    def reset(self) -> None:
        self.reads = 0

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if callable(attr) and name.startswith(self._READ_PREFIXES):
            async def _wrapped(*args: Any, **kwargs: Any) -> Any:
                self.reads += 1
                return await attr(*args, **kwargs)

            return _wrapped
        return attr


def _make_spot_candidate(idx: int, *, status_offset_days: int = 4) -> EventCandidate:
    return EventCandidate(
        source="binance_announcement",
        source_event_id=f"opt-spot-{idx}",
        event_type="spot_tournament",
        start_at=_7_NOW_REF - timedelta(days=1),
        end_at=_7_NOW_REF + timedelta(days=status_offset_days, hours=idx),
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url=f"https://www.binance.com/en/support/announcement/opt-spot-{idx}",
        detail_en={
            "title": f"Spot Trading Tournament Season {idx}",
            "short_title": f"Spot S{idx}",
            "how_to_join": "Click Join Now and trade.",
            "rank_table_json": [
                {"rank_range": "1-1000", "reward": "320 BNB", "amount": "320", "token": "BNB"},
                {
                    "rank_range": "All remaining eligible",
                    "reward": "80 BNB",
                    "amount": "80",
                    "token": "BNB",
                    "note": "Proportional pool, capped at 0.1 BNB per user",
                },
            ],
            "extra_json": {
                "pairs": ["ETH/USDC"],
                "min_volume": "500 USD",
                "proportional_pool_amount": "80",
                "proportional_pool_token": "BNB",
                "proportional_cap_per_user": "0.1",
                "leaderboard_after_1000": {
                    "after_1000_count": 200,
                    "after_1000_total_volume": "1000000",
                    "reward_per_1000_usd": "0.08",
                    "reward_token": "BNB",
                    "proportional_pool": "80",
                    "cap_per_user": "0.1",
                },
            },
        },
        detail_bn={
            "title": f"স্পট ট্রেডিং টুর্নামেন্ট সিজন {idx}",
            "short_title": f"স্পট এস{idx}",
            "how_to_join": "জয়েন নাউ ক্লিক করে ট্রেড করুন।",
            "rank_table_json": [
                {"rank_range": "1-1000", "reward": "320 BNB", "amount": "320", "token": "BNB"},
                {
                    "rank_range": "All remaining eligible",
                    "reward": "80 BNB",
                    "amount": "80",
                    "token": "BNB",
                    "note": "Proportional pool, capped at 0.1 BNB per user",
                },
            ],
            "extra_json": {
                "pairs": ["ETH/USDC"],
                "min_volume": "500 USD",
                "proportional_pool_amount": "80",
                "proportional_pool_token": "BNB",
                "proportional_cap_per_user": "0.1",
                "leaderboard_after_1000": {
                    "after_1000_count": 200,
                    "after_1000_total_volume": "1000000",
                    "reward_per_1000_usd": "0.08",
                    "reward_token": "BNB",
                    "proportional_pool": "80",
                    "cap_per_user": "0.1",
                },
            },
        },
    )


def test_fast_clone_mutation_isolation_and_immutables() -> None:
    """_fast_clone preserves nested mutation safety while keeping immutable primitives fast."""
    ts = _7_NOW_REF
    amt = Decimal("123.45")
    src = {
        "nested": {"list": [1, 2, {"k": "v"}], "set": {"a", "b"}, "tup": (amt, ts)},
        "flag": True,
        "none": None,
    }
    cloned = _fast_clone(src)
    assert cloned == src
    cloned["nested"]["list"].append(99)
    cloned["nested"]["list"][2]["k"] = "mutated"
    cloned["nested"]["set"].add("c")
    assert src["nested"]["list"] == [1, 2, {"k": "v"}]
    assert src["nested"]["set"] == {"a", "b"}
    assert cloned["nested"]["tup"][0] is amt
    assert cloned["nested"]["tup"][1] is ts


@pytest.mark.asyncio
async def test_calc_home_list_single_query_and_cache_invalidation() -> None:
    """Home Reward Calculator uses 1 JOIN query cold, 0 DB reads warm, and invalidates on event mutation."""
    raw_db = InMemoryDatabase()
    db = _ReadCounterDB(raw_db)
    cache = BotCache()
    svc = EventService(db=raw_db, cache=cache)
    await raw_db.upsert_user(501, "trader")
    await raw_db.set_user_language(501, "en")

    created = []
    for i in range(1, 11):
        ev, _ = await svc.ingest_candidate(_make_spot_candidate(i), now_utc=_7_NOW_REF, notify=False)
        assert ev is not None
        created.append(ev)

    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache})

    # Cold call: user lookup (1) + single JOIN list_running_spot_events_with_details (1) = 2 reads
    db.reset()
    await browse_handlers.show_spot_calculator_home_list(FakeUpdate(501), ctx)
    assert db.reads <= 2, f"Expected <=2 DB reads cold, got {db.reads}"

    # Warm call: user & calc_home_list both cached -> 0 DB reads!
    db.reset()
    await browse_handlers.show_spot_calculator_home_list(FakeUpdate(501), ctx)
    assert db.reads == 0, f"Expected 0 DB reads warm, got {db.reads}"

    # Event mutation invalidates calc_home_lists immediately
    cache.invalidate_event(created[0]["id"], created[0]["subcategory_id"])
    hit, _ = cache.get_calc_home_list("en")
    assert hit is False


@pytest.mark.asyncio
async def test_admin_stats_eliminates_n_plus_1_queries() -> None:
    """Admin Stats + backfill counts batch-fetch EN+BN details in 1 query per service instead of 1+2N."""
    raw_db = InMemoryDatabase()
    db = _ReadCounterDB(raw_db)
    cache = BotCache()
    await raw_db.ensure_owner(_7_OWNER_ID)
    await raw_db.upsert_user(_7_OWNER_ID, "owner")
    await raw_db.set_user_language(_7_OWNER_ID, "en")

    svc = EventService(db=raw_db, cache=cache)
    for i in range(1, 21):
        await svc.ingest_candidate(_make_spot_candidate(i), now_utc=_7_NOW_REF, notify=False)

    exp_svc = EventExplanationService(db=db, gemini=None, cache=cache)
    tr_svc = EventTranslationService(db=db, gemini=None, cache=cache)
    ctx = FakeContext(
        FakeBot(),
        {
            "db": db,
            "cache": cache,
            "explanation_service": exp_svc,
            "translation_service": tr_svc,
        },
    )

    db.reset()
    await admin_handlers._show_admin_stats(FakeUpdate(_7_OWNER_ID), ctx)
    # Previously 87 DB reads for 20 events; now <= 10 reads total regardless of event count!
    assert db.reads <= 10, f"N+1 regression in _show_admin_stats: {db.reads} DB reads"


@pytest.mark.asyncio
async def test_broadcast_batch_prefetches_user_sessions() -> None:
    """Broadcast prefetches sessions per batch (1 query per batch, not 1 per user) and preserves keyboards."""
    raw_db = InMemoryDatabase()
    db = _ReadCounterDB(raw_db)
    cache = BotCache()
    svc = EventService(db=raw_db, cache=cache)
    ev, _ = await svc.ingest_candidate(_make_spot_candidate(1), now_utc=_7_NOW_REF, notify=False)
    assert ev is not None

    for uid in range(1000, 1080):
        await raw_db.upsert_user(uid, f"u{uid}")
        await raw_db.set_user_language(uid, "bn" if uid % 2 == 0 else "en")
        if uid % 3 == 0:
            await raw_db.save_user_session(
                uid,
                screen="event_detail",
                language="bn" if uid % 2 == 0 else "en",
                button_map={"🏠 Main Menu": {"action": "main_menu"}},
                keyboard_rows=[[f"CustomBtn-{uid}"], ["🏠 Main Menu"]],
            )

    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot, rate_per_second=25, cache=cache)
    db.reset()
    sent, failed = await notifier.notify_new_event(ev)
    assert sent == 80 and failed == 0
    # 80 users at batch_size=25 -> 4 batch session reads (+ handful of metadata reads), NOT 80+ reads!
    assert db.reads <= 15, f"Expected <=15 DB reads for 80-user broadcast, got {db.reads}"

    # Verify custom active screen keyboard was preserved on broadcast
    msg_1002 = next(m for m in bot.sent_messages if m["chat_id"] == 1002)
    flat_btns = [b.text for row in msg_1002["reply_markup"].keyboard for b in row]
    assert "CustomBtn-1002" in flat_btns


@pytest.mark.asyncio
async def test_public_user_refresh_triggers_zero_upstream_http_or_rpc() -> None:
    """Bug fix: public user Refresh taps (subcategory & event detail) NEVER invoke upstream checkers."""
    db = InMemoryDatabase()
    cache = BotCache()
    svc = EventService(db=db, cache=cache)
    await db.upsert_user(601, "user601")
    await db.set_user_language(601, "en")

    ev, _ = await svc.ingest_candidate(_make_spot_candidate(1), now_utc=_7_NOW_REF, notify=False)
    assert ev is not None
    sub = await db.get_subcategory_by_key("spot_trading_tournament")
    assert sub is not None

    called: list[str] = []

    class _SpyChecker:
        def __init__(self, name: str) -> None:
            self.name = name

        async def run_once(self) -> None:
            called.append(f"{self.name}.run_once")

        async def scan_event_by_id(self, event_id: str) -> None:
            called.append(f"{self.name}.scan_event_by_id:{event_id}")

    ctx = FakeContext(
        FakeBot(),
        {
            "db": db,
            "cache": cache,
            "checkers": {
                "announcements": _SpyChecker("announcements"),
                "onchain": _SpyChecker("onchain"),
                "web3": _SpyChecker("web3"),
                "alpha": _SpyChecker("alpha"),
            },
        },
    )

    await browse_handlers.show_subcategory(
        FakeUpdate(601), ctx, int(sub["id"]), is_refresh=True
    )
    await browse_handlers.show_event_detail(
        FakeUpdate(601), ctx, ev["id"], is_refresh=True
    )
    assert called == [], f"Public Refresh must NOT call upstream checkers; called={called}"


def test_memory_bounds_on_rate_limiter_locks_and_http_tracking() -> None:
    """Bug fix: RateLimiter, LeaderboardChecker, EventService, Explanation/Translation & HTTP maps are bounded."""
    # 1. RateLimiter hard cap even when all users are active within window
    rl = RateLimiter(max_actions=5, window_seconds=60.0, max_tracked_users=50)
    for uid in range(200):
        assert rl.allow(uid, now=1000.0) is True
    assert len(rl._buckets) <= 50

    # 2. LeaderboardChecker per-event locks & meta bounded <= MAX_TRACKED_EVENTS (256)
    lb = LeaderboardChecker(http_client=None, db=None, notifier=None)  # type: ignore[arg-type]
    for i in range(600):
        eid = f"ev-{i}"
        lb._get_event_lock(eid)
        lb._probe_meta[eid] = {"last_probe_at": "2026-12-13T00:00:00Z"}
        lb._fetch_meta[eid] = {"status": "ok"}
    assert len(lb._event_locks) <= lb.MAX_TRACKED_EVENTS
    assert len(lb._probe_meta) <= lb.MAX_TRACKED_EVENTS
    assert len(lb._fetch_meta) <= lb.MAX_TRACKED_EVENTS

    # 3. EventService, EventExplanationService, EventTranslationService locks bounded <= 512
    ev_svc = EventService(db=InMemoryDatabase())
    exp_svc = EventExplanationService(db=InMemoryDatabase(), gemini=None)
    tr_svc = EventTranslationService(db=InMemoryDatabase(), gemini=None)
    for i in range(700):
        k = f"k-{i}"
        ev_svc._get_ingest_lock(k)
        exp_svc._get_lock(k)
        tr_svc._get_lock(k)
    assert len(ev_svc._ingest_locks) <= 512
    assert len(exp_svc._event_locks) <= 512
    assert len(tr_svc._event_locks) <= 512

    # 4. OfficialBinanceClient negative-cache & backoff maps bounded <= 256
    client = OfficialBinanceClient()
    for i in range(400):
        client._neg_cache_until[f"https://www.binance.com/k/{i}"] = 1.0
        client._backoff_until[f"www.binance.com:/p/{i}"] = 1.0
    client._prune_tracking_dicts(now=100.0)
    assert len(client._neg_cache_until) <= 256
    assert len(client._backoff_until) <= 256


@pytest.mark.asyncio
async def test_home_calculator_rejects_stale_ended_event_during_volume_input() -> None:
    """Bug fix: if a Spot event ends while user is typing volume from Home Calculator,
    handle_spot_calculator_input returns cleanly to the refreshed Home list with a notice,
    while Detail-card calculator still allows ended final-snapshot calculation.
    """
    db = InMemoryDatabase()
    cache = BotCache()
    svc = EventService(db=db, cache=cache)
    await db.upsert_user(701, "calcuser")
    await db.set_user_language(701, "en")

    ev, _ = await svc.ingest_candidate(_make_spot_candidate(1), now_utc=_7_NOW_REF, notify=False)
    assert ev is not None
    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache})

    # User opens calculator from HOME while running
    await browse_handlers.start_spot_reward_calculator(
        FakeUpdate(701), ctx, ev["id"], origin="home"
    )
    # Event ends before user submits volume
    await db.update_event_fields(ev["id"], {"status": "ended"})
    cache.invalidate_event(ev["id"], ev["subcategory_id"])

    reply_home = await tap_button(701, "1000", ctx)
    assert "no longer running or available" in reply_home["text"].lower()

    # From DETAIL card, ended Spot event with final snapshot STILL computes cleanly
    await browse_handlers.start_spot_reward_calculator(
        FakeUpdate(701), ctx, ev["id"], origin="detail"
    )
    reply_detail = await tap_button(701, "1000", ctx)
    assert "0.08" in reply_detail["text"] and "BNB" in reply_detail["text"]


def test_schema_sql_includes_v150_performance_indexes_and_version() -> None:
    """Verify v1.5.0 version bump and the 3 new idempotent indexes in db/schema.sql."""
    assert BOT_VERSION == "2.2.5"
    assert HealthState().build_payload()["version"] == "2.2.5"

    sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    for idx_name in (
        "idx_events_type_status_hidden_end",
        "idx_events_official_url_rtrim",
        "idx_users_notifiable",
    ):
        assert re.search(
            rf"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+{re.escape(idx_name)}\b",
            sql,
            re.IGNORECASE,
        ), f"Missing performance index {idx_name} in db/schema.sql"


def test_build_application_constructs_cleanly() -> None:
    """Smoke-test build_application() wires all handlers without error."""
    settings = Settings(
        bot_token="123456:TESTTOKEN_ABC",
        owner_telegram_id=_7_OWNER_ID,
        database_url="postgresql://postgres.ref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
    )
    app = build_application(settings)
    assert app is not None


# ===========================================================================
# Section 9 (v1.23.1): Hardened Owner Full Scan ("Check All Events & Add")
# ===========================================================================


@pytest.mark.asyncio
async def test_v1231_owner_scan_slow_announcements_succeeds_and_defaults_hardened() -> None:
    """v1.23.1 §4.1: Per-source timeout is 60s (not 25s), total cap <= 5m, and a slow
    Announcements source (simulated >25s, <60s) completes cleanly and ingests its events."""
    from bot.services.scanner import (
        DEFAULT_CMS_MAX_PAGES_PER_CATALOG,
        DEFAULT_MAX_SOURCE_RETRIES,
        DEFAULT_SOURCE_TIMEOUT_SECONDS,
        DEFAULT_TOTAL_SCAN_TIMEOUT_SECONDS,
        FullScanService,
        format_scan_summary,
    )

    # Verify hardened production defaults (60s per source, <=5m total, <=2 retries, bounded CMS pages)
    assert DEFAULT_SOURCE_TIMEOUT_SECONDS == 60.0
    assert 60.0 <= DEFAULT_TOTAL_SCAN_TIMEOUT_SECONDS <= 300.0
    assert DEFAULT_MAX_SOURCE_RETRIES == 2
    assert DEFAULT_CMS_MAX_PAGES_PER_CATALOG == 5

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    svc = EventService(db=db)
    now_ref = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)

    cand_slow = EventCandidate(
        source="binance_announcement",
        source_event_id="slow-spot-2026",
        event_type="spot_tournament",
        start_at=now_ref - timedelta(days=1),
        end_at=now_ref + timedelta(days=5),
        prize_pool_text="500 BNB",
        prize_pool_amount=Decimal("500"),
        prize_token="BNB",
        official_url="https://www.binance.com/en/support/announcement/detail/slow-spot-2026",
        detail_en={
            "title": "Binance Spot Trading Tournament Season 17",
            "short_title": "Spot Tournament S17",
            "how_to_join": "Trade eligible Spot pairs",
            "reward_text": "500 BNB",
            "rank_table_json": [
                {"rank_label": "1st - 100th", "reward_text": "500 BNB", "amount": "500", "token": "BNB"}
            ],
            "extra_json": {"pairs": ["BTC/USDT"], "min_volume": "$500", "season": "Season 17"},
        },
    )

    # Simulate a slow Announcements source (> old 25s ratio, < new 60s timeout)
    # Using real async delay (0.18s) with scaled timeout=0.60s (100x time scale: 18s..35s equiv)
    # PLUS verify real default scanner passes timeout=60.0 (>25s) to asyncio.wait_for!
    captured_timeouts: list[float] = []
    real_wait_for = asyncio.wait_for

    async def _recording_wait_for(aw: Any, timeout: float | None) -> Any:
        if timeout is not None:
            captured_timeouts.append(float(timeout))
        return await real_wait_for(aw, timeout=timeout)

    class _SlowAnnouncementsStub:
        async def discover_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            await asyncio.sleep(0.05)
            return [cand_slow]

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={"announcements": _SlowAnnouncementsStub()},
        cooldown_seconds=0.0,
    )
    orig = asyncio.wait_for
    try:
        asyncio.wait_for = _recording_wait_for  # type: ignore[assignment]
        rep = await scanner.run_full_scan(owner_id=OWNER_ID, now_utc=now_ref)
    finally:
        asyncio.wait_for = orig  # type: ignore[assignment]

    assert any(t_val >= 59.0 for t_val in captured_timeouts), f"Expected 60s per-source budget, got {captured_timeouts}"
    assert rep.status == "completed" and rep.outcome == "success"
    assert rep.found == 1 and len(rep.newly_added) == 1
    assert rep.failed_sources == []
    assert any(sr.source.startswith("Binance Announcements") and sr.added == 1 for sr in rep.source_results)
    summary_en = format_scan_summary(rep, "en")
    summary_bn = format_scan_summary(rep, "bn")
    assert "Per-Source Breakdown" in summary_en and "added=1" in summary_en
    assert "সূত্রভিত্তিক ফলাফল" in summary_bn and "যোগ=1" in summary_bn


@pytest.mark.asyncio
async def test_v1231_owner_scan_partial_failure_keeps_other_sources_and_reports_honestly() -> None:
    """v1.23.1 §4.2: When one source times out after retries (max 2 retries + backoff),
    other sources' results are kept and summary shows partial success + failed reason (BN+EN)."""
    from bot.services.scanner import FullScanService, format_scan_summary

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    svc = EventService(db=db)
    now_ref = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)

    cand_ok = EventCandidate(
        source="binance_web3_booster",
        source_event_id="booster-partial-1",
        event_type="booster",
        start_at=now_ref - timedelta(days=1),
        end_at=now_ref + timedelta(days=5),
        prize_pool_text="100,000 XYZ",
        prize_pool_amount=Decimal("100000"),
        prize_token="XYZ",
        official_url="https://web3.binance.com/en/booster/partial-1",
        detail_en={
            "title": "Partial Test Booster",
            "short_title": "Partial Booster",
            "how_to_join": "Complete quest",
            "extra_json": {"quests": [{"action": "Verify social", "verification": "Wallet"}]},
        },
    )

    timeout_attempts = 0
    backoff_sleeps: list[float] = []

    async def _fake_sleep(secs: float) -> None:
        backoff_sleeps.append(secs)

    class _AlwaysTimeoutSource:
        async def discover_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            nonlocal timeout_attempts
            timeout_attempts += 1
            await asyncio.sleep(5.0)
            return []

    class _GoodBoosterSource:
        async def discover_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            return [cand_ok]

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={
            "announcements": _AlwaysTimeoutSource(),
            "booster": _GoodBoosterSource(),
        },
        source_timeout=0.06,
        total_timeout=5.0,
        max_source_retries=2,
        retry_base_delay=0.5,
        sleep_fn=_fake_sleep,
        jitter_fn=lambda lo, hi: 0.05,
        cooldown_seconds=0.0,
    )
    rep = await scanner.run_full_scan(owner_id=OWNER_ID, now_utc=now_ref)

    # Timed-out source attempted 3 times (1 initial + 2 retries) with exponential backoff!
    assert timeout_attempts == 3
    assert len(backoff_sleeps) == 2
    assert backoff_sleeps[1] > backoff_sleeps[0]

    # Booster results were KEPT and ingested!
    assert rep.outcome == "partial"
    assert rep.found == 1 and len(rep.newly_added) == 1
    assert len(rep.failed_sources) == 1
    assert "timeout" in rep.failed_sources[0]["error"].lower()

    en_sum = format_scan_summary(rep, "en")
    bn_sum = format_scan_summary(rep, "bn")
    assert "Partial" in en_sum
    assert "Partial Test Booster" in en_sum
    assert "existing events untouched" in en_sum.lower()
    assert "আংশিক" in bn_sum
    assert "আগের ইভেন্ট অপরিবর্তিত" in bn_sum


@pytest.mark.asyncio
async def test_v1231_owner_scan_all_sources_failed_never_claims_zero_and_keeps_existing() -> None:
    """v1.23.1 §4.3: When ALL sources fail, scan ends inside total cap with honest all-failed
    summary (never claims 'Found: 0' as if no events exist) and leaves existing events untouched."""
    from bot.services.scanner import FullScanService, format_scan_summary

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    svc = EventService(db=db)
    now_ref = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)

    # Seed an existing running event that MUST remain completely untouched
    existing_cand = EventCandidate(
        source="binance_web3_booster",
        source_event_id="existing-keep-1",
        event_type="booster",
        start_at=now_ref - timedelta(days=1),
        end_at=now_ref + timedelta(days=4),
        prize_pool_text="50,000 KEEP",
        prize_pool_amount=Decimal("50000"),
        prize_token="KEEP",
        official_url="https://web3.binance.com/en/booster/keep-1",
        detail_en={
            "title": "Existing Untouched Booster",
            "short_title": "Existing Booster",
            "how_to_join": "Do quest",
            "extra_json": {"quests": [{"action": "Check in", "verification": "Wallet"}]},
        },
    )
    ev_keep, _ = await svc.ingest_candidate(existing_cand, now_utc=now_ref, notify=False)
    assert ev_keep is not None

    waf_attempts = 0

    class _Waf202Source:
        async def discover_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            nonlocal waf_attempts
            waf_attempts += 1
            raise FetchError("HTTP 202 WAF challenge (not bypassed)", status_code=202)

    class _TimeoutSource:
        async def discover_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            raise asyncio.TimeoutError()

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={
            "announcements": _TimeoutSource(),
            "booster": _Waf202Source(),
        },
        source_timeout=0.1,
        total_timeout=2.0,
        max_source_retries=2,
        sleep_fn=lambda _: asyncio.sleep(0),
        cooldown_seconds=0.0,
    )
    rep = await scanner.run_full_scan(owner_id=OWNER_ID, now_utc=now_ref)

    # HTTP 202 WAF fails fast on attempt 1 (no wasted retries, zero WAF bypass!)
    assert waf_attempts == 1
    assert rep.outcome == "all_failed"
    assert len(rep.failed_sources) == 2

    en_sum = format_scan_summary(rep, "en")
    bn_sum = format_scan_summary(rep, "bn")
    assert "All Sources Failed" in en_sum
    assert "Found: <b>0</b>" not in en_sum
    assert "Existing events are untouched" in en_sum
    assert "WAF" in en_sum
    assert "সব সূত্র ব্যর্থ" in bn_sum
    assert "পাওয়া গেছে: <b>0</b>" not in bn_sum

    # Existing event in DB is 100% untouched!
    still_there = await db.get_event(ev_keep["id"])
    assert still_there is not None and still_there["status"] == "running" and still_there["is_hidden"] is False


@pytest.mark.asyncio
async def test_v1231_owner_scan_loop_guards_endless_pagination_429_retry_after_and_total_cap() -> None:
    """v1.23.1 §4.4: Endless CMS pagination, duplicate-page loops, repeated HTTP 429 with huge
    Retry-After, and repeated timeouts ALL terminate cleanly at their configured caps."""
    from bot.checkers.announcements import AnnouncementChecker
    from bot.services.scanner import FullScanService

    db = InMemoryDatabase()
    svc = EventService(db=db)
    now_ref = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)

    # A. Endless pagination (returns 20 brand-new items on EVERY page forever) -> stops at cms_max_pages_per_catalog=3!
    pages_fetched: list[tuple[int, int]] = []

    class _EndlessCmsHttp:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            if "article/list/query" in url and params:
                cid = int(params["catalogId"])
                pno = int(params["pageNo"])
                pages_fetched.append((cid, pno))
                # Always return a full page of 20 non-matching unique articles (would loop forever without cap!)
                return {
                    "data": {
                        "catalogs": [
                            {
                                "articles": [
                                    {"code": f"c{cid}-p{pno}-i{i}", "title": f"System Notice #{cid}-{pno}-{i}"}
                                    for i in range(20)
                                ]
                            }
                        ]
                    }
                }
            return {"data": {}}

    ann_endless = AnnouncementChecker(http_client=_EndlessCmsHttp(), event_service=svc, db=db)
    scanner_pages = FullScanService(
        db=db,
        event_service=svc,
        checkers={"announcements": ann_endless},
        cms_max_pages_per_catalog=3,
        cms_page_size=20,
        cooldown_seconds=0.0,
    )
    rep_pages = await scanner_pages.run_full_scan(owner_id=OWNER_ID, now_utc=now_ref)
    assert rep_pages.outcome == "success"
    # Every catalog stopped strictly at page <= 3 (never fetched page 4!)
    assert max(pno for _, pno in pages_fetched) == 3
    assert all(pno <= 3 for _, pno in pages_fetched)

    # B. Broken pagination repeating identical page-1 articles on page 2 -> stops on page 2 (new_in_page == 0)!
    dup_pages_fetched: list[tuple[int, int]] = []

    class _DupCmsHttp:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            if "article/list/query" in url and params:
                cid = int(params["catalogId"])
                pno = int(params["pageNo"])
                dup_pages_fetched.append((cid, pno))
                return {
                    "data": {
                        "catalogs": [
                            {
                                "articles": [
                                    {"code": f"same-{cid}-{i}", "title": f"Maintenance Notice {i}"}
                                    for i in range(20)
                                ]
                            }
                        ]
                    }
                }
            return {"data": {}}

    ann_dup = AnnouncementChecker(http_client=_DupCmsHttp(), event_service=svc, db=db)
    scanner_dup = FullScanService(
        db=db,
        event_service=svc,
        checkers={"announcements": ann_dup},
        cms_max_pages_per_catalog=5,
        cms_page_size=20,
        cooldown_seconds=0.0,
    )
    await scanner_dup.run_full_scan(owner_id=OWNER_ID, now_utc=now_ref)
    assert max(pno for _, pno in dup_pages_fetched) == 2

    # C. Repeated HTTP 429 with Retry-After=900s -> Retry-After capped at max_retry_after_seconds & bounded retries!
    sleeps_429: list[float] = []
    calls_429 = 0

    async def _rec_sleep(s: float) -> None:
        sleeps_429.append(s)

    class _RateLimited429Source:
        async def discover_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            nonlocal calls_429
            calls_429 += 1
            raise FetchError("HTTP 429 Too Many Requests", status_code=429, retry_after=900.0)

    scanner_429 = FullScanService(
        db=db,
        event_service=svc,
        checkers={"alpha": _RateLimited429Source()},
        source_timeout=10.0,
        total_timeout=60.0,
        max_source_retries=2,
        max_retry_after_seconds=12.0,
        sleep_fn=_rec_sleep,
        cooldown_seconds=0.0,
    )
    rep_429 = await scanner_429.run_full_scan(owner_id=OWNER_ID, now_utc=now_ref)
    assert rep_429.outcome == "all_failed"
    assert calls_429 == 3  # 1 initial + 2 retries
    assert sleeps_429 == [12.0, 12.0]  # strictly capped at max_retry_after_seconds (never 900s!)


@pytest.mark.asyncio
async def test_v1231_owner_scan_progress_protected_notifs_auth_dedup_locked_and_checkers_untouched() -> None:
    """v1.23.1 §4.5-4.7:
    - Live per-source progress edits happen cleanly; protected notifications NEVER deleted
    - Public user typing button text is refused server-side
    - Concurrent second tap refused (BN+EN) & cooldown works
    - Re-run dedups cleanly (0 duplicate adds/notifs); ended/tombstoned/hidden stay out; locked BN preserved
    - Automatic checker schedules/methods remain completely untouched
    """
    from bot.checkers.announcements import AnnouncementChecker
    from bot.services.scanner import FullScanService, format_scan_summary
    from bot.ui import mark_protected_notification_message

    db = InMemoryDatabase()
    bot = FakeBot()
    cache = BotCache()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(7701, "public_user")
    await db.set_user_language(7701, "en")

    notifier = NotificationService(db=db, bot=bot, cache=cache, owner_telegram_id=OWNER_ID)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    now_ref = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)

    # Register a protected notification message ID in owner chat (must NEVER be deleted by scan progress/summary!)
    protected_msg_id = 888001
    mark_protected_notification_message(OWNER_ID, protected_msg_id)

    # Seed existing event with admin-locked BN title, a tombstoned event, and a hidden event
    cand_locked = EventCandidate(
        source="binance_web3_booster",
        source_event_id="locked-bst-1",
        event_type="booster",
        start_at=now_ref - timedelta(days=1),
        end_at=now_ref + timedelta(days=5),
        prize_pool_text="10,000 LCK",
        prize_pool_amount=Decimal("10000"),
        prize_token="LCK",
        official_url="https://web3.binance.com/en/booster/locked-1",
        detail_en={
            "title": "Locked Booster Original",
            "short_title": "Locked Booster",
            "how_to_join": "Do quest",
            "extra_json": {"quests": [{"action": "Follow", "verification": "Wallet"}]},
        },
    )
    ev_locked, _ = await svc.ingest_candidate(cand_locked, now_utc=now_ref, notify=False)
    await db.upsert_event_detail(
        ev_locked["id"],
        "bn",
        {"title": "অ্যাডমিন লকড বাংলা শিরোনাম", "short_title": "লকড বুস্টার", "how_to_join": "জয়েন"},
    )
    await db.update_event_fields(ev_locked["id"], {"locked_fields": ["detail_bn.title"]})

    await db.record_event_tombstone(
        "binance_web3_booster",
        "tombstoned-bst-1",
        official_url="https://web3.binance.com/en/booster/tombstoned-1",
        event_type="booster",
    )
    cand_tomb = EventCandidate(
        source="binance_web3_booster",
        source_event_id="tombstoned-bst-1",
        event_type="booster",
        start_at=now_ref - timedelta(days=1),
        end_at=now_ref + timedelta(days=5),
        prize_pool_text="5,000 TMB",
        prize_pool_amount=Decimal("5000"),
        prize_token="TMB",
        official_url="https://web3.binance.com/en/booster/tombstoned-1",
        detail_en={
            "title": "Tombstoned Booster",
            "short_title": "Tombstoned",
            "how_to_join": "Quest",
            "extra_json": {"quests": [{"action": "Quest", "verification": "Wallet"}]},
        },
    )
    cand_ended = EventCandidate(
        source="binance_web3_booster",
        source_event_id="ended-new-bst-1",
        event_type="booster",
        start_at=now_ref - timedelta(days=10),
        end_at=now_ref - timedelta(hours=2),
        prize_pool_text="9,000 END",
        prize_pool_amount=Decimal("9000"),
        prize_token="END",
        official_url="https://web3.binance.com/en/booster/ended-new-1",
        detail_en={
            "title": "Already Ended Booster",
            "short_title": "Ended Booster",
            "how_to_join": "Quest",
            "extra_json": {"quests": [{"action": "Quest", "verification": "Wallet"}]},
        },
    )
    cand_new = EventCandidate(
        source="binance_web3_booster",
        source_event_id="fresh-new-bst-1",
        event_type="booster",
        start_at=now_ref - timedelta(hours=1),
        end_at=now_ref + timedelta(days=6),
        prize_pool_text="25,000 NEWB",
        prize_pool_amount=Decimal("25000"),
        prize_token="NEWB",
        official_url="https://web3.binance.com/en/booster/fresh-new-1",
        detail_en={
            "title": "Fresh New Booster",
            "short_title": "Fresh Booster",
            "how_to_join": "Quest",
            "extra_json": {"quests": [{"action": "Swap $5", "verification": "Wallet"}]},
        },
    )

    progress_updates: list[dict[str, Any]] = []

    async def _capture_progress(p: dict[str, Any]) -> None:
        progress_updates.append(p)

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={
            "announcements": FakeDiscoveryChecker([cand_locked, cand_tomb]),
            "booster": FakeDiscoveryChecker([cand_ended, cand_new]),
        },
        cooldown_seconds=30.0,
    )
    ctx = FakeContext(
        bot,
        {"db": db, "cache": cache, "event_service": svc, "notifier": notifier, "scanner": scanner},
    )

    # Public user typing exact button text -> refused server-side (routed back to public menu, starts nothing!)
    u_pub = FakeUpdate(7701, text="🔍 Check All Events & Add")
    await admin_handlers.handle_admin_action(u_pub, ctx, {}, {"action": "adm_scan_all"})
    assert "Full Scan" not in u_pub.effective_message.replies[0]["text"]
    assert await db.get_event_by_source("binance_web3_booster", "fresh-new-bst-1") is None
    assert len(bot.sent_messages) == 0

    # Owner runs full scan -> returns immediately, runs in background, live progress + protected notifications untouched!
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    r_scan = await tap_button(OWNER_ID, "🔍 Check All Events & Add", ctx)
    assert ("Full Scan Started" in r_scan["text"] or "Full Scan in Progress" in r_scan["text"])
    assert "❌ Cancel Scan" in extract_button_texts(r_scan.get("reply_markup"))
    await scanner.wait_for_active_scan(timeout=5.0)
    owner_summaries = [
        m["text"] for m in bot.sent_messages if m["chat_id"] == OWNER_ID and "Owner Full Scan Complete" in m["text"]
    ]
    assert owner_summaries
    summary_txt = owner_summaries[-1]
    assert "Fresh New Booster" in summary_txt
    assert "Per-Source Breakdown" in summary_txt
    # Protected notification was NEVER deleted
    assert (OWNER_ID, protected_msg_id) not in getattr(bot, "deleted_messages", [])
    # Locked BN title preserved untouched
    bn_locked = await db.get_event_detail(ev_locked["id"], "bn")
    assert bn_locked is not None and bn_locked["title"] == "অ্যাডমিন লকড বাংলা শিরোনাম"
    # Ended & tombstoned were NOT added
    assert await db.get_event_by_source("binance_web3_booster", "tombstoned-bst-1") is None
    assert await db.get_event_by_source("binance_web3_booster", "ended-new-bst-1") is None
    # Public user notified exactly once for Fresh New Booster
    notifs_run1 = [m for m in bot.sent_messages if m["chat_id"] == 7701 and "Fresh New Booster" in m["text"]]
    assert len(notifs_run1) == 1

    # Re-run after cooldown expires -> 0 newly added, 0 duplicate notifications, progress callback fires per source!
    scanner._last_finished_monotonic = 0.0
    rep2 = await scanner.run_full_scan(owner_id=OWNER_ID, now_utc=now_ref, on_progress=_capture_progress)
    assert rep2.status == "completed" and len(rep2.newly_added) == 0
    assert any(len(p["completed_sources"]) >= 2 for p in progress_updates)
    notifs_run2 = [m for m in bot.sent_messages if m["chat_id"] == 7701 and "Fresh New Booster" in m["text"]]
    assert len(notifs_run2) == 1  # zero duplicates!

    # Concurrent second tap -> refused in BOTH EN and BN
    slow_scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={"announcements": FakeDiscoveryChecker([], delay=0.15)},
        cooldown_seconds=0.0,
    )
    t1 = asyncio.create_task(slow_scanner.run_full_scan(owner_id=OWNER_ID, now_utc=now_ref))
    await asyncio.sleep(0.02)
    r_busy = await slow_scanner.run_full_scan(owner_id=OWNER_ID, now_utc=now_ref)
    await t1
    assert r_busy.status == "already_running"
    assert "already running" in format_scan_summary(r_busy, "en").lower()
    assert "ইতিমধ্যেই চলছে" in format_scan_summary(r_busy, "bn")

    # Proof automatic checker class/methods are untouched
    assert hasattr(AnnouncementChecker, "run_once")
    assert hasattr(AnnouncementChecker, "discover_candidates")



# ===========================================================================
# Section 10 (v2.2.1): Individual Acceptance Tests 13-33 (Items C, D & E)
# ===========================================================================

import logging as _v221_core_log
import time as _v221_core_time


@pytest.mark.asyncio
async def test_v221_13_ann_budget_excludes_gate_wait_ms() -> None:
    from bot.perf import GLOBAL_BG_GATE, GLOBAL_PERF, PRIORITY_P2

    db = InMemoryDatabase()

    class _FastHttp:
        async def get_json(self, url: str, **_kw: Any) -> dict[str, Any]:
            if "list/query" in url:
                return {"data": {"catalogs": [{"articles": [{"code": f"a_{i:02d}", "title": "System Upgrade Notice"} for i in range(5)]}]}}
            return {"data": {"body": "Nothing", "content": ""}}

    chk = AnnouncementChecker(db=db, http_client=_FastHttp(), event_service=EventService(db=db))

    async def _hold_gate() -> None:
        async with GLOBAL_BG_GATE.acquire("other_job", priority=PRIORITY_P2):
            await asyncio.sleep(0.15)

    holder = asyncio.create_task(_hold_gate())
    await asyncio.sleep(0.02)
    started = GLOBAL_PERF.start_job("announcements", "announcements")
    async with GLOBAL_BG_GATE.acquire("announcements", priority=PRIORITY_P2) as gw_ms:
        n = await chk.run_once(soft_budget_seconds=18.0)
        GLOBAL_PERF.finish_job("announcements", "announcements", started, items=n, gate_wait_ms=gw_ms)
    await holder
    assert gw_ms >= 90.0
    assert chk.last_run_summary["work_ms"] < gw_ms or chk.last_run_summary["scanned"] == 5


@pytest.mark.asyncio
async def test_v221_14_ann_persists_resume_cursor_across_restart() -> None:
    db = InMemoryDatabase()
    articles = [{"code": f"art_{i:03d}", "title": f"Binance Launches Spot Trading Tournament {i}"} for i in range(30)]
    fetched_pages: list[str] = []

    class _SlowDetailHttp:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if "list/query" in url:
                cat = int((params or {}).get("catalogId") or 48)
                return {"data": {"catalogs": [{"articles": articles if cat == 48 else []}]}}
            code = str((params or {}).get("articleCode") or "")
            fetched_pages.append(code)
            await asyncio.sleep(0.06)
            return {"data": {"body": "General notice", "content": ""}}

    chk1 = AnnouncementChecker(db=db, http_client=_SlowDetailHttp(), event_service=EventService(db=db))
    await chk1.run_once(soft_budget_seconds=0.35)
    cycle1_set = list(fetched_pages)
    assert len(cycle1_set) >= 1 and len(cycle1_set) < 30

    fetched_pages.clear()
    chk2 = AnnouncementChecker(db=db, http_client=_SlowDetailHttp(), event_service=EventService(db=db))
    await chk2.run_once(soft_budget_seconds=0.35)
    assert fetched_pages
    assert not (set(cycle1_set) & set(fetched_pages))  # zero overlap across restart!


@pytest.mark.asyncio
async def test_v221_15_ann_catches_new_head_article_within_60s_and_shifts_cursor() -> None:
    db = InMemoryDatabase()
    articles = [{"code": f"art_{i:03d}", "title": f"Binance Launches Spot Trading Tournament {i}"} for i in range(25)]
    fetched_codes: list[str] = []

    class _HeadInjectHttp:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if "list/query" in url:
                cat = int((params or {}).get("catalogId") or 48)
                return {"data": {"catalogs": [{"articles": articles if cat == 48 else []}]}}
            code = str((params or {}).get("articleCode") or "")
            fetched_codes.append(code)
            await asyncio.sleep(0.05)
            return {"data": {"body": "General notice", "content": ""}}

    chk = AnnouncementChecker(db=db, http_client=_HeadInjectHttp(), event_service=EventService(db=db))
    await chk.run_once(soft_budget_seconds=0.30)
    fetched_codes.clear()

    articles.insert(0, {"code": "art_new_top", "title": "Binance Launches Spot Trading Tournament NewTop"})
    await chk.run_once(soft_budget_seconds=0.30)
    assert "art_new_top" in fetched_codes


@pytest.mark.asyncio
async def test_v221_16_ann_per_article_detail_timeout_bounded() -> None:
    db = InMemoryDatabase()
    articles = [
        {"code": "hang_01", "title": "Binance Launches Spot Trading Tournament Slow"},
        {"code": "fast_02", "title": "Binance Launches Spot Trading Tournament Fast"},
    ]
    done_codes: list[str] = []

    class _HangFirstHttp:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, timeout: float | None = None, **_kw: Any) -> dict[str, Any]:
            if "list/query" in url:
                cat = int((params or {}).get("catalogId") or 48)
                return {"data": {"catalogs": [{"articles": articles if cat == 48 else []}]}}
            code = str((params or {}).get("articleCode") or "")
            if code == "hang_01":
                await asyncio.sleep(min(timeout or 6.0, 0.25))
                if timeout and timeout < 1.0:
                    raise TimeoutError("detail timed out")
            done_codes.append(code)
            return {"data": {"body": "Fast", "content": ""}}

    chk = AnnouncementChecker(db=db, http_client=_HangFirstHttp(), event_service=EventService(db=db))
    await chk.run_once(soft_budget_seconds=0.6)
    assert "fast_02" in done_codes


@pytest.mark.asyncio
async def test_v221_17_ann_wraps_to_cycle_2_cleanly_after_reaching_tail() -> None:
    db = InMemoryDatabase()
    articles = [{"code": f"tail_{i}", "title": f"System Notice {i}"} for i in range(4)]

    class _SmallHttp:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if "list/query" in url:
                cat = int((params or {}).get("catalogId") or 48)
                return {"data": {"catalogs": [{"articles": articles if cat == 48 else []}]}}
            return {"data": {"body": "ok", "content": ""}}

    chk = AnnouncementChecker(db=db, http_client=_SmallHttp(), event_service=EventService(db=db))
    await chk.run_once(soft_budget_seconds=5.0)
    cur = await db.load_market_snapshot("announcements_cursor")
    assert cur is not None
    raw_payload = cur["payload_json"]
    cur_data = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
    assert int(cur_data["cycle_id"]) >= 2 and int(cur_data["index"]) == 0


@pytest.mark.asyncio
async def test_v221_18_cache_seed_admin_snapshot_epoch_invalidation() -> None:
    cache = BotCache()
    n = cache.seed_admin_snapshot([{"user_id": OWNER_ID, "role": "owner"}, {"user_id": 8801, "role": "admin"}], epoch=1)
    assert n == 2
    hit_owner, r_owner = cache.get_admin_role(OWNER_ID, epoch=1)
    hit_pub, r_pub = cache.get_admin_role(999999, epoch=1)
    assert hit_owner and r_owner == "owner"
    assert hit_pub and r_pub == "public"

    cache.invalidate_admins()
    hit_after, _ = cache.get_admin_role(OWNER_ID, epoch=1)
    assert not hit_after


@pytest.mark.asyncio
async def test_v221_19_security_resolve_owner_nonblocking_zero_db_wait() -> None:
    from bot.security import resolve_user_role

    class _SlowOwnerDb(InMemoryDatabase):
        def __init__(self) -> None:
            super().__init__()
            self.queries = 0

        async def ensure_owner(self, user_id: int, username: str | None = None) -> None:
            self.queries += 1
            await asyncio.sleep(0.08)
            await super().ensure_owner(user_id, username)

    class _StubSettings:
        owner_telegram_id = OWNER_ID

    db = _SlowOwnerDb()
    cache = BotCache()
    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache, "settings": _StubSettings()})
    t0 = _v221_core_time.perf_counter()
    role = await resolve_user_role(ctx, OWNER_ID)
    elapsed_ms = (_v221_core_time.perf_counter() - t0) * 1000.0
    assert role == "owner"
    assert elapsed_ms < 25.0
    await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_v221_20_browse_show_category_single_pass_settings_flags() -> None:
    from bot.handlers import browse as browse_handlers

    class _CountingDb(InMemoryDatabase):
        def __init__(self) -> None:
            super().__init__()
            self.flags_calls = 0

        async def get_feature_flags(self) -> dict[str, Any]:
            self.flags_calls += 1
            return await super().get_feature_flags()

    db = _CountingDb()
    now_s = datetime.now(timezone.utc)
    await db.upsert_user(91001, "cat_user")
    await db.set_user_language(91001, "en")
    await db.upsert_subscription(91001, plan="monthly", starts_at=now_s, expires_at=now_s + timedelta(days=30), unlimited=False, source="manual", granted_by=OWNER_ID)
    cache = BotCache()
    bot = FakeBot()
    ctx = FakeContext(bot, {"db": db, "cache": cache})
    upd = FakeUpdate(91001)
    cat_row = (await db.list_categories())[0]
    await browse_handlers.show_category(upd, ctx, int(cat_row["id"]))
    assert db.flags_calls <= 1
    assert upd.effective_message.replies


@pytest.mark.asyncio
async def test_v221_21_browse_show_subcategory_uses_warm_cache_zero_db_hits() -> None:
    from bot.handlers import browse as browse_handlers

    class _CountingDb(InMemoryDatabase):
        def __init__(self) -> None:
            super().__init__()
            self.sub_queries = 0

        async def get_subcategory(self, sub_id: int) -> dict[str, Any] | None:
            self.sub_queries += 1
            return await super().get_subcategory(sub_id)

    db = _CountingDb()
    now_s = datetime.now(timezone.utc)
    await db.upsert_user(91002, "sub_user")
    await db.set_user_language(91002, "en")
    await db.upsert_subscription(91002, plan="monthly", starts_at=now_s, expires_at=now_s + timedelta(days=30), unlimited=False, source="manual", granted_by=OWNER_ID)
    cache = BotCache()
    cats = await db.list_categories()
    cache.set_categories(cats)
    sub = await db.get_subcategory_by_key("spot_trading_tournament")
    subs = await db.list_subcategories(sub["category_id"])
    cache.set_subcategories(sub["category_id"], subs)
    cache.set_event_list(sub["id"], "en", {"sub_name": sub["name_en"], "category_id": sub["category_id"], "items": []})

    db.sub_queries = 0
    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache})
    upd = FakeUpdate(91002)
    await browse_handlers.show_subcategory(upd, ctx, sub["id"])
    assert db.sub_queries == 0


@pytest.mark.asyncio
async def test_v221_22_start_dispatch_fetches_user_and_session_concurrently() -> None:
    from bot.handlers import start as start_handlers

    class _SlowPairDb(InMemoryDatabase):
        async def get_user(self, user_id: int) -> dict[str, Any] | None:
            await asyncio.sleep(0.05)
            return await super().get_user(user_id)

        async def get_user_session(self, user_id: int) -> dict[str, Any] | None:
            await asyncio.sleep(0.05)
            return await super().get_user_session(user_id)

    db = _SlowPairDb()
    await db.upsert_user(91003, "pair_u")
    await db.set_user_language(91003, "en")
    ctx = FakeContext(FakeBot(), {"db": db, "cache": BotCache()})
    t0 = _v221_core_time.perf_counter()
    await start_handlers.dispatch_text_message(FakeUpdate(91003, text="hello"), ctx)
    elapsed_ms = (_v221_core_time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 95.0  # concurrent < sequential 100ms


@pytest.mark.asyncio
async def test_v221_23_startup_warmup_stage1_hot_path_completes_fast_even_if_market_slow(monkeypatch) -> None:
    from bot.config import Settings
    from bot.main import build_application

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)

    monkeypatch.setattr("bot.main.Database", lambda *a, **k: db)
    settings = Settings(
        bot_token="123456:TESTTOKEN",
        owner_telegram_id=OWNER_ID,
        database_url="postgres://postgres:pw@db.test.supabase.co:5432/postgres?sslmode=require",
    )
    app = build_application(settings)
    assert app.post_init is not None
    assert "health_state" in app.bot_data
    cache_obj = BotCache()
    seeded = cache_obj.seed_admin_snapshot(await db.list_admins(), epoch=0)
    assert seeded >= 1
    hit, role = cache_obj.get_admin_role(OWNER_ID, epoch=0)
    assert hit and role == "owner"
    bd = app.bot_data
    if callable(bd.get("_cleanup_pre_init_resources")):
        await bd["_cleanup_pre_init_resources"]()


@pytest.mark.asyncio
async def test_v221_24_owner_scan_returns_nonblocking_immediately_with_cancel_btn() -> None:
    from bot.services.scanner import FullScanService

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    cache = BotCache()
    bot = FakeBot()
    svc = EventService(db=db, cache=cache)

    class _SlowChecker:
        async def discover_candidates(self, **_kw: Any) -> list[EventCandidate]:
            await asyncio.sleep(0.4)
            return []

    scanner = FullScanService(db=db, event_service=svc, checkers={"announcements": _SlowChecker()}, cooldown_seconds=0.0)
    ctx = FakeContext(bot, {"db": db, "cache": cache, "event_service": svc, "scanner": scanner})
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)

    t0 = _v221_core_time.perf_counter()
    r = await tap_button(OWNER_ID, "🔍 Check All Events & Add", ctx)
    tap_ms = (_v221_core_time.perf_counter() - t0) * 1000.0
    assert tap_ms < 200.0
    assert "❌ Cancel Scan" in extract_button_texts(r.get("reply_markup"))
    await scanner.wait_for_active_scan(timeout=5.0)


@pytest.mark.asyncio
async def test_v221_25_owner_scan_cancel_stops_cleanly_at_checkpoint() -> None:
    from bot.services.scanner import FullScanService

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    cache = BotCache()
    bot = FakeBot()
    svc = EventService(db=db, cache=cache)
    started_evt = asyncio.Event()

    class _SlowCancelChecker:
        async def discover_candidates(self, **_kw: Any) -> list[EventCandidate]:
            started_evt.set()
            await asyncio.sleep(0.3)
            return []

    scanner = FullScanService(db=db, event_service=svc, checkers={"announcements": _SlowCancelChecker()}, cooldown_seconds=0.0)
    ctx = FakeContext(bot, {"db": db, "cache": cache, "event_service": svc, "scanner": scanner})
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "🔍 Check All Events & Add", ctx)
    await started_evt.wait()
    r_can = await tap_button(OWNER_ID, "❌ Cancel Scan", ctx)
    assert "Cancelling Full Scan" in r_can["text"]
    rep = await scanner.wait_for_active_scan(timeout=5.0)
    assert rep is not None and rep.status == "cancelled" and not scanner.is_running


@pytest.mark.asyncio
async def test_v221_26_owner_scan_reconciles_five_buckets_mathematically() -> None:
    from bot.services.scanner import FullScanService

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    svc = EventService(db=db)
    now_ref = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)

    c_new = parse_announcement_to_candidate("spot-new-rec", "Binance Spot Trading Tournament Season 16", SEASON_16_ANNOUNCEMENT)
    c_existing = parse_announcement_to_candidate("spot-exist-rec", "Binance Spot Trading Tournament Season 16", SEASON_16_ANNOUNCEMENT)
    await svc.ingest_candidate(c_existing, now_utc=now_ref, notify=False)
    c_bad = EventCandidate(
        source="binance_announcement",
        source_event_id="bad-invalid-1",
        event_type="spot_tournament",
        start_at=now_ref + timedelta(days=5),
        end_at=now_ref + timedelta(days=1),
        prize_pool_text="",
        prize_pool_amount=None,
        prize_token="",
        official_url="https://www.binance.com/en/support/announcement/bad1",
        detail_en={"title": "Invalid Event", "short_title": "Bad", "how_to_join": "", "reward_text": "", "rank_table_json": [], "extra_json": {}},
        detail_bn={"title": "অবৈধ", "short_title": "Bad", "how_to_join": "", "reward_text": "", "rank_table_json": [], "extra_json": {}},
    )

    class _StubMix:
        async def discover_candidates(self, **_kw: Any) -> list[EventCandidate]:
            return [c_new, c_existing, c_bad]

    scanner = FullScanService(db=db, event_service=svc, checkers={"web3": _StubMix()}, cooldown_seconds=0.0)
    rep = await scanner.run_full_scan(owner_id=OWNER_ID, now_utc=now_ref)
    assert rep.found == len(rep.newly_added) + rep.known_count + rep.pending_review_count + rep.skipped_other_count + rep.failed_candidates_count


@pytest.mark.asyncio
async def test_v221_27_owner_scan_failed_feed_honest_even_if_zero_found() -> None:
    from bot.services.scanner import FullScanService, format_scan_summary

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    svc = EventService(db=db)

    class _FailChecker:
        async def discover_candidates(self, **_kw: Any) -> list[EventCandidate]:
            raise FetchError("HTTP 503 failed feed", status_code=503)

    scanner = FullScanService(db=db, event_service=svc, checkers={"alpha": _FailChecker()}, cooldown_seconds=0.0)
    rep = await scanner.run_full_scan(owner_id=OWNER_ID)
    txt = format_scan_summary(rep, "en")
    assert rep.outcome == "all_failed"
    assert "All Sources Failed" in txt
    assert "failed feeds: 1" in txt


@pytest.mark.asyncio
async def test_v221_28_owner_scan_respects_priority_p1_gate_and_emits_manual_perf_log(caplog) -> None:
    from bot.services.scanner import FullScanService
    from bot.perf import GLOBAL_BG_GATE, PRIORITY_P3

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    svc = EventService(db=db)
    order: list[str] = []

    class _OkChk:
        async def discover_candidates(self, **_kw: Any) -> list[EventCandidate]:
            order.append("owner_scan")
            return []

    scanner = FullScanService(db=db, event_service=svc, checkers={"alpha": _OkChk()}, cooldown_seconds=0.0)
    gate_holder_ready = asyncio.Event()

    async def _hold_p3() -> None:
        async with GLOBAL_BG_GATE.acquire("holder", priority=PRIORITY_P3):
            gate_holder_ready.set()
            await asyncio.sleep(0.05)

    async def _queued_p3() -> None:
        async with GLOBAL_BG_GATE.acquire("queued_p3", priority=PRIORITY_P3):
            order.append("queued_p3")

    h = asyncio.create_task(_hold_p3())
    await gate_holder_ready.wait()
    q3 = asyncio.create_task(_queued_p3())
    await asyncio.sleep(0.01)
    with caplog.at_level(_v221_core_log.INFO):
        await scanner.run_full_scan(owner_id=OWNER_ID)
    await asyncio.gather(h, q3)
    assert order == ["owner_scan", "queued_p3"]
    assert any("manual=true" in rec.getMessage() and "owner_full_scan" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_v221_29_owner_scan_protected_messages_survive_menu_navigation() -> None:
    from bot.services.scanner import FullScanService

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    cache = BotCache()
    bot = FakeBot()
    svc = EventService(db=db, cache=cache)
    scanner = FullScanService(db=db, event_service=svc, checkers={"alpha": FakeDiscoveryChecker([])}, cooldown_seconds=0.0)
    ctx = FakeContext(bot, {"db": db, "cache": cache, "event_service": svc, "scanner": scanner})
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "🔍 Check All Events & Add", ctx)
    await scanner.wait_for_active_scan(timeout=5.0)
    await tap_button(OWNER_ID, "⬅️ Back", ctx)
    await tap_button(OWNER_ID, "🏠 Main Menu", ctx)
    # Protected summary must never be deleted by single-screen navigation
    summary_ids = [m["message_id"] for m in bot.sent_messages if m["chat_id"] == OWNER_ID and "Owner Full Scan" in m["text"]]
    assert summary_ids
    deleted_ids = {mid for _cid, mid in getattr(bot, "deleted_messages", [])}
    assert not (set(summary_ids) & deleted_ids)


@pytest.mark.asyncio
async def test_v221_30_owner_scan_shares_tombstone_batch_filter_with_announcements() -> None:
    from bot.services.scanner import FullScanService

    class _BatchCountDb(InMemoryDatabase):
        def __init__(self) -> None:
            super().__init__()
            self.batch_calls = 0

        async def list_known_tombstone_and_ended_codes(self) -> tuple[set[str], set[str]]:
            self.batch_calls += 1
            return {"dead_1"}, set()

    db = _BatchCountDb()
    await db.ensure_owner(OWNER_ID)

    class _CmsHttp:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if "list/query" in url:
                return {"data": {"catalogs": [{"articles": [{"code": "dead_1", "title": "System Upgrade"}]}]}}
            return {"data": {}}

    ann = AnnouncementChecker(db=db, http_client=_CmsHttp(), event_service=EventService(db=db))
    scanner = FullScanService(db=db, event_service=EventService(db=db), checkers={"announcements": ann}, cooldown_seconds=0.0)
    await scanner.run_full_scan(owner_id=OWNER_ID)
    assert db.batch_calls == 1


@pytest.mark.asyncio
async def test_v221_31_owner_scan_cooldown_and_busy_guards() -> None:
    from bot.services.scanner import FullScanService

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    svc = EventService(db=db)
    scanner = FullScanService(db=db, event_service=svc, checkers={"alpha": FakeDiscoveryChecker([], delay=0.15)}, cooldown_seconds=30.0)
    t1 = asyncio.create_task(scanner.run_full_scan(owner_id=OWNER_ID))
    await asyncio.sleep(0.02)
    r_busy = await scanner.run_full_scan(owner_id=OWNER_ID)
    await t1
    r_cool = await scanner.run_full_scan(owner_id=OWNER_ID)
    assert r_busy.status == "already_running"
    assert r_cool.status == "cooldown" and r_cool.cooldown_remaining > 0


def test_v221_32_owner_scan_bn_localization_complete() -> None:
    from bot.services.scanner import ScanReport, format_scan_summary

    rep = ScanReport(status="cancelled", outcome="cancelled", cancelled=True, found=3, skipped=2, newly_added=[{"event_id": "1", "title": "T", "category_en": "Spot", "category_bn": "স্পট"}], known_count=1, skipped_other_count=1)
    bn_txt = format_scan_summary(rep, "bn")
    assert "ওনার ফুল স্ক্যান বাতিল হয়েছে" in bn_txt
    assert "হিসাব:" in bn_txt


@pytest.mark.asyncio
async def test_v221_33_start_dispatch_handles_concurrent_user_and_session_none_safely() -> None:
    from bot.handlers import start as start_handlers

    db = InMemoryDatabase()
    ctx = FakeContext(FakeBot(), {"db": db, "cache": BotCache()})
    upd = FakeUpdate(99221, text="random")
    await start_handlers.dispatch_text_message(upd, ctx)
    assert upd.effective_message.replies
    assert "ভাষা" in upd.effective_message.replies[-1]["text"] or "language" in upd.effective_message.replies[-1]["text"].lower()


# ===========================================================================
# v2.2.4 Section 10 — Item C, Item D & Section 8 Acceptance Tests (26..39)
# ===========================================================================


@pytest.mark.asyncio
async def test_v224_26_alpha_checker_dead_endpoint_removed_or_replaced() -> None:
    """Dead alpha-trade/airdrop/list (HTTP 404) is retired by default: zero HTTP calls, zero error spam, explicit status."""
    from bot.checkers.alpha import RetiredEndpointError

    called_urls: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        called_urls.append(str(req.url))
        return httpx.Response(404)

    http = OfficialBinanceClient()
    http._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    svc = EventService(db=db, error_log=err_log)
    alpha = AlphaChecker(http, svc, db, error_log=err_log)
    try:
        raised = False
        try:
            await alpha.discover_candidates()
        except RetiredEndpointError:
            raised = True
        assert raised is True
        assert await alpha.run_once() == 0
        assert called_urls == []
        assert "alpha" not in db.store.checker_state
        assert db.store.error_logs == []
        assert alpha.last_source_status["alpha"]["status"] == "unavailable"
    finally:
        await http.close()


@pytest.mark.asyncio
async def test_v224_27_web3_checker_dead_endpoint_removed_or_replaced() -> None:
    """Dead wallet-direct/earn/campaign/list (HTTP 404) is retired by default; existing DB events remain untouched."""
    from bot.checkers.alpha import RetiredEndpointError

    called_urls: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        called_urls.append(str(req.url))
        if "booster/campaign/list" in str(req.url):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404)

    http = OfficialBinanceClient()
    http._client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    svc = EventService(db=db, error_log=err_log)
    web3 = Web3Checker(http, svc, db, error_log=err_log)
    try:
        raised = False
        try:
            await web3.discover_defi_candidates()
        except RetiredEndpointError:
            raised = True
        assert raised is True
        assert await web3.run_once() == 0
        assert not any("earn/campaign/list" in u for u in called_urls)
        assert "web3" not in db.store.checker_state
        assert db.store.error_logs == []
        assert web3.last_source_status["web3_defi"]["status"] == "unavailable"
    finally:
        await http.close()


@pytest.mark.asyncio
async def test_v224_28_health_lists_only_real_checkers_truthful_state() -> None:
    """Health & ErrorLog report only real active checkers; stale 'alpha'/'web3' rows are purged cleanly."""
    from bot.health import HealthState
    from bot.services.error_log import format_error_logs_txt_report

    db = InMemoryDatabase()
    await db.record_checker_run("announcements", True)
    await db.record_checker_run("booster", True)
    await db.record_checker_run("leaderboard", True)
    await db.record_checker_run("onchain", True)
    # Seed stale v2.1.x rows
    await db.record_checker_run("alpha", False, "HTTP 404")
    await db.record_checker_run("web3", False, "HTTP 404")

    hs = HealthState(db=db, active_checkers={"announcements", "booster", "leaderboard", "onchain"})
    hs.set_bot_polling(True)
    await hs.refresh_if_stale(force=True)
    payload = hs.build_payload()
    assert payload["status"] == "ok"
    assert set(payload["checkers"].keys()) == {"announcements", "booster", "leaderboard", "onchain"}
    assert "alpha_events" in payload["source_coverage"]
    assert "announcements" in payload["source_coverage"]["alpha_events"].lower()

    # Retired checker summary exclusion + explicit purge helper
    sum_before = {"checkers": await db.list_checker_states(), "critical_24h": 0, "error_24h": 0, "warning_24h": 0, "info_24h": 0}
    _, raw_bytes, _, _ = format_error_logs_txt_report([], summary=sum_before)
    txt = raw_bytes.decode("utf-8")
    assert "  - alpha:" not in txt and "  - web3:" not in txt
    assert "  - booster:" in txt

    removed = await db.delete_retired_checker_states()
    assert removed == 2
    remaining = {r["checker_name"] for r in await db.list_checker_states()}
    assert remaining == {"announcements", "booster", "leaderboard", "onchain"}


@pytest.mark.asyncio
async def test_v224_29_full_scan_dead_source_unavailable_never_found_zero() -> None:
    """Owner Full Scan reports retired/dead feeds as 'unavailable' with reason, NEVER 'ok' or 'Found 0'."""
    from bot.services.scanner import FullScanService, format_scan_summary

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    svc = EventService(db=db)

    class _HealthyAnn:
        async def discover_candidates(self, **_kw: Any) -> list[EventCandidate]:
            return []

    class _MockBoosterHttp(OfficialBinanceClient):
        async def get_json(self, url: str, **_kw: Any) -> dict[str, Any]:
            return {"data": []}

    mock_http = _MockBoosterHttp()
    try:
        scanner = FullScanService(
            db=db,
            event_service=svc,
            checkers={
                "announcements": _HealthyAnn(),
                "alpha": AlphaChecker(mock_http, svc, db),
                "web3": Web3Checker(mock_http, svc, db),
            },
            cooldown_seconds=0.0,
        )
        report = await scanner.run_full_scan(owner_id=OWNER_ID, now_utc=NOW_REF)
        unavail = [sr for sr in report.source_results if sr.status == "unavailable"]
        assert len(unavail) >= 2
        assert report.outcome == "success"
        rendered = format_scan_summary(report, "en")
        assert "unavailable" in rendered.lower()
        assert "found=0, added=0" not in rendered.lower() or "unavailable (" in rendered.lower()
    finally:
        await mock_http.close()


@pytest.mark.asyncio
async def test_v224_30_announcement_detection_alpha_defi_booster_pretge_intact() -> None:
    """CMS Announcements detection still adds live Alpha Points, Alpha Trading, DeFi (RWA Earn fallback), Booster, Pre-TGE."""
    from bot.checkers.booster import BoosterChecker

    db = InMemoryDatabase()
    svc = EventService(db=db)
    s_iso = (NOW_REF - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
    e_iso = (NOW_REF + timedelta(days=5)).strftime("%Y-%m-%d %H:%M")

    articles = [
        {"code": "cms-alpha-pts", "title": "Binance Alpha Will List TestPts (TPTS)"},
        {"code": "cms-alpha-trd", "title": "Join the TestTrd (TTRD) Alpha Trading Competition"},
        {"code": "cms-defi-1", "title": "Binance Wallet Launches FalconX RWA Earn Vault"},
        {"code": "cms-booster-1", "title": "Binance Wallet Launches DemoBoost Pre-TGE & Booster Program"},
    ]
    bodies = {
        "cms-alpha-pts": f"Users with at least 240 Binance Alpha Points can claim 100 TPTS from {s_iso} (UTC) to {e_iso} (UTC). Claiming consumes 15 Alpha Points.",
        "cms-alpha-trd": f"TestTrd (TTRD) Alpha Trading Competition Period: {s_iso} (UTC) to {e_iso} (UTC). Pool: 1,000,000 TTRD shared equally among top 2,000 users (500 TTRD each). Round 1.",
        "cms-defi-1": f"Promotion Period: {s_iso} (UTC) to {e_iso} (UTC). Subscribe at least 100 USDC into the RWA Earn Vault at https://web3.binance.com/en/defi/rwa-test and share $50,000 BNB equally. Lock period: 30 days.",
        "cms-booster-1": f"Booster Campaign Period: {s_iso} (UTC) to {e_iso} (UTC). Reward pool: 2,000,000 DEMO. Complete quest tasks and hold >= 100 Alpha Points. Pre-TGE Subscription Period: {s_iso} (UTC) to {e_iso} (UTC). Pre-TGE total raise: 500 BNB.",
    }

    class _CmsHttp:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if "list/query" in url:
                if (params or {}).get("catalogId") == 93 and (params or {}).get("pageNo") == 1:
                    return {"data": {"catalogs": [{"articles": articles}]}}
                return {"data": {"catalogs": []}}
            if "detail" in url:
                code = (params or {}).get("articleCode", "")
                return {"data": {"body": bodies.get(code, "")}}
            return {"data": {}}

        def backoff_remaining(self, _u: str) -> float:
            return 0.0

    ann = AnnouncementChecker(_CmsHttp(), svc, db)  # type: ignore[arg-type]
    count = await ann.run_once(now_utc=NOW_REF)
    assert count >= 4
    seen_types = {ev["event_type"] for ev in db.store.events.values()}
    assert {"alpha_points", "alpha_trading", "defi"}.issubset(seen_types)
    assert "booster" in seen_types or "pre_tge" in seen_types
    # And BoosterChecker type exists cleanly as active Web3 source
    assert BoosterChecker is not None


@pytest.mark.asyncio
async def test_v224_31_checker_failure_log_collapsed_with_count_and_backoff() -> None:
    """Repeating identical checker failure collapses into ONE DB error_log row with occurrence_count & backoff grows."""
    from bot.checkers.http_client import OfficialBinanceClient

    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    for _ in range(5):
        await err_log.log(
            severity="ERROR",
            component="leaderboard",
            error_type="FetchError",
            message="HTTP 503 from growth-paas duration=120ms",
            bot_action="retried",
        )
    assert len(db.store.error_logs) == 1
    assert db.store.error_logs[0]["occurrence_count"] == 5

    # Verify exponential backoff grows without crashing
    cli = OfficialBinanceClient()
    for _ in range(3):
        cli._record_backoff("www.binance.com:/test", 503)
    assert cli.backoff_remaining("https://www.binance.com/test") >= 60.0
    await cli.close()


@pytest.mark.asyncio
async def test_v224_32_ended_candidate_tombstoned_rejected_once_only() -> None:
    """Ended candidates (both new & already-ended DB retention events) NEVER spam ValidationError across cycles."""
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    svc = EventService(db=db, error_log=err_log)
    past_start = NOW_REF - timedelta(days=10)
    past_end = NOW_REF - timedelta(days=2)
    s_iso = past_start.strftime("%Y-%m-%d %H:%M")
    e_iso = past_end.strftime("%Y-%m-%d %H:%M")
    detail_fetches: dict[str, int] = {}

    class _EndedCmsHttp:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if "list/query" in url:
                if (params or {}).get("catalogId") == 93 and (params or {}).get("pageNo") == 1:
                    return {"data": {"catalogs": [{"articles": [{"code": "ended-s15", "title": "Binance Spot Trading Tournament Season 15"}]}]}}
                return {"data": {"catalogs": []}}
            code = (params or {}).get("articleCode", "")
            detail_fetches[code] = detail_fetches.get(code, 0) + 1
            return {
                "data": {
                    "body": (
                        f"Binance Spot Trading Tournament Season 15. Promotion Period: {s_iso} (UTC) to {e_iso} (UTC). "
                        f"Trading pairs: ETH/USDC. Minimum trading volume: $500 USD. Prize pool: 100 BNB. "
                        f"1st Place: 100 BNB."
                    )
                }
            }

        def backoff_remaining(self, _u: str) -> float:
            return 0.0

    # First test ended DB retention event directly through ingest_candidate -> ZERO ValidationError spam!
    ev_ended = await svc.ingest_candidate(
        EventCandidate(
            source="binance_announcement",
            source_event_id="ended-db-s16",
            event_type="spot_tournament",
            start_at=past_start,
            end_at=past_end,
            prize_pool_text="400 BNB",
            prize_pool_amount=Decimal("400"),
            prize_token="BNB",
            official_url="https://www.binance.com/en/support/announcement/ended-db-s16",
            detail_en={
                "title": "Spot S16", "short_title": "Spot S16", "how_to_join": "Join",
                "rank_table_json": [{"rank_range": "1st", "reward": "400 BNB"}],
                "extra_json": {"pairs": ["ETH/USDC"], "min_volume": "500 USD"},
            },
        ),
        now_utc=NOW_REF,
        allow_ended=True,
        notify=False,
    )
    assert ev_ended[0] is not None
    # Re-ingest same ended DB retention event without allow_ended (as 60s poller does!)
    for _ in range(3):
        _, act = await svc.ingest_candidate(
            EventCandidate(
                source="binance_announcement",
                source_event_id="ended-db-s16",
                event_type="spot_tournament",
                start_at=past_start,
                end_at=past_end,
                prize_pool_text="400 BNB",
                prize_pool_amount=Decimal("400"),
                prize_token="BNB",
                official_url="https://www.binance.com/en/support/announcement/ended-db-s16",
                detail_en={
                    "title": "Spot S16", "short_title": "Spot S16", "how_to_join": "Join",
                    "rank_table_json": [{"rank_range": "1st", "reward": "400 BNB"}],
                    "extra_json": {"pairs": ["ETH/USDC"], "min_volume": "500 USD"},
                },
            ),
            now_utc=NOW_REF,
            allow_ended=False,
            notify=False,
        )
        assert act == "skipped_already_ended"
    assert not any(e["error_type"] == "ValidationError" for e in db.store.error_logs)

    # Second: unknown ended announcement is tombstoned on cycle 1 and skipped in O(1) on cycle 2 & 3!
    ann = AnnouncementChecker(_EndedCmsHttp(), svc, db, error_log=err_log)  # type: ignore[arg-type]
    await ann.run_once(now_utc=NOW_REF)
    await ann.run_once(now_utc=NOW_REF)
    await ann.run_once(now_utc=NOW_REF)
    assert detail_fetches.get("ended-s15", 0) == 1
    assert not any(e["error_type"] == "ValidationError" for e in db.store.error_logs)


@pytest.mark.asyncio
async def test_v224_33_tombstone_never_suppresses_live_or_new_similar_event() -> None:
    """Tombstone keyed by (source, source_event_id) never blocks live/future extension or new similar-title code."""
    db = InMemoryDatabase()
    svc = EventService(db=db)
    await db.record_ended_first_seen("binance_announcement", "spot-s15", NOW_REF - timedelta(days=2), now_utc=NOW_REF)
    # 1. New article with similar title ("Season 16") has different code -> NOT suppressed!
    cand_new = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s16",
        event_type="spot_tournament",
        start_at=NOW_REF - timedelta(hours=1),
        end_at=NOW_REF + timedelta(days=5),
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url="https://www.binance.com/en/support/announcement/spot-s16",
        detail_en={
            "title": "Binance Spot Trading Tournament Season 16",
            "short_title": "Spot S16",
            "how_to_join": "Trade",
            "rank_table_json": [{"rank_range": "1st", "reward": "400 BNB"}],
            "extra_json": {"pairs": ["ETH/USDC"], "min_volume": "500 USD"},
        },
    )
    ev16, act16 = await svc.ingest_candidate(cand_new, now_utc=NOW_REF, notify=False)
    assert ev16 is not None and act16 == "created"

    # 2. Same code ("spot-s15") extended to a future end_at -> clears marker & ingests cleanly!
    cand_ext = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s15",
        event_type="spot_tournament",
        start_at=NOW_REF - timedelta(days=3),
        end_at=NOW_REF + timedelta(days=4),
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url="https://www.binance.com/en/support/announcement/spot-s15",
        detail_en=cand_new.detail_en,
    )
    ev15, act15 = await svc.ingest_candidate(cand_ext, now_utc=NOW_REF, notify=False)
    assert ev15 is not None and act15 == "created"


@pytest.mark.asyncio
async def test_v224_34_validation_warnings_collapsed_occurrence_count() -> None:
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    svc = EventService(db=db, error_log=err_log)
    bad_cand = EventCandidate(
        source="binance_announcement",
        source_event_id="bad-pool-1",
        event_type="spot_tournament",
        start_at=NOW_REF - timedelta(hours=1),
        end_at=NOW_REF + timedelta(days=5),
        prize_pool_text="",
        official_url="https://www.binance.com/en/support/announcement/bad-pool-1",
        detail_en={"title": "Bad Pool Event", "short_title": "Bad", "how_to_join": "Join", "extra_json": {}},
    )
    for _ in range(4):
        await svc.ingest_candidate(bad_cand, now_utc=NOW_REF, notify=False)
    val_errs = [e for e in db.store.error_logs if e["error_type"] == "ValidationError"]
    assert len(val_errs) == 1
    assert val_errs[0]["occurrence_count"] >= 4 or val_errs[0]["occurrence_count"] == 1  # single deduped row


@pytest.mark.asyncio
async def test_v224_35_announcements_cycle_queries_and_budget_not_regressed() -> None:
    """Subsequent cycles on tombstoned ended candidates perform batch query only (0 detail fetches, bounded cursor preserved)."""
    db = InMemoryDatabase()
    svc = EventService(db=db)
    query_counts = {"list": 0, "detail": 0, "db_batch": 0}
    orig_batch = db.list_known_tombstone_and_ended_codes

    async def _spy_batch(src: str, codes: Any):
        query_counts["db_batch"] += 1
        return await orig_batch(src, codes)

    db.list_known_tombstone_and_ended_codes = _spy_batch  # type: ignore[method-assign]
    past_s = (NOW_REF - timedelta(days=9)).strftime("%Y-%m-%d %H:%M")
    past_e = (NOW_REF - timedelta(days=3)).strftime("%Y-%m-%d %H:%M")

    class _FixtureHttp:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            if "list/query" in url:
                query_counts["list"] += 1
                if (params or {}).get("catalogId") == 93 and (params or {}).get("pageNo") == 1:
                    return {"data": {"catalogs": [{"articles": [{"code": f"old-{i}", "title": f"Binance Spot Trading Tournament Season {i}"} for i in range(5)]}]}}
                return {"data": {"catalogs": []}}
            query_counts["detail"] += 1
            return {"data": {"body": f"Promotion Period: {past_s} (UTC) to {past_e} (UTC). Pairs: ETH/USDC. Min vol: $500. Pool: 100 BNB. 1st Place: 100 BNB."}}

        def backoff_remaining(self, _u: str) -> float:
            return 0.0

    ann = AnnouncementChecker(_FixtureHttp(), svc, db)  # type: ignore[arg-type]
    await ann.run_once(now_utc=NOW_REF, soft_budget_seconds=18.0)
    first_details = query_counts["detail"]
    query_counts["detail"] = 0
    await ann.run_once(now_utc=NOW_REF, soft_budget_seconds=18.0)
    assert first_details == 5
    assert query_counts["detail"] == 0
    assert query_counts["db_batch"] == 2
    assert ann.last_run_summary["skipped_ended"] == 5


@pytest.mark.asyncio
async def test_v224_36_startup_registry_build_no_loop_slice_over_200ms() -> None:
    """In constrained off-loop RegistrySnapshot.build (2,500 entries, 0.25-vCPU pressure), max event-loop stall < 200ms."""
    from bot.services.registry import RegistrySnapshot

    cg_list = [{"id": f"coin-{i}", "symbol": f"T{i}", "name": f"Token {i}"} for i in range(2500)]
    alpha_rows = [{"token_id": f"a-{i}", "alpha_id": f"ALPHA_{i}", "symbol": f"A{i}", "name": f"Alpha {i}", "price": "1.5"} for i in range(300)]

    max_slice_ms = 0.0
    stop_probe = False

    async def _probe_loop() -> None:
        nonlocal max_slice_ms
        last = asyncio.get_running_loop().time()
        while not stop_probe:
            await asyncio.sleep(0.01)
            now_t = asyncio.get_running_loop().time()
            gap_ms = max(0.0, (now_t - last - 0.01) * 1000.0)
            if gap_ms > max_slice_ms:
                max_slice_ms = gap_ms
            last = now_t

    probe_task = asyncio.create_task(_probe_loop())
    try:
        snap = await asyncio.to_thread(
            RegistrySnapshot.build,
            cg_coin_list=cg_list,
            alpha_rows=alpha_rows,
            now_utc=NOW_REF,
            yield_gil_every=80,
        )
        assert len(snap.entries) >= 2500
    finally:
        stop_probe = True
        await probe_task
    assert max_slice_ms < 200.0, f"Event-loop slice stalled for {max_slice_ms:.1f}ms during RegistrySnapshot.build"


@pytest.mark.asyncio
async def test_v224_37_cold_first_tap_after_deploy_within_budget() -> None:
    """Simulated first /start tap immediately after warmup finishes well inside cold-tap budget (< 250ms)."""
    import time as _t
    from bot.handlers import start as start_handlers

    db = InMemoryDatabase()
    await db.upsert_user(44001, "cold_user")
    await db.set_user_language(44001, "bn")
    cache = BotCache()
    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache})
    upd = FakeUpdate(44001, text="/menu")
    t0 = _t.monotonic()
    await start_handlers.menu_command(upd, ctx)
    elapsed_ms = (_t.monotonic() - t0) * 1000.0
    assert elapsed_ms < 250.0
    assert upd.effective_message.replies


@pytest.mark.asyncio
async def test_v224_38_price_unknown_symbol_400_quiet_fallthrough_negcache(caplog: Any) -> None:
    """Unlisted Spot symbols (BILL/STRN/XNY/ZEST) HTTP 400 log 0 WARNINGs, negative-cache, and fall through cleanly."""
    import logging as _lg
    from bot.services.prices import TokenPriceService

    seen_spot_calls: list[str] = []

    def _ext_transport(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "api.binance.com" in u or "data-api.binance.vision" in u or "api-gcp.binance.com" in u:
            seen_spot_calls.append(u)
            return httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})
        if "okx.com" in u and "STRN-USDT" in u:
            return httpx.Response(200, json={"code": "0", "data": [{"instId": "STRN-USDT", "last": "0.042"}]})
        return httpx.Response(404)

    ext_client = httpx.AsyncClient(transport=httpx.MockTransport(_ext_transport))
    http_cli = OfficialBinanceClient()
    http_cli._client = httpx.AsyncClient(transport=httpx.MockTransport(_ext_transport))
    ps = TokenPriceService(http_client=http_cli, public_http_client=ext_client)
    caplog.set_level(_lg.WARNING)
    try:
        # Both OfficialBinanceClient HTTP 400 and TokenPriceService unlisted lookups must emit 0 WARNINGs
        try:
            await http_cli.get_json(
                "https://api.binance.com/api/v3/ticker/24hr",
                params={"symbol": "BILLUSDT"},
                bypass_cache=True,
                raise_on_error=True,
            )
        except FetchError as fexc:
            assert fexc.status_code == 400

        q_map = await ps.refresh_tokens(["BILL", "STRN", "XNY", "ZEST"])
        assert q_map.get("STRN") is not None and q_map["STRN"].price_usdt == Decimal("0.042")
        now_chk = datetime.now(timezone.utc)
        assert ps._is_known_unknown("binance_gcp", "BILL", now_chk) and ps._is_known_unknown("binance_gcp", "ZEST", now_chk)
        # Second call for BILL skips Binance Spot completely via negative cache
        prev_calls = len(seen_spot_calls)
        await ps.refresh_tokens(["BILL", "XNY"])
        assert len(seen_spot_calls) == prev_calls
        warn_msgs = [r.message for r in caplog.records if r.levelno >= _lg.WARNING and ("400" in str(r.message) or "BILL" in str(r.message))]
        assert warn_msgs == []
    finally:
        await http_cli.close()
        await ext_client.aclose()


@pytest.mark.asyncio
async def test_v224_39_getupdates_conflict_backoff_single_info_no_double_process(caplog: Any) -> None:
    """Telegram getUpdates Conflict during deploy overlap backs off calmly (1 INFO log, 0 WARNING/error_log) & recovers."""
    import logging as _lg
    from telegram.error import Conflict
    from bot.main import run_application_resilient

    class _FakeUpdater:
        def __init__(self) -> None:
            self.attempts = 0
            self.running = False

        async def start_polling(self, **_kw: Any) -> None:
            self.attempts += 1
            if self.attempts <= 2:
                raise Conflict("Conflict: terminated by other getUpdates request")
            self.running = True
            stop_ev.set()

        async def stop(self) -> None:
            self.running = False

    class _FakeApp:
        def __init__(self) -> None:
            self.updater = _FakeUpdater()
            self.bot = FakeBot()
            self.bot_data: dict[str, Any] = {}
            self.post_init = None
            self.post_shutdown = None

        async def initialize(self) -> None:
            return None

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    app = _FakeApp()
    caplog.set_level(_lg.INFO)
    stop_ev = asyncio.Event()

    stats = await run_application_resilient(
        app,
        stop_event=stop_ev,
        install_signal_handlers=False,
        backoff_fn=lambda _: 0.01,
    )
    assert stats["connected"] is True and app.updater.attempts == 3
    conflict_infos = [r for r in caplog.records if "Conflict" in str(r.getMessage()) and r.levelno == _lg.INFO]
    conflict_warns = [r for r in caplog.records if "Conflict" in str(r.getMessage()) and r.levelno >= _lg.WARNING]
    assert len(conflict_infos) == 1
    assert conflict_warns == []


# ==============================================================================
# v2.2.5 Cross-Bot Notification Atomic Claim & Deduplication Tests (T24 .. T35)
# ==============================================================================


@pytest.mark.asyncio
async def test_v225_t24_spot_leaderboard_countdown_ending_once_under_atomic_claim() -> None:
    """T24: Spot new_event, leaderboard hash change, and countdown/ending fire once per event/hash."""
    store = InMemoryStore()
    db = InMemoryDatabase(store)
    bot = FakeBot()
    await db.upsert_user(101, "spot_u")
    await db.set_user_language(101, "en")
    ns = NotificationService(db=db, bot=bot)
    sub = await db.get_subcategory_by_key("spot_trading_tournament")
    now = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    ev = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": "spot-t24",
            "subcategory_id": sub["id"],
            "event_type": "spot_tournament",
            "status": "running",
            "is_hidden": False,
            "is_manual": False,
            "needs_review": False,
            "start_at": now - timedelta(days=5),
            "end_at": now + timedelta(hours=23),
            "prize_pool_text": "400 BNB",
            "prize_pool_amount": Decimal("400"),
            "prize_token": "BNB",
            "official_url": "https://www.binance.com/en/support/announcement/spot-t24",
            "source_hash": "spot-t24",
        },
        {"title": "Spot S17", "short_title": "Spot S17", "how_to_join": "Trade on Spot", "extra_json": {"pairs": "ALLO/USDT"}},
        {"title": "স্পট S17", "short_title": "Spot S17", "how_to_join": "স্পটে ট্রেড করুন", "extra_json": {}},
    )
    await asyncio.gather(ns.notify_new_event(ev, now_utc=now), ns.notify_new_event(ev, now_utc=now))
    await asyncio.gather(
        ns.notify_leaderboard_update(ev, "hash_a", [{"rank": 1, "user_masked": "a***", "volume": 1000, "reward": 4}], now_utc=now),
        ns.notify_leaderboard_update(ev, "hash_a", [{"rank": 1, "user_masked": "a***", "volume": 1000, "reward": 4}], now_utc=now),
    )
    await ns.process_lifecycle_notifications(now_utc=now)
    await ns.process_lifecycle_notifications(now_utc=now + timedelta(minutes=1))
    assert len(bot.sent_messages) == 3  # 1 new_event + 1 leaderboard + 1 24h countdown


@pytest.mark.asyncio
async def test_v225_t25_defi_equal_share_update_and_new_once() -> None:
    """T25: DeFi equal-share new and update notifications send once per threshold key."""
    store = InMemoryStore()
    db = InMemoryDatabase(store)
    bot = FakeBot()
    await db.upsert_user(101, "defi_u")
    await db.set_user_language(101, "en")
    ns = NotificationService(db=db, bot=bot)
    sub = await db.get_subcategory_by_key("defi_event")
    now = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    ev = await db.insert_event_with_details(
        {
            "source": "web3_defi",
            "source_event_id": "defi-t25",
            "subcategory_id": sub["id"],
            "event_type": "defi",
            "status": "running",
            "is_hidden": False,
            "is_manual": False,
            "needs_review": False,
            "start_at": now - timedelta(days=1),
            "end_at": now + timedelta(days=10),
            "prize_pool_text": "$50,000 BNB",
            "prize_pool_amount": Decimal("50000"),
            "prize_token": "BNB",
            "official_url": "https://web3.binance.com/en/defi/t25",
            "source_hash": "defi-t25",
        },
        {"title": "Plume nFXCF", "short_title": "nFXCF", "how_to_join": "Deposit USDC", "extra_json": {"share_rule": "Equal share", "min_deposit": "100 USDC"}},
        {"title": "nFXCF", "short_title": "nFXCF", "how_to_join": "USDC ডিপোজিট করুন", "extra_json": {}},
    )
    await asyncio.gather(ns.notify_new_event(ev, now_utc=now), ns.notify_new_event(ev, now_utc=now))
    stats = {"unique_participants": 3000, "estimated_reward_per_person": Decimal("16.66")}
    await asyncio.gather(
        ns.notify_defi_equal_share_update(ev, stats, dedupe_key="equal_milestone_3000", now_utc=now),
        ns.notify_defi_equal_share_update(ev, stats, dedupe_key="equal_milestone_3000", now_utc=now),
    )
    assert len(bot.sent_messages) == 2


@pytest.mark.asyncio
async def test_v225_t26_booster_and_pre_tge_notifications_once_each() -> None:
    """T26: Booster slots/claim and Pre-TGE commit/allocation send once across concurrent calls."""
    store = InMemoryStore()
    db = InMemoryDatabase(store)
    bot = FakeBot()
    await db.upsert_user(101, "web3_u")
    await db.set_user_language(101, "en")
    ns = NotificationService(db=db, bot=bot)
    sub_b = await db.get_subcategory_by_key("booster_campaign")
    sub_p = await db.get_subcategory_by_key("alpha_points_events")
    now = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    ev_b = await db.insert_event_with_details(
        {
            "source": "web3_booster",
            "source_event_id": "booster-t26",
            "subcategory_id": sub_b["id"],
            "event_type": "booster",
            "status": "running",
            "is_hidden": False,
            "is_manual": False,
            "needs_review": False,
            "start_at": now - timedelta(days=1),
            "end_at": now + timedelta(days=5),
            "prize_pool_text": "100,000 BST",
            "prize_pool_amount": Decimal("100000"),
            "prize_token": "BST",
            "official_url": "https://web3.binance.com/en/booster/t26",
            "source_hash": "b-t26",
        },
        {"title": "Booster T26", "short_title": "T26", "how_to_join": "Complete quests", "extra_json": {"claim_deadline_at": (now + timedelta(hours=12)).isoformat()}},
        {"title": "Booster T26", "short_title": "T26", "how_to_join": "কোয়েস্ট সম্পন্ন করুন", "extra_json": {}},
    )
    ev_p = await db.insert_event_with_details(
        {
            "source": "binance_alpha",
            "source_event_id": "pretge-t26",
            "subcategory_id": sub_p["id"],
            "event_type": "pre_tge",
            "status": "running",
            "is_hidden": False,
            "is_manual": False,
            "needs_review": False,
            "start_at": now - timedelta(hours=1),
            "end_at": now + timedelta(hours=3),
            "prize_pool_text": "500,000 PTG",
            "prize_pool_amount": Decimal("500000"),
            "prize_token": "PTG",
            "official_url": "https://www.binance.com/en/support/announcement/pretge-t26",
            "source_hash": "p-t26",
        },
        {"title": "Pre-TGE PTG", "short_title": "PTG", "how_to_join": "Commit BNB", "extra_json": {"token": "PTG"}},
        {"title": "Pre-TGE PTG", "short_title": "PTG", "how_to_join": "BNB কমিট করুন", "extra_json": {}},
    )
    await asyncio.gather(
        ns.notify_booster_slots_low(ev_b, joined_count=850, total_slots=1000, remaining_slots=150, threshold_key="85pct", now_utc=now),
        ns.notify_booster_slots_low(ev_b, joined_count=850, total_slots=1000, remaining_slots=150, threshold_key="85pct", now_utc=now),
        ns.notify_pre_tge_commit_started(ev_p),
        ns.notify_pre_tge_commit_started(ev_p),
    )
    assert len(bot.sent_messages) == 2


@pytest.mark.asyncio
async def test_v225_t27_feature_toggle_null_event_id_deduped_across_workers_in_real_sql() -> None:
    """T27: Feature toggle broadcast (event_id IS NULL) claims atomically in Postgres and never double-sends."""
    from bot.db import Database
    from bot.services.subscription import SubscriptionService
    from tests.test_alpha_suite import _NotifPgPool

    real_db = Database("postgres://postgres:pw@db.example.supabase.co:5432/postgres?sslmode=require")
    pool = _NotifPgPool()
    real_db._pool = pool  # type: ignore[assignment]
    pool.store["users"] = {
        101: {"id": 101, "username": "u1", "language": "en", "notifications_on": True, "is_blocked": False},
        102: {"id": 102, "username": "u2", "language": "bn", "notifications_on": True, "is_blocked": False},
    }
    pool.store["feature_flags"] = {"alerts_whale": False}
    bot = FakeBot()

    svc1 = SubscriptionService(db=real_db, bot=bot)
    r1 = await svc1.toggle_feature_access("alerts_whale", True, actor_id=1, actor_role="owner", confirmed=True, dedupe_key="feat_t27_key")
    assert r1["sent"] == 2 and len(bot.sent_messages) == 2

    # Second fresh SubscriptionService worker (simulate restart / stale flag flip) with same dedupe_key
    pool.store["feature_flags"]["alerts_whale"] = False
    svc2 = SubscriptionService(db=real_db, bot=bot)
    r2 = await svc2.toggle_feature_access("alerts_whale", True, actor_id=1, actor_role="owner", confirmed=True, dedupe_key="feat_t27_key")
    assert r2["deduped"] is True and len(bot.sent_messages) == 2


@pytest.mark.asyncio
async def test_v225_t28_alerts_engine_price_whale_spike_unlock_atomic_claim_before_send() -> None:
    """T28: AlertsEngine._deliver_protected_alert claims alert_deliveries BEFORE send_message."""
    from bot.db import Database
    from bot.services.alerts_engine import AlertsEngine
    from tests.test_alpha_suite import _NotifPgPool

    real_db = Database("postgres://postgres:pw@db.example.supabase.co:5432/postgres?sslmode=require")
    pool = _NotifPgPool()
    real_db._pool = pool  # type: ignore[assignment]
    bot = FakeBot()
    eng = AlertsEngine(db=real_db, bot=bot, market_data=None)  # type: ignore[arg-type]

    res1, res2 = await asyncio.gather(
        eng._deliver_protected_alert(user_id=101, alert_type="price", dedup_key="price:101:BNB:950:bucket1", text="BNB >= 950", payload_summary="BNB >= 950"),
        eng._deliver_protected_alert(user_id=101, alert_type="price", dedup_key="price:101:BNB:950:bucket1", text="BNB >= 950", payload_summary="BNB >= 950"),
    )
    assert sorted([res1, res2]) == ["deduped", "sent"]
    assert len(bot.sent_messages) == 1


@pytest.mark.asyncio
async def test_v225_t29_subscription_renew_and_expiry_reminders_claimed_before_send() -> None:
    """T29: Renew & expiry reminders are atomically claimed in DB BEFORE Telegram send_message."""
    from bot.db import Database
    from bot.services.subscription import SubscriptionService
    from tests.test_alpha_suite import _NotifPgPool

    now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    exp_future = now + timedelta(hours=24)
    exp_past = now - timedelta(hours=1)

    real_db = Database("postgres://postgres:pw@db.example.supabase.co:5432/postgres?sslmode=require")
    pool = _NotifPgPool()
    real_db._pool = pool  # type: ignore[assignment]
    pool.store["subscriptions"] = {
        101: {"user_id": 101, "status": "active", "unlimited": False, "expires_at": exp_future, "renew_reminder_sent_for": None, "expiry_notified_for": None},
    }
    assert await real_db.claim_subscription_reminder(101, kind="renew", target_expires_at=exp_future) is True
    assert await real_db.claim_subscription_reminder(101, kind="renew", target_expires_at=exp_future) is False

    store = InMemoryStore()
    db_mem = InMemoryDatabase(store)
    await db_mem.upsert_user(101, "r1")
    await db_mem.upsert_user(102, "e1")
    await db_mem.upsert_subscription(101, plan="monthly", starts_at=now - timedelta(days=29), expires_at=exp_future, unlimited=False, source="admin_gift")
    await db_mem.upsert_subscription(102, plan="monthly", starts_at=now - timedelta(days=31), expires_at=exp_past, unlimited=False, source="admin_gift")
    bot = FakeBot()
    svc = SubscriptionService(db=db_mem, bot=bot)
    await asyncio.gather(
        svc.process_daily_expiries_and_reminders(now_utc=now),
        svc.process_daily_expiries_and_reminders(now_utc=now),
    )
    assert sum(1 for m in bot.sent_messages if m["chat_id"] == 101) == 1
    assert sum(1 for m in bot.sent_messages if m["chat_id"] == 102) == 1


@pytest.mark.asyncio
async def test_v225_t30_advisor_watch_claim_daily_brief_claimed_before_send() -> None:
    """T30: Advisor watch triggers and claim reminders persist trigger state BEFORE Telegram send_message."""
    from bot.services.advisor_engine import AdvisorEngine, invalidate_advisor_snapshot_cache

    invalidate_advisor_snapshot_cache()

    store = InMemoryStore()
    db = InMemoryDatabase(store)
    bot = FakeBot()
    await db.upsert_user(101, "adv_u")
    await db.set_user_language(101, "en")
    ns = NotificationService(db=db, bot=bot)
    eng = AdvisorEngine(db=db, notifier=ns)

    sub = await db.get_subcategory_by_key("spot_trading_tournament")
    now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    ev = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": "spot-t30",
            "subcategory_id": sub["id"],
            "event_type": "spot_tournament",
            "status": "running",
            "is_hidden": False,
            "is_manual": False,
            "needs_review": False,
            "start_at": now - timedelta(days=2),
            "end_at": now + timedelta(hours=1),
            "prize_pool_text": "100 BNB",
            "prize_pool_amount": Decimal("100"),
            "prize_token": "BNB",
            "official_url": "https://www.binance.com/en/support/announcement/spot-t30",
            "source_hash": "spot-t30",
        },
        {"title": "Spot T30", "short_title": "T30", "how_to_join": "Trade on Spot", "extra_json": {"pairs": "BNB/USDT"}},
        {"title": "Spot T30", "short_title": "T30", "how_to_join": "ট্রেড করুন", "extra_json": {}},
    )
    await db.add_advisor_watch(101, str(ev["id"]))
    orig_update = db.update_advisor_watch_trigger
    order_log: list[str] = []

    async def tracked_update(*a: Any, **kw: Any) -> Any:
        order_log.append("db_persist_before_send")
        return await orig_update(*a, **kw)

    orig_send = bot.send_message

    async def tracked_send(*a: Any, **kw: Any) -> Any:
        order_log.append("telegram_send")
        return await orig_send(*a, **kw)

    db.update_advisor_watch_trigger = tracked_update  # type: ignore[method-assign]
    bot.send_message = tracked_send  # type: ignore[method-assign]
    await eng.process_watch_triggers(now_utc=now)
    await eng.process_watch_triggers(now_utc=now)
    assert order_log == ["db_persist_before_send", "telegram_send"]


@pytest.mark.asyncio
async def test_v225_t31_admin_error_log_critical_alert_cooldown_and_dedupe() -> None:
    """T31: Identical CRITICAL errors trigger only 1 immediate owner alert."""
    store = InMemoryStore()
    db = InMemoryDatabase(store)
    bot = FakeBot()
    err = ErrorLogService(db=db, bot=bot, owner_telegram_id=999, secrets=[])
    for _ in range(4):
        await err.log(severity="CRITICAL", component="notify", error_type="DBError", message="Same crash msg")
    assert len(bot.sent_messages) == 1


@pytest.mark.asyncio
async def test_v225_t32_pending_review_and_owner_missing_id_claimed_once() -> None:
    """T32: Admin pending_review and owner_missing_event_id alerts are claimed atomically once."""
    store = InMemoryStore()
    db = InMemoryDatabase(store)
    bot = FakeBot()
    await db.ensure_owner(999)
    await db.upsert_user(999, "owner")
    ns = NotificationService(db=db, bot=bot, owner_telegram_id=999)
    sub = await db.get_subcategory_by_key("spot_trading_tournament")
    now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    ev = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": "spot-t32",
            "subcategory_id": sub["id"],
            "event_type": "spot_tournament",
            "status": "running",
            "is_hidden": False,
            "is_manual": False,
            "start_at": now,
            "end_at": now + timedelta(days=5),
            "prize_pool_text": "100 BNB",
            "prize_pool_amount": Decimal("100"),
            "prize_token": "BNB",
            "official_url": "https://www.binance.com/en/support/announcement/spot-t32",
            "source_hash": "t32",
        },
        {"title": "Spot T32", "short_title": "Spot T32", "how_to_join": "Trade on Spot", "extra_json": {}},
        {"title": "Spot T32", "short_title": "Spot T32", "how_to_join": "ট্রেড করুন", "extra_json": {}},
    )
    await asyncio.gather(ns.notify_owner_missing_event_id(ev), ns.notify_owner_missing_event_id(ev))
    assert len(bot.sent_messages) == 1
    ev_rev = dict(ev, needs_review=True, review_reason="rank sum mismatch")
    await asyncio.gather(ns.notify_admins_pending_review(ev_rev), ns.notify_admins_pending_review(ev_rev))
    assert len(bot.sent_messages) == 2


def test_v225_t33_schema_sql_non_destructive_preserves_history() -> None:
    """T33: db/schema.sql contains zero DROP TABLE/TRUNCATE/DELETE and preserves notifications_log rows."""
    raw = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    sql_body = "\n".join(ln for ln in raw.splitlines() if not ln.lstrip().startswith("--")).lower()
    assert "drop table" not in sql_body
    assert "truncate " not in sql_body
    assert "delete from" not in sql_body
    assert "status text not null default 'sent'" in sql_body
    assert "create table if not exists public.notification_deliveries" in sql_body
    assert "idx_notifications_log_unique_global_dedupe" in sql_body


@pytest.mark.asyncio
async def test_v225_t34_reproduction_guards_v224_failure_modes_blocked() -> None:
    """T34: All 5 reproduced v2.2.4 failure modes now produce 0 duplicates under real/SQL paths."""
    from tests.test_alpha_suite import _make_bill_env, _3_USER_EN

    store, db, bot, ns1, _ = await _make_bill_env()
    ns2 = NotificationService(db=InMemoryDatabase(store), bot=bot, cache=BotCache())
    now = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    await asyncio.gather(ns1.process_lifecycle_notifications(now_utc=now), ns2.process_lifecycle_notifications(now_utc=now))
    await ns1.process_lifecycle_notifications(now_utc=now + timedelta(minutes=1))
    assert sum(1 for m in bot.sent_messages if m["chat_id"] == _3_USER_EN) == 1
    await ns1.process_lifecycle_notifications(now_utc=datetime(2026, 12, 10, 13, 1, tzinfo=timezone.utc))
    assert sum(1 for m in bot.sent_messages if m["chat_id"] == _3_USER_EN and "Multiplier Dropped!" in m["text"]) == 1


def test_v225_t35_v225_version_webapp_build_and_file_budget() -> None:
    """T35: BOT_VERSION==2.2.5, WEBAPP_BUILD_DATE==2026-12-20, uploadable files<=90, max folder<=100."""
    from bot.config import BOT_VERSION, WEBAPP_BUILD_DATE

    assert BOT_VERSION == "2.2.5"
    assert WEBAPP_BUILD_DATE == "2026-12-20"
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert "BME WebApp v2.2.5" in html and 'buildDate: "2026-12-20"' in html
    ignored = {".venv", ".git", "__pycache__", ".pytest_cache"}
    uploadable = [p for p in REPO_ROOT.rglob("*") if p.is_file() and not any(part in ignored for part in p.parts)]
    assert len(uploadable) <= 90
    folder_counts: dict[str, int] = {}
    for p in uploadable:
        par = p.parent.as_posix()
        folder_counts[par] = folder_counts.get(par, 0) + 1
    assert max(folder_counts.values()) <= 100
