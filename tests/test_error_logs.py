"""Tests for Admin-Only Error Log System (Reply Keyboard ONLY)."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from bot.checkers.announcements import parse_announcement_to_candidate
from bot.handlers import admin as admin_handlers
from bot.main import handle_global_error
from bot.services.error_log import (
    ErrorLogService,
    format_copy_for_muse,
    format_copy_last_10,
)
from bot.services.events import EventService
from bot.services.notify import NotificationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)
from tests.test_acceptance import NOW_REF, OWNER_ID, SEASON_16_ANNOUNCEMENT

FAKE_BOT_TOKEN = "987654321:AAHSuperSecretTelegramBotToken123456"
FAKE_DB_PASS = "MyUltraSecretSupaPassword99!"
FAKE_DB_URL = f"postgres://postgres:{FAKE_DB_PASS}@db.myproj.supabase.co:5432/postgres?sslmode=require"
FAKE_RPC_KEY = "ALCHEMYSECRETKEY9988776655"
FAKE_RPC_URL = f"https://eth-mainnet.g.alchemy.com/v2/{FAKE_RPC_KEY}"


@pytest.mark.asyncio
async def test_error_logged_with_log_id_severity_component_and_secret_redaction() -> None:
    db = InMemoryDatabase()
    bot = FakeBot()
    err_svc = ErrorLogService(
        db=db,
        bot=bot,
        owner_telegram_id=OWNER_ID,
        secrets=[FAKE_BOT_TOKEN, FAKE_DB_URL, FAKE_DB_PASS, FAKE_RPC_URL, FAKE_RPC_KEY],
    )

    try:
        raise ConnectionError(
            f"Failed connecting to {FAKE_DB_URL} with rpc {FAKE_RPC_URL} "
            f"and bot {FAKE_BOT_TOKEN} password=plainpass123 token=xyzSecret999"
        )
    except ConnectionError as exc:
        entry = await err_svc.log(
            severity="ERROR",
            component="leaderboard",
            error_type="ConnectionError",
            message=str(exc),
            exc=exc,
            event_name="Spot Tournament Season 16",
            bot_action="kept last good snapshot",
            retry_count=1,
            now_utc=datetime(2026, 12, 12, 10, 30, 15, tzinfo=timezone.utc),
        )

    assert entry is not None
    assert re.fullmatch(r"ERR-20261212-\d{4}", entry["log_id"])
    assert entry["severity"] == "ERROR"
    assert entry["component"] == "leaderboard"
    assert "test_error_logs.py" in entry["traceback_short"]

    saved = await db.get_error_log(entry["log_id"])
    assert saved is not None
    for secret in (FAKE_BOT_TOKEN, FAKE_DB_PASS, FAKE_RPC_KEY, "plainpass123", "xyzSecret999"):
        assert secret not in saved["error_message"]
        assert secret not in saved["traceback_short"]

    report = format_copy_for_muse(saved, redactor=err_svc.redactor)
    lines = report.splitlines()
    assert lines[0] == "--- BOT ERROR REPORT ---"
    assert lines[1] == f"Log ID: {entry['log_id']}"
    assert lines[2] == "Time (Dhaka): 2026-12-12 16:30:15"
    assert lines[3] == "Time (UTC): 2026-12-12 10:30:15"
    assert lines[4] == "Severity: ERROR"
    assert lines[5] == "Component: leaderboard"
    assert lines[6] == "Event: Spot Tournament Season 16"
    assert lines[7].startswith("Error: ConnectionError: ")
    assert lines[8].startswith("Traceback: ")
    assert lines[9].startswith("Bot action: kept last good snapshot")
    assert lines[10] == "--- END ---"
    for secret in (FAKE_BOT_TOKEN, FAKE_DB_PASS, FAKE_RPC_KEY):
        assert secret not in report


@pytest.mark.asyncio
async def test_error_logs_auth_non_admin_blocked_admin_view_only_owner_can_clear() -> None:
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")

    await db.upsert_user(8101, "appointed_admin")
    await db.set_user_language(8101, "en")
    await db.add_admin(OWNER_ID, 8101, "appointed_admin")

    await db.upsert_user(8102, "regular_user")
    await db.set_user_language(8102, "en")

    bot = FakeBot()
    err_svc = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID)
    entry = await err_svc.log(
        severity="ERROR",
        component="announcements",
        error_type="TimeoutError",
        message="Binance CMS timed out",
        bot_action="used cache",
    )
    ctx = FakeContext(bot, {"db": db, "error_log": err_svc})

    # 1. Owner sees "🧾 Error Logs" (EN) / "🧾 এরর লগ" (BN)
    u_own = FakeUpdate(OWNER_ID, text="/admin")
    await admin_handlers.admin_command(u_own, ctx)
    assert "🧾 Error Logs" in extract_button_texts(u_own.effective_message.replies[0]["reply_markup"])
    await db.set_user_language(OWNER_ID, "bn")
    u_own_bn = FakeUpdate(OWNER_ID, text="/admin")
    await admin_handlers.admin_command(u_own_bn, ctx)
    assert "🧾 এরর লগ" in extract_button_texts(u_own_bn.effective_message.replies[0]["reply_markup"])
    await db.set_user_language(OWNER_ID, "en")

    # 2. Non-admin typing "🧾 Error Logs" gets Main Menu silently!
    r_norm = await tap_button(8102, "🧾 Error Logs", ctx)
    assert "Binance Events Tracker" in r_norm["text"]
    assert "Error Logs" not in r_norm["text"]

    # 3. Appointed admin CAN view & copy logs, CANNOT see or use Clear logs!
    await admin_handlers.admin_command(FakeUpdate(8101, text="/admin"), ctx)
    r_adm_logs = await tap_button(8101, "🧾 Error Logs", ctx)
    adm_btns = extract_button_texts(r_adm_logs["reply_markup"])
    assert "📋 Copy last 10 errors" in adm_btns
    assert "🗑 Clear logs" not in adm_btns

    # Tap entry -> detail -> Copy for Muse
    entry_btn = next(b for b in adm_btns if entry["log_id"] in b)
    r_det = await tap_button(8101, entry_btn, ctx)
    assert entry["log_id"] in r_det["text"]

    await admin_handlers._copy_error_log_for_muse(FakeUpdate(8101, text="📋 Copy for Muse"), ctx, entry["log_id"])
    assert any(
        m["chat_id"] == 8101 and "--- BOT ERROR REPORT ---" in m["text"]
        for m in bot.sent_messages
    )

    # Admin attempts Clear -> refused with "Only the owner can do that."
    u_adm_clr = FakeUpdate(8101, text="🗑 Clear logs")
    await admin_handlers.handle_admin_action(u_adm_clr, ctx, {}, {"action": "adm_err_clear_ask"})
    assert "Only the owner can do that." in u_adm_clr.effective_message.replies[0]["text"]
    assert len(db.store.error_logs) == 1

    # 4. Owner clears logs with confirmation (✅ Yes)
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    r_own_logs = await tap_button(OWNER_ID, "🧾 Error Logs", ctx)
    assert "🗑 Clear logs" in extract_button_texts(r_own_logs["reply_markup"])
    r_ask = await tap_button(OWNER_ID, "🗑 Clear logs", ctx)
    assert "Clear ALL error logs" in r_ask["text"]
    await tap_button(OWNER_ID, "✅ Yes", ctx)
    assert len(db.store.error_logs) == 0
    assert any(a["action"] == "clear_error_logs" for a in db.store.audit_log)


@pytest.mark.asyncio
async def test_error_dedup_occurrence_count_and_copy_last_10_splitting() -> None:
    db = InMemoryDatabase()
    err_svc = ErrorLogService(db=db, bot=None, owner_telegram_id=OWNER_ID)

    for _ in range(5):
        row = await err_svc.log(
            severity="ERROR",
            component="onchain",
            error_type="RuntimeError",
            message="RPC 429 rate limit exceeded",
            bot_action="rotated to fallback RPC",
        )
    assert len(db.store.error_logs) == 1
    assert row["occurrence_count"] == 5
    assert "(seen 5 times)" in format_copy_for_muse(row)

    for i in range(10):
        await err_svc.log(
            severity="WARNING",
            component="web3",
            error_type="ParseWarning",
            message=f"Vault #{i} parse issue: " + ("detail " * 80),
            bot_action="skipped",
        )
    entries, _ = await db.list_error_logs(filter_key="all", limit=10)
    chunks = format_copy_last_10(entries, max_chunk_len=2000)
    assert len(chunks) >= 2
    for ch in chunks:
        assert len(ch) <= 2000
        assert ch.startswith("--- BOT ERROR REPORT ---")
        assert ch.endswith("--- END ---")
        assert "Log ID: ERR-" in ch


@pytest.mark.asyncio
async def test_critical_notifies_owner_only_not_all_users() -> None:
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.upsert_user(8201, "user_a")
    await db.upsert_user(8202, "user_b")

    bot = FakeBot()
    err_svc = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID)

    await err_svc.log(
        severity="WARNING",
        component="alpha",
        error_type="SlowResponse",
        message="Alpha API took 9s",
        bot_action="used cache",
    )
    assert bot.sent_messages == []

    crit = await err_svc.log(
        severity="CRITICAL",
        component="db",
        error_type="PoolExhausted",
        message="Supabase pool timeout after 30s",
        bot_action="notified owner",
    )
    assert len(bot.sent_messages) == 1
    msg = bot.sent_messages[0]
    assert msg["chat_id"] == OWNER_ID
    assert crit["log_id"] in msg["text"]
    assert "db" in msg["text"]
    assert "🧾 Error Logs" in msg["text"]

    # Repeat same critical -> deduped, no second alert
    await err_svc.log(
        severity="CRITICAL",
        component="db",
        error_type="PoolExhausted",
        message="Supabase pool timeout after 30s",
        bot_action="notified owner",
    )
    assert len(bot.sent_messages) == 1


@pytest.mark.asyncio
async def test_error_log_retention_deletes_old_and_caps_rows() -> None:
    db = InMemoryDatabase()
    err_svc = ErrorLogService(
        db=db,
        bot=None,
        owner_telegram_id=OWNER_ID,
        info_warn_retention_days=14,
        err_crit_retention_days=60,
        max_rows=5,
    )
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)

    await err_svc.log(
        severity="WARNING",
        component="alpha",
        error_type="OldWarn",
        message="old warning",
        now_utc=now - timedelta(days=15),
    )
    w_recent = await err_svc.log(
        severity="WARNING",
        component="alpha",
        error_type="RecentWarn",
        message="recent warning",
        now_utc=now - timedelta(days=5),
    )
    await err_svc.log(
        severity="ERROR",
        component="web3",
        error_type="OldErr",
        message="old error",
        now_utc=now - timedelta(days=65),
    )
    c_recent = await err_svc.log(
        severity="CRITICAL",
        component="db",
        error_type="RecentCrit",
        message="recent crit",
        now_utc=now - timedelta(days=30),
    )

    assert await err_svc.prune_old_logs(now_utc=now) == 2
    assert {r["log_id"] for r in db.store.error_logs} == {
        w_recent["log_id"],
        c_recent["log_id"],
    }

    for i in range(6):
        await err_svc.log(
            severity="ERROR",
            component="announcements",
            error_type=f"BurstErr{i}",
            message=f"burst {i}",
            now_utc=now - timedelta(minutes=6 - i),
        )
    assert await err_svc.prune_old_logs(now_utc=now) == 3
    assert len(db.store.error_logs) == 5


@pytest.mark.asyncio
async def test_db_failure_fallback_global_handler_and_broadcast_403_aggregation() -> None:
    class BrokenLogDB:
        async def upsert_error_log(self, **kwargs: Any) -> Any:
            raise RuntimeError("disk full")

    broken_svc = ErrorLogService(db=BrokenLogDB(), bot=None)
    assert (
        await broken_svc.log(
            severity="ERROR",
            component="db",
            error_type="OperationalError",
            message="connection reset",
        )
        is not None
    )

    db = InMemoryDatabase()
    err_svc = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=OWNER_ID)

    class _FakeErrCtx:
        def __init__(self) -> None:
            self.error = ZeroDivisionError("internal division by zero secret=ABC123")
            self.bot_data = {"db": db, "error_log": err_svc}

    await handle_global_error(None, _FakeErrCtx())
    assert len(db.store.error_logs) == 1
    assert "ABC123" not in db.store.error_logs[0]["error_message"]

    for uid in (8401, 8402, 8403, 8404):
        await db.upsert_user(uid, f"u{uid}")
        await db.set_user_language(uid, "en")
    notifier = NotificationService(
        db=db, bot=FakeBot(blocked_user_ids={8402, 8403, 8404}), error_log=err_svc
    )
    ev_svc = EventService(db=db, notifier=notifier, error_log=err_svc)
    cand = parse_announcement_to_candidate(
        "spot-403-agg",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    await ev_svc.ingest_candidate(cand, now_utc=NOW_REF, notify=True)

    notify_logs = [r for r in db.store.error_logs if r["component"] == "notify"]
    assert len(notify_logs) == 1
    assert "blocked_403=3" in notify_logs[0]["error_message"]
