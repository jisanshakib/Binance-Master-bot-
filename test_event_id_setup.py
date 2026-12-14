"""Tests for Owner Panel Event ID Setup home entry, wrong-ID detection, guided BN/EN flow & security."""

from __future__ import annotations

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

OWNER_ID = 910001
ADMIN_ID = 910002
PUBLIC_ID = 910003
NOW = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)

TEST_BOT_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
TEST_DB_URL = (
    "postgresql://postgres.projref:SuperSecretPw"
    "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
)


def _settings() -> Settings:
    return Settings(
        bot_token=TEST_BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        database_url=TEST_DB_URL,
    )


def _spot_candidate(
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


def _make_growth_paas_rows(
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
    upd = updated_ms if updated_ms is not None else int(NOW.timestamp() * 1000)

    async def _handler(_url: str, body: dict[str, Any]) -> dict[str, Any]:
        rid = int(body["resourceId"])
        page = int(body.get("pageIndex", 1))
        psize = int(body.get("pageSize", 100))
        if rid != resource_id:
            raise FetchError("HTTP error: illegal parameter", status_code=400)
        rows = _make_growth_paas_rows(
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


async def _noop_sleep(_s: float) -> None:
    return None


@pytest.mark.asyncio
async def test_home_button_missing_count_running_first_pagination_and_all_set_state() -> None:
    """Owner home shows missing count BN/EN, lists ONLY missing events running-first, paginates, handles all-set."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    svc = EventService(db=db)

    # Seed 1 already-configured running event (must NOT appear in missing-ID list!)
    ev_with_id, _ = await svc.ingest_candidate(
        _spot_candidate(
            "spot-s15-set",
            season=15,
            start_at=NOW - timedelta(days=3),
            end_at=NOW + timedelta(days=2),
            resource_id=100048550,
        ),
        now_utc=NOW,
        notify=False,
    )

    # Seed 10 missing-ID events: 5 running + 5 upcoming (so pagination > 8 triggers!)
    # Newest start_at first within running, then upcoming newest first
    for i in range(1, 6):
        await svc.ingest_candidate(
            _spot_candidate(
                f"spot-run-s{20 + i}",
                season=20 + i,
                start_at=NOW - timedelta(hours=10 - i),  # S25 is newest running
                end_at=NOW + timedelta(days=3 + i),
                resource_id=None,
            ),
            now_utc=NOW,
            notify=False,
        )
    for i in range(1, 6):
        await svc.ingest_candidate(
            _spot_candidate(
                f"spot-up-s{30 + i}",
                season=30 + i,
                start_at=NOW + timedelta(days=i),  # S35 is newest upcoming
                end_at=NOW + timedelta(days=7 + i),
                resource_id=None,
            ),
            now_utc=NOW,
            notify=False,
        )

    bot = FakeBot()
    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": BotCache(),
            "settings": _settings(),
            "event_service": svc,
        },
    )

    # EN Owner Panel home shows missing count = 10
    u_start = FakeUpdate(OWNER_ID, username="owner", text="/start")
    await start_handlers.start_command(u_start, ctx)
    home_btns = extract_button_texts(u_start.effective_message.replies[-1]["reply_markup"])
    assert "🆔 Event ID Setup (10 missing)" in home_btns

    # Tap -> lists ONLY missing-ID events (S15 must NOT be listed!)
    r_p1 = await tap_button(OWNER_ID, "🆔 Event ID Setup (10 missing)", ctx)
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
    r_p2 = await tap_button(OWNER_ID, "Next ▶️", ctx)
    p2_btns = extract_button_texts(r_p2["reply_markup"])
    event_btns_p2 = [b for b in p2_btns if b.startswith(("🟢", "🟡"))]
    assert len(event_btns_p2) == 2
    assert "◀️ Previous" in p2_btns

    # Switch to Bengali -> badge shows Bengali numerals (১০টি বাকি)
    await db.set_user_language(OWNER_ID, "bn")
    ctx.bot_data["cache"].invalidate_user(OWNER_ID)
    u_bn = FakeUpdate(OWNER_ID, username="owner", text="/start")
    await start_handlers.start_command(u_bn, ctx)
    bn_btns = extract_button_texts(u_bn.effective_message.replies[-1]["reply_markup"])
    assert "🆔 ইভেন্ট আইডি সেটআপ (১০টি বাকি)" in bn_btns

    # All-set state: mark all 10 missing events with IDs -> home button has no missing badge,
    # tapping shows "All Spot Tournaments Have Event IDs" + lists configured events with fetch status
    for ev in list(db.store.events.values()):
        if ev["id"] != ev_with_id["id"]:
            await svc.admin_save_event_id(OWNER_ID, ev["id"], 100050000 + len(ev["source_event_id"]), verified=True)

    await db.set_user_language(OWNER_ID, "en")
    ctx.bot_data["cache"].invalidate_user(OWNER_ID)
    u_all = FakeUpdate(OWNER_ID, username="owner", text="/start")
    await start_handlers.start_command(u_all, ctx)
    all_btns = extract_button_texts(u_all.effective_message.replies[-1]["reply_markup"])
    assert "🆔 Event ID Setup" in all_btns

    r_all = await tap_button(OWNER_ID, "🆔 Event ID Setup", ctx)
    assert "All Spot Tournaments Have Event IDs" in r_all["text"]
    assert "100048550" in r_all["text"]
    assert "not fetched yet" in r_all["text"]


@pytest.mark.asyncio
async def test_guided_flow_bn_and_en_guide_text_landing_link_back_cancel_and_stale_safety() -> None:
    """Guided flow shows BN & EN instructions, landing link, back/cancel, and blocks stale button replay."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    svc = EventService(db=db)

    ev1, _ = await svc.ingest_candidate(
        _spot_candidate(
            "spot-s16-bnb",
            season=16,
            start_at=NOW - timedelta(days=2),
            end_at=NOW + timedelta(days=4),
            landing_url="https://www.binance.com/en/activity/trading-competition/spot-s16-bnb",
        ),
        now_utc=NOW,
        notify=False,
    )
    ev2, _ = await svc.ingest_candidate(
        _spot_candidate(
            "spot-s17-eth",
            season=17,
            start_at=NOW - timedelta(days=1),
            end_at=NOW + timedelta(days=6),
            landing_url="https://www.binance.com/en/activity/trading-competition/spot-s17-eth",
        ),
        now_utc=NOW,
        notify=False,
    )

    http = StubLeaderboardHttp(_make_valid_handler(100048970, total_users=1100))
    lb = LeaderboardChecker(http, db, notifier=None, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))
    ctx = FakeContext(
        FakeBot(),
        {
            "db": db,
            "cache": BotCache(),
            "settings": _settings(),
            "event_service": svc,
            "checkers": {"leaderboard": lb},
        },
    )

    # EN flow
    await start_handlers.start_command(FakeUpdate(OWNER_ID, username="owner", text="/start"), ctx)
    r_list = await tap_button(OWNER_ID, "🆔 Event ID Setup (2 missing)", ctx)
    s16_btn = next(b for b in extract_button_texts(r_list["reply_markup"]) if "S16" in b)
    r_entry = await tap_button(OWNER_ID, s16_btn, ctx)
    assert "Season 16" in r_entry["text"]
    assert "https://www.binance.com/en/activity/trading-competition/spot-s16-bnb" in r_entry["text"]
    assert "Not set yet" in r_entry["text"]
    assert "digits-only" in r_entry["text"]
    assert "📖 How to collect Event ID" in extract_button_texts(r_entry["reply_markup"])
    assert "⬅️ Back" in extract_button_texts(r_entry["reply_markup"])
    assert "❌ Cancel" in extract_button_texts(r_entry["reply_markup"])

    # Open full EN guide
    r_guide = await tap_button(OWNER_ID, "📖 How to collect Event ID", ctx)
    assert "Press <b>F12</b>" in r_guide["text"]
    assert "summary/list" in r_guide["text"]
    assert "Main Reward Pool" in r_guide["text"]
    assert "Payload" in r_guide["text"]
    assert "resourceId" in r_guide["text"]
    assert "Sprint" in r_guide["text"]
    assert "https://www.binance.com/en/activity/trading-competition/spot-s16-bnb" in r_guide["text"]

    # Back from guide returns to entry; Cancel returns to Owner Panel
    r_back_entry = await tap_button(OWNER_ID, "⬅️ Back", ctx)
    assert "Set Event ID" in r_back_entry["text"]
    r_cancel = await tap_button(OWNER_ID, "❌ Cancel", ctx)
    assert "Owner Panel" in r_cancel["text"]

    # BN flow + guide
    await db.set_user_language(OWNER_ID, "bn")
    ctx.bot_data["cache"].invalidate_user(OWNER_ID)
    await start_handlers.start_command(FakeUpdate(OWNER_ID, username="owner", text="/start"), ctx)
    r_list_bn = await tap_button(OWNER_ID, "🆔 ইভেন্ট আইডি সেটআপ (২টি বাকি)", ctx)
    s16_bn_btn = next(b for b in extract_button_texts(r_list_bn["reply_markup"]) if "S16" in b)
    r_entry_bn = await tap_button(OWNER_ID, s16_bn_btn, ctx)
    assert "এখনো সেট করা হয়নি" in r_entry_bn["text"]
    assert "https://www.binance.com/en/activity/trading-competition/spot-s16-bnb" in r_entry_bn["text"]
    r_guide_bn = await tap_button(OWNER_ID, "📖 ইভেন্ট আইডি কোথা থেকে পাবেন", ctx)
    assert "F12" in r_guide_bn["text"]
    assert "summary/list" in r_guide_bn["text"]
    assert "Main Reward Pool" in r_guide_bn["text"]
    assert "Sprint Round" in r_guide_bn["text"]

    # Stale-button safety: submit valid ID for S16 -> reach confirm screen -> capture confirm action,
    # then navigate away to S17 and try replaying the old S16 confirm action -> MUST NOT save!
    await tap_button(OWNER_ID, "🆔 এখন ইভেন্ট আইডি দিন", ctx)
    r_conf = await tap_button(OWNER_ID, "100048970", ctx)
    assert "✅ নিশ্চিত ও সেভ করুন" in extract_button_texts(r_conf["reply_markup"])
    sess_s16 = await db.get_user_session(OWNER_ID)
    stale_confirm_action = dict(sess_s16["button_map"]["✅ নিশ্চিত ও সেভ করুন"])

    # Navigate to S17 (replaces session state & token)
    await tap_button(OWNER_ID, "❌ বাতিল", ctx)
    s17_btn = next(b for b in extract_button_texts(r_list_bn["reply_markup"]) if "S17" in b)
    await admin_handlers._show_event_id_entry(FakeUpdate(OWNER_ID), ctx, ev2["id"])
    sess_s17 = await db.get_user_session(OWNER_ID)

    # Replay stale confirm button for S16 while on S17 -> rejected, neither S16 nor S17 saved!
    u_stale = FakeUpdate(OWNER_ID, text="✅ নিশ্চিত ও সেভ করুন")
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
        "start_at": NOW - timedelta(days=2),
        "end_at": NOW + timedelta(days=5),
    }
    det = {"extra_json": {"min_volume": "500 USD"}}
    upd_ok_ms = int((NOW - timedelta(minutes=15)).timestamp() * 1000)

    # 2. HTTP 400 illegal parameter -> WRONG
    async def _h_illegal(_u: str, _b: dict[str, Any]) -> dict[str, Any]:
        raise FetchError("HTTP error: illegal parameter", status_code=400)

    res_ill = await probe_leaderboard_resource_id(StubLeaderboardHttp(_h_illegal), 999999999, ev, det, now_utc=NOW)
    assert res_ill.outcome == "wrong"
    assert res_ill.reason_code == "http_illegal_param"

    # 3. Empty data -> WRONG
    async def _h_empty(_u: str, _b: dict[str, Any]) -> dict[str, Any]:
        return {"success": True, "data": {}}

    res_empty = await probe_leaderboard_resource_id(StubLeaderboardHttp(_h_empty), 999999998, ev, det, now_utc=NOW)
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
                    "data": _make_growth_paas_rows(100048970, 50, row_resource_id_override=100099999),
                },
            },
        }

    res_mis = await probe_leaderboard_resource_id(StubLeaderboardHttp(_h_mismatch), 100048970, ev, det, now_utc=NOW)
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

    res_zero = await probe_leaderboard_resource_id(StubLeaderboardHttp(_h_zero), 100048970, ev, det, now_utc=NOW)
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
                "resourceSummaryList": {"total": 500, "data": _make_growth_paas_rows(100048970, 50)},
            },
        }

    res_stale = await probe_leaderboard_resource_id(StubLeaderboardHttp(_h_stale), 100048970, ev, det, now_utc=NOW)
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
                    "data": _make_growth_paas_rows(100048971, 20, sprint_top5_only=True),
                },
            },
        }

    res_sprint = await probe_leaderboard_resource_id(
        StubLeaderboardHttp(_h_sprint),
        100048971,
        ev,
        det,
        known_main_ids={100048970: "Spot Tournament S16"},
        now_utc=NOW,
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
                    "data": _make_growth_paas_rows(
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
        now_utc=NOW,
    )
    assert res_cc.outcome == "warning"
    assert "top_vol_below_min" in res_cc.warning_codes
    assert "volumes_not_descending" in res_cc.warning_codes

    # 9. Blocked probe (429 / 403 / 202 / network) != wrong ID AND logs to Error Logs
    db = InMemoryDatabase()
    err_svc = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=OWNER_ID, secrets=())
    for code in (429, 403, 202, None):
        async def _h_blocked(_u: str, _b: dict[str, Any], _c: int | None = code) -> dict[str, Any]:
            raise FetchError(f"Blocked {_c}", status_code=_c)

        res_blk = await probe_leaderboard_resource_id(
            StubLeaderboardHttp(_h_blocked),
            100048970,
            ev,
            det,
            now_utc=NOW,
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
        now_utc=NOW,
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
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(PUBLIC_ID, "public_user")
    await db.set_user_language(PUBLIC_ID, "en")

    bot = FakeBot()
    cache = BotCache()
    err_svc = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID, secrets=())
    notifier = NotificationService(
        db=db, bot=bot, cache=cache, error_log=err_svc, owner_telegram_id=OWNER_ID
    )
    svc = EventService(db=db, notifier=notifier, cache=cache, error_log=err_svc)

    # Ingest TWO new Spot Tournaments WITHOUT Event IDs -> owner alert fires with deep-link button!
    ev16, _ = await svc.ingest_candidate(
        _spot_candidate(
            "spot-s16-live",
            season=16,
            start_at=NOW - timedelta(days=2),
            end_at=NOW + timedelta(days=4),
        ),
        now_utc=NOW,
        notify=True,
    )
    ev17, _ = await svc.ingest_candidate(
        _spot_candidate(
            "spot-s17-live",
            season=17,
            start_at=NOW - timedelta(days=1),
            end_at=NOW + timedelta(days=6),
        ),
        now_utc=NOW,
        notify=True,
    )

    owner_alerts = [
        m for m in bot.sent_messages
        if m["chat_id"] == OWNER_ID and "Needs Event ID" in m["text"]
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
        updated_ms=int((NOW - timedelta(minutes=10)).timestamp() * 1000),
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
        sleep_fn=_noop_sleep,
        page_delay_range=(0.0, 0.0),
    )
    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "settings": _settings(),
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
    await start_handlers.start_command(FakeUpdate(OWNER_ID, username="owner", text="/start"), ctx)
    r_list = await tap_button(OWNER_ID, "🆔 Event ID Setup (2 missing)", ctx)
    s16_btn = next(b for b in extract_button_texts(r_list["reply_markup"]) if "S16" in b)
    await tap_button(OWNER_ID, s16_btn, ctx)

    # 1. Bad format -> instant reply, nothing saved, still on input screen
    r_bad_fmt = await tap_button(OWNER_ID, "not-a-number", ctx)
    assert "digits only" in r_bad_fmt["text"]
    assert extract_resource_id_from_event(await db.get_event(ev16["id"]), await db.get_event_detail(ev16["id"], "en")) is None

    # 2. Wrong ID -> instant notification + Retry & Guide buttons, NOTHING saved
    r_wrong = await tap_button(OWNER_ID, "999999999", ctx)
    assert "This Event ID looks wrong" in r_wrong["text"]
    assert "Please check and try another ID" in r_wrong["text"]
    wrong_btns = extract_button_texts(r_wrong["reply_markup"])
    assert "🔄 Try Another ID" in wrong_btns
    assert "📖 How to collect Event ID" in wrong_btns
    assert extract_resource_id_from_event(await db.get_event(ev16["id"]), await db.get_event_detail(ev16["id"], "en")) is None

    # 3. Tap Retry -> returns to ID entry for SAME event (S16)
    r_retry = await tap_button(OWNER_ID, "🔄 Try Another ID", ctx)
    assert "Season 16" in r_retry["text"]

    # 4. Blocked probe (429) -> says verification could NOT complete (NOT wrong ID), logged in Error Logs
    mode["blocked"] = True
    r_blk = await tap_button(OWNER_ID, "100048970", ctx)
    assert "Verification Could Not Complete" in r_blk["text"]
    assert "NOT marked as wrong ID" in r_blk["text"]
    assert "🔄 Retry Verification" in extract_button_texts(r_blk["reply_markup"])
    assert "⚠️ Save as Unverified" in extract_button_texts(r_blk["reply_markup"])
    assert any(e["component"] == "leaderboard" for e in db.store.error_logs)

    # 5. Unblock & tap Retry Verification -> valid probe summary + Confirm before save (NOT saved yet!)
    mode["blocked"] = False
    r_conf = await tap_button(OWNER_ID, "🔄 Retry Verification", ctx)
    assert "Live Probe Passed" in r_conf["text"]
    assert "1,250" in r_conf["text"]
    assert "$500,000" in r_conf["text"]
    assert "DIFFERENT tournament" in r_conf["text"]
    assert "✅ Confirm & Save" in extract_button_texts(r_conf["reply_markup"])
    # Still not saved before confirm!
    assert extract_resource_id_from_event(await db.get_event(ev16["id"]), await db.get_event_detail(ev16["id"], "en")) is None

    # 6. Confirm & Save -> saves + locks field, fetches FULL leaderboard (13 pages), updates Spot card,
    #    logs audit, and shows Next missing event button (S17)!
    r_done = await tap_button(OWNER_ID, "✅ Confirm & Save", ctx)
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
    r_s17_entry = await tap_button(OWNER_ID, next_btn, ctx)
    assert "Season 17" in r_s17_entry["text"]
    mode["blocked"] = True
    await tap_button(OWNER_ID, "100048970", ctx)
    r_unv = await tap_button(OWNER_ID, "⚠️ Save as Unverified", ctx)
    assert "Saved as Unverified" in r_unv["text"]
    det17_en = await db.get_event_detail(ev17["id"], "en")
    assert det17_en["extra_json"]["leaderboard_resource_id"] == 100048970
    assert det17_en["extra_json"]["leaderboard_resource_id_verified"] is False


@pytest.mark.asyncio
async def test_edit_details_leaderboard_resource_id_uses_same_guided_flow_and_appointed_admin_allowed() -> None:
    """Edit Details -> Leaderboard Resource ID routes through the same guided validation & appointed admin can use setup."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.add_admin(OWNER_ID, ADMIN_ID, "helper_admin")
    await db.upsert_user(ADMIN_ID, "helper_admin")
    await db.set_user_language(ADMIN_ID, "en")

    svc = EventService(db=db)
    ev, _ = await svc.ingest_candidate(
        _spot_candidate(
            "spot-s18-edit",
            season=18,
            start_at=NOW - timedelta(days=1),
            end_at=NOW + timedelta(days=5),
        ),
        now_utc=NOW,
        notify=False,
    )
    http = StubLeaderboardHttp(_make_valid_handler(100049100, total_users=1050))
    lb = LeaderboardChecker(http, db, notifier=None, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))
    ctx = FakeContext(
        FakeBot(),
        {
            "db": db,
            "cache": BotCache(),
            "settings": _settings(),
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
