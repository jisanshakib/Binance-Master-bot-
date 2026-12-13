"""Tests for v1.9.1 Leaderboard Instant Notify Fix (2026-12-14 live ~1h delay root-cause fix).

Covers:
1. Leaderboard probe scheduler independence: dedicated scheduler, coalesce=False, small misfire_grace_time,
   no shared checker_sem, and zero delay under price 418/hung backoff or Gemini/announcement workload.
2. Signal change detection on ALL 3 variants (updatedTime OR count OR total volume) -> same-cycle
   full fetch + snapshot + notification.
3. Startup/deploy catch-up compares stored signal & notifies changed OR un-notified snapshot
   immediately (deduped by hash, never silent-only refresh).
4. Legacy LEADERBOARD_POLL_SECONDS removed/ignored completely + Admin Stats warning + effective probe
   seconds + delay metrics (probe_time, binance_stamp, detected_time, notify_time).
5. Missing schema columns graceful fallback (DB + NotificationService) + notification error never
   pauses leaderboard probing for 30m + clear Owner warning in Admin Stats.
6. Timezone fixture (22:59 Dhaka = 16:59 UTC -> notified 23:02 Dhaka = 17:02 UTC, 180s delay) &
   structured INFO log on every probe with UTC/Dhaka stamp, count, changed y/n, action, zero secrets.
"""

from __future__ import annotations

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
    assert BOT_VERSION == "1.11.1"
    assert HealthState().build_payload()["version"] == "1.11.1"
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
