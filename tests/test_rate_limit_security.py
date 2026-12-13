"""Tests for v1.10.0 Rate Limit Security (owner locked 2026-12-14, 20 actions/min).

Covers:
1. 20 actions/min fully normal (zero warnings), 21st action pauses user for 1 minute.
2. Escalation ladder: 1 min -> 5 min -> 30 min -> 24 hours.
3. Single polite BN/EN notice per pause (subsequent actions during pause silently ignored; no spam replies).
4. Violation count decay after 24h clean resets escalation back to 1 minute.
5. 24h penalty triggers Owner alert with user_id, username (if known), violation_count, ZERO secrets.
6. Owner + appointed admins completely exempt (server-side ID check).
7. Bounded memory (idle eviction + hard cap on both sliding buckets and penalties).
8. DB persistence across restart (hydrate_penalties keeps active pauses/escalations alive).
9. Notifications to a paused user remain unaffected; Admin Stats shows currently paused & penalties today.
10. Schema SQL v1.10.0 idempotency & BOT_VERSION bump.
"""

from __future__ import annotations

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
OWNER_ID = 800001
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

    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "the_owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(ADMIN_ID, "appointed_adm")
    await db.set_user_language(ADMIN_ID, "en")
    await db.add_admin(OWNER_ID, ADMIN_ID, "appointed_adm")

    await db.upsert_user(USER_BN, "bn_flooder")
    await db.set_user_language(USER_BN, "bn")
    await db.upsert_user(USER_EN, "en_flooder")
    await db.set_user_language(USER_EN, "en")

    settings = Settings(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
        owner_telegram_id=OWNER_ID,
        database_url="postgresql://postgres.projref:supersecretpw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
    )
    error_log = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID, secrets=settings.secrets_for_redaction())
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
    for uid in (OWNER_ID, ADMIN_ID):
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

    owner_alerts = [m for m in bot.sent_messages if m["chat_id"] == OWNER_ID and "24h" in m["text"]]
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
    upd_en = FakeUpdate(OWNER_ID)
    await admin_handlers._show_admin_stats(upd_en, ctx_stats)
    stats_en = upd_en.effective_message.replies[-1]["text"]
    assert "Rate limit: currently paused <b>1</b> | penalties today <b>5</b>" in stats_en

    await db_restarted.set_user_language(OWNER_ID, "bn")
    upd_bn = FakeUpdate(OWNER_ID)
    await admin_handlers._show_admin_stats(upd_bn, ctx_stats)
    stats_bn = upd_bn.effective_message.replies[-1]["text"]
    assert "রেট লিমিট: বর্তমানে পজ <b>1</b> জন | আজকের পেনাল্টি <b>5</b>টি" in stats_bn


# ---------------------------------------------------------------------------
# 3. Bounded Memory (Idle Eviction & Hard Cap) + Schema SQL v1.10.0 Audit
# ---------------------------------------------------------------------------


def test_rate_limiter_bounded_memory_and_schema_v110() -> None:
    """Verify idle eviction + hard cap keep both _buckets and _penalties strictly bounded, and db/schema.sql v1.10.0 is idempotent."""
    assert BOT_VERSION == "1.11.1"
    assert HealthState().build_payload()["version"] == "1.11.1"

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
    assert "Schema Version : 1.11.1" in raw_sql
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
