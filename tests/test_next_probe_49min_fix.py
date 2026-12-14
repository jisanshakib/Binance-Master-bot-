"""Regression tests for v1.4.6 "Next probe ~49 min" & restart snapshot-restore bugfix.

Verifies:
1. Legacy LEADERBOARD_POLL_SECONDS=3600 cannot silently hijack the 5-min light probe.
2. Price-source 60-min 418/403 block rest is completely isolated from leaderboard probe
   scheduling and Admin "Next probe" display (normal next probe <= 6 min with stagger).
3. Actual scheduled next-run time + stagger offset is shown with Dhaka clock time + in ~X min (BN + EN).
4. Leaderboard's OWN pause (403/418/429) shows paused + reason + Dhaka resume time (BN + EN),
   never bare minutes, and clears cleanly once a probe succeeds.
5. After restart, Admin "Last full fetch" & "Last signal/change" restore from DB snapshot
   (including after an unchanged startup probe) and explain honestly if no snapshot exists.
6. BOT_VERSION == "1.4.6".
"""

from __future__ import annotations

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

OWNER_ID = 946001
TEST_BOT_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij"
TEST_DB_URL = "postgresql://postgres.projref:pass@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
NOW = datetime(2026, 12, 13, 6, 0, 0, tzinfo=timezone.utc)  # 12:00 Dhaka (দুপুর ১২:০০)


def _spot_cand(slug: str, rid: int | None = 100048970, token: str = "BNB") -> EventCandidate:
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
        start_at=NOW - timedelta(days=2),
        end_at=NOW + timedelta(days=4),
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


async def _noop_sleep(_s: float) -> None:
    return None


