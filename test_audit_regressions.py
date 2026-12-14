"""Regression tests proving every bug found during the Final Full Check + Bugfix."""

from __future__ import annotations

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

        # 2. Alpha 503/404 -> consecutive_failures >= 1 + error_log
        alpha = AlphaChecker(http_503, svc, db, error_log=err_log)
        await alpha.run_once()
        assert db.store.checker_state["alpha"]["consecutive_failures"] >= 1
        assert db.store.checker_state["alpha"]["last_error"] is not None
        assert any(e["component"] == "alpha" for e in db.store.error_logs)

        # 3. Web3 503/404 -> consecutive_failures >= 1 + error_log
        web3 = Web3Checker(http_503, svc, db, error_log=err_log)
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
    """Boundary tests: 7-day ended cutoff (6d23h vs 7d01h), UTC->Dhaka midnight, lifecycle error logging."""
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

    for eid, hours_ago in (("ended-6d23h", 7 * 24 - 1), ("ended-7d01h", 7 * 24 + 1)):
        c = EventCandidate(
            source="binance_web3_defi",
            source_event_id=eid,
            event_type="defi",
            start_at=NOW_REF - timedelta(days=20),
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
    assert "ended-6d23h" in vis_ids
    assert "ended-7d01h" not in vis_ids
    # Never auto-deleted from DB!
    assert await db.get_event_by_source("binance_web3_defi", "ended-7d01h") is not None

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
