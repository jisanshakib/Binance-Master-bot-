"""Tests for 5-minute light leaderboard probe, staggering, block pause, startup catch-up & admin visibility."""

from __future__ import annotations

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

OWNER_ID = 920001
USER_EN = 920010
USER_BN = 920011
NOW = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)
TEST_BOT_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
TEST_DB_URL = (
    "postgresql://postgres.projref:SuperSecretPw"
    "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
)


def _settings(probe_s: int = 300) -> Settings:
    return Settings(
        bot_token=TEST_BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        database_url=TEST_DB_URL,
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
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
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
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")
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
    en_msg = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    bn_msg = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
    assert "👥 After Top 1,000: <b>250 users</b>" in en_msg
    assert "📈 Total volume: <b>$200,000</b>" in en_msg
    assert "🕐 Binance data:" in en_msg and "11:59 Dhaka" in en_msg and "Received" in en_msg
    assert "👥 Top 1,000-এর পরে: <b>২৫০ জন</b>" in bn_msg
    assert "📈 মোট volume: <b>$200,000</b>" in bn_msg
    assert "🕐 Binance data:" in bn_msg and "11:59 Dhaka" in bn_msg and "Update পেয়েছি" in bn_msg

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
    err_svc = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=OWNER_ID, secrets=())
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
        os.environ["BOT_TOKEN"] = TEST_BOT_TOKEN
        os.environ["OWNER_TELEGRAM_ID"] = str(OWNER_ID)
        os.environ["DATABASE_URL"] = TEST_DB_URL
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
    await db1.ensure_owner(OWNER_ID)
    await db1.upsert_user(OWNER_ID, "owner")
    await db1.set_user_language(OWNER_ID, "en")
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
    u_ev = FakeUpdate(OWNER_ID)
    await admin_handlers._show_admin_event_actions(u_ev, ctx, ev["id"])
    ev_txt = u_ev.effective_message.replies[-1]["text"]
    assert "Last probe:" in ev_txt
    assert "Last signal/change:" in ev_txt
    assert "Last full fetch:" in ev_txt
    assert "Next probe:" in ev_txt and "min" in ev_txt

    # Admin stats counts missing Event IDs
    u_stats = FakeUpdate(OWNER_ID)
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
