"""Dedicated tests for Reply-Keyboard conversion (§6 of Change Request)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from telegram import ReplyKeyboardMarkup

from bot.cache import BotCache
from bot.checkers.announcements import parse_announcement_to_candidate
from bot.handlers import admin as admin_handlers
from bot.handlers import start as start_handlers
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    InMemoryStore,
    extract_button_texts,
    tap_button,
)
from tests.test_acceptance import NOW_REF, OWNER_ID, SEASON_16_ANNOUNCEMENT


def test_zero_inline_buttons_in_bot_codebase() -> None:
    bot_dir = Path(__file__).resolve().parent.parent / "bot"
    for py_file in bot_dir.rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert "InlineKeyboardMarkup" not in src, f"Found InlineKeyboardMarkup in {py_file}"
        assert "InlineKeyboardButton" not in src, f"Found InlineKeyboardButton in {py_file}"
        assert "CallbackQueryHandler" not in src, f"Found CallbackQueryHandler in {py_file}"


@pytest.mark.asyncio
async def test_reply_keyboard_full_navigation_official_link_and_leaderboard() -> None:
    db = InMemoryDatabase()
    svc = EventService(db=db)
    cand = parse_announcement_to_candidate(
        "spot-nav-s16",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    await db.insert_leaderboard_snapshot(
        ev["id"],
        "hash1",
        [{"rank": 1, "user_masked": "tr***1", "volume": "$500,000", "reward": "4 BNB"}],
        total_participants=250,
        total_volume=None,
    )

    ctx = FakeContext(FakeBot(), {"db": db, "cache": BotCache()})
    await start_handlers.start_command(FakeUpdate(101, text="/start"), ctx)
    await tap_button(101, "English", ctx)
    await tap_button(101, "🏦 Binance Internal", ctx)
    r_sub = await tap_button(101, "📌 Spot Trading Tournament", ctx)
    ev_btn = extract_button_texts(r_sub["reply_markup"])[0]
    r_det = await tap_button(101, ev_btn, ctx)
    assert isinstance(r_det["reply_markup"], ReplyKeyboardMarkup)
    assert "400 BNB" in r_det["text"]
    assert "📢 Official Page" in extract_button_texts(r_det["reply_markup"])
    assert "🏆 Leaderboard" in extract_button_texts(r_det["reply_markup"])

    # Tap Official Page -> replies with real official Binance URL (not shortened/fake)
    r_off = await tap_button(101, "📢 Official Page", ctx)
    assert "https://www.binance.com/en/support/announcement/detail/spot-nav-s16" in r_off["text"]

    # Tap Leaderboard -> replies with latest Top 10
    r_lb = await tap_button(101, "🏆 Leaderboard", ctx)
    assert "tr***1" in r_lb["text"]


@pytest.mark.asyncio
async def test_per_user_bn_en_isolation_and_similar_event_names_disambiguation() -> None:
    db = InMemoryDatabase()
    svc = EventService(db=db)

    # Two DeFi events with IDENTICAL short titles & prize pool & end date!
    for idx, slug in ((1, "vault-alpha"), (2, "vault-beta")):
        cand = EventCandidate(
            source="binance_web3_defi",
            source_event_id=slug,
            event_type="defi",
            start_at=NOW_REF - timedelta(days=1),
            end_at=NOW_REF + timedelta(days=10),
            prize_pool_text="50,000 USDC",
            official_url=f"https://web3.binance.com/en/earn/{slug}",
            detail_en={
                "title": f"Same Name Vault ({slug})",
                "short_title": "Same Name Vault",
                "how_to_join": f"Join {slug}",
                "extra_json": {
                    "vault_name": slug,
                    "deposit_token": "USDC",
                    "min_deposit": "100 USDC",
                    "lock_period": "30 days",
                },
            },
            detail_bn={
                "title": f"একই নামের ভল্ট ({slug})",
                "short_title": "একই নামের ভল্ট",
                "how_to_join": f"যোগ দিন {slug}",
                "extra_json": {
                    "vault_name": slug,
                    "deposit_token": "USDC",
                    "min_deposit": "100 USDC",
                    "lock_period": "30 days",
                },
            },
        )
        await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)

    ctx = FakeContext(FakeBot(), {"db": db, "cache": BotCache()})

    # User 1 in EN, User 2 in BN simultaneously -> mappings NEVER cross!
    await start_handlers.start_command(FakeUpdate(201, text="/start"), ctx)
    await tap_button(201, "English", ctx)
    await start_handlers.start_command(FakeUpdate(202, text="/start"), ctx)
    await tap_button(202, "বাংলা", ctx)

    await tap_button(201, "🌐 Binance Web3", ctx)
    r_en_list = await tap_button(201, "📌 DeFi Event", ctx)
    en_ev_btns = [b for b in extract_button_texts(r_en_list["reply_markup"]) if b.startswith("🏆")]
    assert len(en_ev_btns) == 2
    assert en_ev_btns[0] != en_ev_btns[1]  # Unique distinguishing suffixes!

    await tap_button(202, "🌐 বাইন্যান্স ওয়েব৩", ctx)
    r_bn_list = await tap_button(202, "📌 DeFi ইভেন্ট", ctx)
    bn_ev_btns = [b for b in extract_button_texts(r_bn_list["reply_markup"]) if b.startswith("🏆")]
    assert len(bn_ev_btns) == 2
    assert bn_ev_btns[0] != bn_ev_btns[1]

    # Open both events in EN and verify each maps to its exact event_id (not name search!)
    r_det1 = await tap_button(201, en_ev_btns[0], ctx)
    await tap_button(201, "⬅️ Back", ctx)
    r_det2 = await tap_button(201, en_ev_btns[1], ctx)
    assert ("vault-alpha" in r_det1["text"] and "vault-beta" in r_det2["text"]) or (
        "vault-beta" in r_det1["text"] and "vault-alpha" in r_det2["text"]
    )

    # User 2's BN mapping is still completely intact!
    r_bn_det = await tap_button(202, bn_ev_btns[0], ctx)
    assert "একই নামের ভল্ট" in r_bn_det["text"]


@pytest.mark.asyncio
async def test_stale_old_screen_button_and_confirmation_replay_blocked() -> None:
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")

    svc = EventService(db=db)
    err_svc = ErrorLogService(db=db)
    await err_svc.log(
        severity="ERROR",
        component="web3",
        error_type="Err",
        message="keep me",
    )
    cand = parse_announcement_to_candidate(
        "spot-stale-test",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    ctx = FakeContext(FakeBot(), {"db": db, "event_service": svc, "error_log": err_svc})

    # 1. Stale button from old screen (user went to Main Menu, then sends old "📌 Spot Trading Tournament")
    await start_handlers.menu_command(FakeUpdate(OWNER_ID, text="/menu"), ctx)
    r_stale = await tap_button(OWNER_ID, "📌 Spot Trading Tournament", ctx)
    assert "Binance Events Tracker" in r_stale["text"]  # Safely returned Main Menu!

    # 2. Enter Delete confirmation -> cancel with ❌ No -> send stale "✅ Yes" -> MUST NOT delete!
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "📋 All Events", ctx)
    r_list = await tap_button(OWNER_ID, "🟢 Running", ctx)
    await tap_button(OWNER_ID, extract_button_texts(r_list["reply_markup"])[0], ctx)
    await tap_button(OWNER_ID, "🗑️ Delete", ctx)
    await tap_button(OWNER_ID, "❌ No", ctx)  # Cancelled!
    r_replay = await tap_button(OWNER_ID, "✅ Yes", ctx)  # Replayed old Yes!
    assert (await db.get_event(ev["id"]))["status"] != "deleted"
    assert "Binance Events Tracker" in r_replay["text"]

    # 3. Enter Clear Logs confirmation -> cancel with ❌ No -> send stale "✅ Yes" -> MUST NOT clear!
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "🧾 Error Logs", ctx)
    await tap_button(OWNER_ID, "🗑 Clear logs", ctx)
    await tap_button(OWNER_ID, "❌ No", ctx)
    await tap_button(OWNER_ID, "✅ Yes", ctx)
    assert len(db.store.error_logs) == 1


@pytest.mark.asyncio
async def test_wizard_back_and_cancel_with_reply_buttons() -> None:
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    ctx = FakeContext(FakeBot(), {"db": db, "event_service": EventService(db=db)})

    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "➕ Add Event Manually", ctx)
    await tap_button(OWNER_ID, "Binance Internal", ctx)
    await tap_button(OWNER_ID, "Spot Trading Tournament", ctx)
    await tap_button(OWNER_ID, "Spot Trading Tournament", ctx)
    r_s5 = await tap_button(OWNER_ID, "বাংলা শিরোনাম", ctx)
    assert "Step 5/13" in r_s5["text"]

    # Tap ⬅️ Back -> returns to Step 4/13!
    r_back = await tap_button(OWNER_ID, "⬅️ Back", ctx)
    assert "Step 4/13" in r_back["text"]

    # Tap ❌ Cancel -> returns cleanly to Admin Panel!
    r_cancel = await tap_button(OWNER_ID, "❌ Cancel", ctx)
    assert "Admin Panel" in r_cancel["text"]


@pytest.mark.asyncio
async def test_notification_preserves_user_current_keyboard_and_mapping() -> None:
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot, cache=cache)
    svc = EventService(db=db, notifier=notifier, cache=cache)

    # User 301 is currently browsing Binance Web3 category screen
    ctx = FakeContext(bot, {"db": db, "cache": cache})
    await start_handlers.start_command(FakeUpdate(301, text="/start"), ctx)
    await tap_button(301, "English", ctx)
    await tap_button(301, "🌐 Binance Web3", ctx)
    session_before = await db.get_user_session(301)
    assert session_before["screen"] == "category"

    # A new Spot Tournament arrives and broadcasts!
    cand = parse_announcement_to_candidate(
        "spot-notify-keep-kb",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=True)

    assert len(bot.sent_messages) == 1
    notif_msg = bot.sent_messages[0]
    assert isinstance(notif_msg["reply_markup"], ReplyKeyboardMarkup)
    # Notification preserved User 301's Web3 keyboard (did NOT hijack it!)
    assert "📌 DeFi Event" in extract_button_texts(notif_msg["reply_markup"])
    # And User 301's session mapping is untouched — tapping 📌 DeFi Event still works!
    r_defi = await tap_button(301, "📌 DeFi Event", ctx)
    assert "DeFi Event" in r_defi["text"]


@pytest.mark.asyncio
async def test_restart_restores_durable_session_and_resets_expired_session() -> None:
    persisted = InMemoryStore()
    db1 = InMemoryDatabase(store=persisted)
    ctx1 = FakeContext(FakeBot(), {"db": db1, "cache": BotCache()})

    await start_handlers.start_command(FakeUpdate(401, text="/start"), ctx1)
    await tap_button(401, "English", ctx1)
    await tap_button(401, "🌐 Binance Web3", ctx1)

    # Simulate worker restart (brand-new DB handle & empty cache reading same Postgres store)
    db2 = InMemoryDatabase(store=persisted)
    ctx2 = FakeContext(FakeBot(), {"db": db2, "cache": BotCache()})
    r_after_restart = await tap_button(401, "📌 Booster Campaign", ctx2)
    assert "Booster Campaign" in r_after_restart["text"]

    # Expire session -> tapping old button safely resets user to Main Menu (no wrong action!)
    persisted.user_sessions[401]["expires_at"] = NOW_REF - timedelta(hours=1)
    ctx2.bot_data["cache"].invalidate_session(401)
    r_expired = await tap_button(401, "📌 Booster Campaign", ctx2)
    assert "Binance Events Tracker" in r_expired["text"]
