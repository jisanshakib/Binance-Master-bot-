"""Regression & optimization verification tests for v1.5.0 (performance, bounds, bugfixes)."""

from __future__ import annotations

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

OWNER_ID = 9001
NOW_REF = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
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
        start_at=NOW_REF - timedelta(days=1),
        end_at=NOW_REF + timedelta(days=status_offset_days, hours=idx),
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
    ts = NOW_REF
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
        ev, _ = await svc.ingest_candidate(_make_spot_candidate(i), now_utc=NOW_REF, notify=False)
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
    await raw_db.ensure_owner(OWNER_ID)
    await raw_db.upsert_user(OWNER_ID, "owner")
    await raw_db.set_user_language(OWNER_ID, "en")

    svc = EventService(db=raw_db, cache=cache)
    for i in range(1, 21):
        await svc.ingest_candidate(_make_spot_candidate(i), now_utc=NOW_REF, notify=False)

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
    await admin_handlers._show_admin_stats(FakeUpdate(OWNER_ID), ctx)
    # Previously 87 DB reads for 20 events; now <= 10 reads total regardless of event count!
    assert db.reads <= 10, f"N+1 regression in _show_admin_stats: {db.reads} DB reads"


@pytest.mark.asyncio
async def test_broadcast_batch_prefetches_user_sessions() -> None:
    """Broadcast prefetches sessions per batch (1 query per batch, not 1 per user) and preserves keyboards."""
    raw_db = InMemoryDatabase()
    db = _ReadCounterDB(raw_db)
    cache = BotCache()
    svc = EventService(db=raw_db, cache=cache)
    ev, _ = await svc.ingest_candidate(_make_spot_candidate(1), now_utc=NOW_REF, notify=False)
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

    ev, _ = await svc.ingest_candidate(_make_spot_candidate(1), now_utc=NOW_REF, notify=False)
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

    ev, _ = await svc.ingest_candidate(_make_spot_candidate(1), now_utc=NOW_REF, notify=False)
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
    assert BOT_VERSION == "1.17.0"
    assert HealthState().build_payload()["version"] == "1.17.0"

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
        owner_telegram_id=OWNER_ID,
        database_url="postgresql://postgres.ref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
    )
    app = build_application(settings)
    assert app is not None