def test_legacy_leaderboard_poll_seconds_3600_cannot_hijack_5min_light_probe_and_version_146() -> None:
    """Legacy LEADERBOARD_POLL_SECONDS=3600 must NOT turn the 5-min light probe into a 60-min probe."""
    assert BOT_VERSION == "1.14.0"
    assert HealthState().build_payload()["version"] == "1.14.0"

    keys = (
        "BOT_TOKEN",
        "OWNER_TELEGRAM_ID",
        "DATABASE_URL",
        "LEADERBOARD_PROBE_SECONDS",
        "LEADERBOARD_POLL_SECONDS",
    )
    old = {k: os.environ.get(k) for k in keys}
    try:
        os.environ["BOT_TOKEN"] = TEST_BOT_TOKEN
        os.environ["OWNER_TELEGRAM_ID"] = str(OWNER_ID)
        os.environ["DATABASE_URL"] = TEST_DB_URL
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
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")

    svc = EventService(db=db)
    ev1, _ = await svc.ingest_candidate(_spot_cand("spot-s16-iso1", 100048970), now_utc=NOW, notify=False)
    ev2, _ = await svc.ingest_candidate(_spot_cand("spot-s16-iso2", 100048971), now_utc=NOW, notify=False)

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
            sleep_fn=_noop_sleep,
            page_delay_range=(0.0, 0.0),
        )
        # Simulate APScheduler next cycle exactly 5 min from NOW
        lb.set_next_cycle_provider(lambda: NOW + timedelta(minutes=5))

        summary = await lb.run_probe_cycle(stagger=True, now_utc=NOW)
        assert summary["probed"] == 2
        assert summary["errors"] == 0
        # Confirm Binance GCP price source REALLY IS in 60-min block rest!
        assert price_svc.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=NOW) > 3500.0

        # Next probe for BOTH events MUST be <= 6 min (5 min + stagger <= 60s), NOT paused, NOT ~49-60 min!
        for ev in (ev1, ev2):
            det = await db.get_event_detail(ev["id"], "en")
            snap = await db.get_latest_leaderboard(ev["id"])
            st = lb.get_probe_status(ev["id"], event=ev, detail=det, snapshot=snap, now_utc=NOW)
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
        u_en = FakeUpdate(OWNER_ID)
        await admin_handlers._show_admin_event_actions(u_en, ctx, ev1["id"])
        txt_en = u_en.effective_message.replies[-1]["text"]
        assert "Next probe:" in txt_en
        m_en = re.search(r"Next probe: <b>\d{2}:\d{2} Dhaka \(in ~(\d+) min\)</b>", txt_en)
        assert m_en is not None, txt_en
        assert 1 <= int(m_en.group(1)) <= 6
        assert "paused" not in txt_en.lower()

        await db.set_user_language(OWNER_ID, "bn")
        u_bn = FakeUpdate(OWNER_ID)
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
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")

    svc = EventService(db=db)
    ev, _ = await svc.ingest_candidate(_spot_cand("spot-s16-own-pause", 100048970), now_utc=NOW, notify=False)

    async def _lb_429(_url: str, _body: dict[str, Any]) -> dict[str, Any]:
        raise FetchError("HTTP 429 from www.binance.com:/bapi/growth/...", status_code=429)

    lb = LeaderboardChecker(
        _StubLbHttp(_lb_429),
        db,
        notifier=None,
        probe_interval_seconds=300,
        probe_block_pause_seconds=1800.0,
        sleep_fn=_noop_sleep,
    )
    res = await lb.probe_event(ev, now_mono=1000.0, now_utc=NOW)
    assert res == "blocked_paused"

    det = await db.get_event_detail(ev["id"], "en")
    st = lb.get_probe_status(ev["id"], event=ev, detail=det, now_mono=1060.0, now_utc=NOW + timedelta(minutes=1))
    assert st["paused"] is True
    assert st["pause_reason"] == "HTTP 429"
    assert st["paused_remaining_minutes"] == 29
    # Resume time = NOW + 30 min = 06:30 UTC == 12:30 Dhaka
    assert st["paused_until_at"] == (NOW + timedelta(minutes=30)).isoformat()

    # Check Admin EN and BN output show reason + Dhaka resume clock time (not bare minutes!)
    # Override monotonic inside get_probe_status via real-clock probe for handler check
    await lb.probe_event(ev, now_utc=NOW)
    # Trigger fresh real-time pause
    lb._probe_paused_until_mono.clear()
    await lb.probe_event(ev, now_utc=NOW)

    ctx = FakeContext(FakeBot(), {"db": db, "cache": BotCache(), "checkers": {"leaderboard": lb}})
    u_en = FakeUpdate(OWNER_ID)
    await admin_handlers._show_admin_event_actions(u_en, ctx, ev["id"])
    txt_en = u_en.effective_message.replies[-1]["text"]
    assert "paused (HTTP 429)" in txt_en
    assert "resumes 12:30 Dhaka" in txt_en
    assert "(in ~30 min)" in txt_en

    await db.set_user_language(OWNER_ID, "bn")
    u_bn = FakeUpdate(OWNER_ID)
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
    await db1.ensure_owner(OWNER_ID)
    await db1.upsert_user(OWNER_ID, "owner")
    await db1.set_user_language(OWNER_ID, "en")

    svc1 = EventService(db=db1)
    ev_with_snap, _ = await svc1.ingest_candidate(_spot_cand("spot-s16-with-snap", 100048970), now_utc=NOW, notify=False)
    ev_no_snap, _ = await svc1.ingest_candidate(_spot_cand("spot-s16-no-snap", 100048972), now_utc=NOW, notify=False)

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

    lb1 = LeaderboardChecker(_StubLbHttp(_h_v1), db1, notifier=None, sleep_fn=_noop_sleep, page_delay_range=(0.0, 0.0))
    assert await lb1.probe_event(ev_with_snap, now_utc=snap_utc) == "updated"
    assert len(store.leaderboard_snapshots) == 1
    # Pin stored snapshot fetched_at deterministically to 03:59 UTC (09:59 Dhaka)
    store.leaderboard_snapshots[0]["fetched_at"] = snap_utc

    # Worker 2 restarts fresh (EMPTY in-memory _probe_meta & _fetch_meta!) on SAME DB store
    db2 = InMemoryDatabase(store)
    lb2 = LeaderboardChecker(_StubLbHttp(_h_v1), db2, notifier=None, probe_interval_seconds=300, sleep_fn=_noop_sleep)
    lb2.set_next_cycle_provider(lambda: NOW + timedelta(minutes=4))

    # 1. Even BEFORE startup probe runs, get_probe_status restores stored snapshot times from DB!
    det_en = await db2.get_event_detail(ev_with_snap["id"], "en")
    snap_db = await db2.get_latest_leaderboard(ev_with_snap["id"])
    st_before = lb2.get_probe_status(ev_with_snap["id"], event=ev_with_snap, detail=det_en, snapshot=snap_db, now_utc=NOW)
    assert st_before["last_fetch_at"] == snap_utc.isoformat()
    assert st_before["last_fetch_status"] == "stored_snapshot"
    assert st_before["last_fetch_restored"] is True
    assert st_before["last_signal_at"] == snap_utc.isoformat()
    assert st_before["last_signal_restored"] is True
    assert st_before["next_probe_in_minutes"] == 4

    # 2. Startup probe runs and returns UNCHANGED -> stored snapshot time stays visible as Last full fetch!
    assert await lb2.probe_event(ev_with_snap, now_utc=NOW) == "unchanged"
    # Admin handler uses the real clock -> point scheduler provider at real now + 4 min
    lb2.set_next_cycle_provider(lambda: datetime.now(timezone.utc) + timedelta(minutes=4))

    ctx = FakeContext(FakeBot(), {"db": db2, "cache": BotCache(), "checkers": {"leaderboard": lb2}})
    u_en = FakeUpdate(OWNER_ID)
    await admin_handlers._show_admin_event_actions(u_en, ctx, ev_with_snap["id"])
    txt_en = u_en.effective_message.replies[-1]["text"]
    assert "Last probe: <code>12:00 Dhaka (unchanged)</code>" in txt_en
    assert "Last signal/change: <code>09:59 Dhaka (from DB snapshot)</code>" in txt_en
    assert "Last full fetch: <code>stored snapshot (09:59 Dhaka)</code>" in txt_en
    assert re.search(r"Next probe: <b>\d{2}:\d{2} Dhaka \(in ~[45] min\)</b>", txt_en), txt_en
    assert "not fetched yet" not in txt_en
    assert "none yet" not in txt_en

    # BN check for restored snapshot
    await db2.set_user_language(OWNER_ID, "bn")
    u_bn = FakeUpdate(OWNER_ID)
    await admin_handlers._show_admin_event_actions(u_bn, ctx, ev_with_snap["id"])
    txt_bn = u_bn.effective_message.replies[-1]["text"]
    assert "সর্বশেষ লাইট প্রোব: <code>দুপুর ১২:০০ Dhaka (পরিবর্তন নেই)</code>" in txt_bn
    assert "সর্বশেষ পরিবর্তন/সিগন্যাল: <code>সকাল ৯:৫৯ Dhaka (DB স্ন্যাপশট থেকে)</code>" in txt_bn
    assert "সর্বশেষ পূর্ণ লিডারবোর্ড ফেচ: <code>সংরক্ষিত স্ন্যাপশট (সকাল ৯:৫৯ Dhaka)</code>" in txt_bn
    assert re.search(r"পরবর্তী প্রোব: <b>\S+ \S+ Dhaka \(~[৪৫] মিনিটে\)</b>", txt_bn), txt_bn

    # 3. Event with NO DB snapshot explains honestly (EN + BN)
    await db2.set_user_language(OWNER_ID, "en")
    u_empty = FakeUpdate(OWNER_ID)
    await admin_handlers._show_admin_event_actions(u_empty, ctx, ev_no_snap["id"])
    txt_empty = u_empty.effective_message.replies[-1]["text"]
    assert "Last signal/change: <code>no snapshot yet</code>" in txt_empty
    assert "Last full fetch: <code>no full fetch yet</code>" in txt_empty
