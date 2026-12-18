"""Consolidated Reply Keyboard, Category Visibility, Pending Review, Event Retention/Single-Screen, Error Logs, and Health tests."""

from __future__ import annotations


# ===========================================================================
# Section 1: test_reply_keyboard.py
# ===========================================================================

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
    """Reply-keyboard ONLY everywhere, with the sole owner-approved WebAppInfo inline button in subscription.py."""
    bot_dir = Path(__file__).resolve().parent.parent / "bot"
    for py_file in bot_dir.rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        assert "CallbackQueryHandler" not in src, f"Found CallbackQueryHandler in {py_file}"
        if py_file.name == "subscription.py":
            assert "WebAppInfo" in src and "callback_data" not in src
            continue
        assert "InlineKeyboardMarkup" not in src, f"Found InlineKeyboardMarkup in {py_file}"
        assert "InlineKeyboardButton" not in src, f"Found InlineKeyboardButton in {py_file}"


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

    # 1. Stale button from old screen (owner sends old "📌 Spot Trading Tournament" -> returns Owner Panel!)
    await start_handlers.menu_command(FakeUpdate(OWNER_ID, text="/menu"), ctx)
    r_stale = await tap_button(OWNER_ID, "📌 Spot Trading Tournament", ctx)
    assert "Owner Panel" in r_stale["text"]  # Safely returned Owner Panel!

    # 2. Enter Delete confirmation -> cancel with ❌ No -> send stale "✅ Yes" -> MUST NOT delete!
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "📋 All Events", ctx)
    r_list = await tap_button(OWNER_ID, "🟢 Running", ctx)
    await tap_button(OWNER_ID, extract_button_texts(r_list["reply_markup"])[0], ctx)
    await tap_button(OWNER_ID, "🗑️ Delete", ctx)
    await tap_button(OWNER_ID, "❌ No", ctx)  # Cancelled!
    r_replay = await tap_button(OWNER_ID, "✅ Yes", ctx)  # Replayed old Yes!
    assert (await db.get_event(ev["id"]))["status"] != "deleted"
    assert "Owner Panel" in r_replay["text"]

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

    # Tap ❌ Cancel -> returns cleanly to Owner Panel!
    r_cancel = await tap_button(OWNER_ID, "❌ Cancel", ctx)
    assert "Owner Panel" in r_cancel["text"]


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


# ===========================================================================
# Section 2: test_category_visibility.py
# ===========================================================================

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.cache import BotCache
from bot.checkers.leaderboard import LeaderboardChecker
from bot.config import BOT_VERSION, Settings
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.handlers import start as start_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.explanation import EventExplanationService
from bot.services.notify import NotificationService
from bot.services.prices import TokenPriceQuote, TokenPriceService
from bot.services.translation import EventTranslationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    InMemoryStore,
    extract_button_texts,
    tap_button,
)

OWNER_ID = 9001
ADMIN_ID = 9002
PUBLIC_EN_ID = 4001
PUBLIC_BN_ID = 4002
NOW_REF = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_spot_candidate(
    idx: int = 1,
    *,
    start_offset_hours: int = -24,
    end_offset_hours: int = 72,
    resource_id: str | None = None,
) -> EventCandidate:
    extra: dict[str, Any] = {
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
        "join_guide_text": "Step 1: Join\nStep 2: Trade ETH/USDC",
    }
    if resource_id:
        extra["leaderboard_resource_id"] = resource_id
    return EventCandidate(
        source="binance_announcement",
        source_event_id=f"catvis-spot-{idx}",
        event_type="spot_tournament",
        start_at=NOW_REF + timedelta(hours=start_offset_hours),
        end_at=NOW_REF + timedelta(hours=end_offset_hours),
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url=f"https://www.binance.com/en/support/announcement/catvis-spot-{idx}",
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
            "extra_json": dict(extra),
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
            "extra_json": dict(extra),
        },
    )


def _make_web3_defi_candidate(idx: int = 1) -> EventCandidate:
    return EventCandidate(
        source="binance_announcement",
        source_event_id=f"catvis-defi-{idx}",
        event_type="defi",
        start_at=NOW_REF - timedelta(hours=12),
        end_at=NOW_REF + timedelta(hours=96),
        prize_pool_text="50,000 USDC",
        prize_pool_amount=Decimal("50000"),
        prize_token="USDC",
        official_url=f"https://web3.binance.com/en/earn/catvis-defi-{idx}",
        detail_en={
            "title": f"Web3 DeFi Vault Campaign {idx}",
            "short_title": f"DeFi Vault {idx}",
            "how_to_join": "Subscribe USDC in Binance Wallet.",
            "extra_json": {
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "lock_period": "30 days",
            },
        },
        detail_bn={
            "title": f"ওয়েব৩ DeFi ভল্ট ক্যাম্পেইন {idx}",
            "short_title": f"DeFi ভল্ট {idx}",
            "how_to_join": "বাইন্যান্স ওয়ালেটে USDC সাবস্ক্রাইব করুন।",
            "extra_json": {
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "lock_period": "30 days",
            },
        },
    )


def _make_alpha_candidate(idx: int = 1) -> EventCandidate:
    return EventCandidate(
        source="binance_alpha",
        source_event_id=f"catvis-alpha-{idx}",
        event_type="alpha_points",
        start_at=NOW_REF - timedelta(hours=6),
        end_at=NOW_REF + timedelta(hours=48),
        prize_pool_text="100,000 CYS",
        prize_pool_amount=Decimal("100000"),
        prize_token="CYS",
        official_url=f"https://www.binance.com/en/support/announcement/catvis-alpha-{idx}",
        detail_en={
            "title": f"Binance Alpha Points Airdrop {idx}",
            "short_title": f"Alpha CYS {idx}",
            "how_to_join": "Claim with Alpha Points.",
            "extra_json": {
                "token": "CYS",
                "threshold": "240",
                "cost_points": "15",
            },
        },
        detail_bn={
            "title": f"বাইন্যান্স আলফা পয়েন্টস এয়ারড্রপ {idx}",
            "short_title": f"আলফা CYS {idx}",
            "how_to_join": "আলফা পয়েন্টস দিয়ে ক্লেইম করুন।",
            "extra_json": {
                "token": "CYS",
                "threshold": "240",
                "cost_points": "15",
            },
        },
    )


def _make_settings() -> Settings:
    return Settings(
        bot_token="123456:TESTTOKEN_CATVIS",
        owner_telegram_id=OWNER_ID,
        database_url="postgresql://postgres.ref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
    )


async def _setup_env() -> tuple[InMemoryStore, InMemoryDatabase, BotCache, FakeBot, FakeContext]:
    store = InMemoryStore()
    db = InMemoryDatabase(store)
    cache = BotCache()
    bot = FakeBot()
    settings = _make_settings()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner_user")
    await db.set_user_language(OWNER_ID, "en")

    await db.upsert_user(ADMIN_ID, "mod_admin")
    await db.set_user_language(ADMIN_ID, "en")
    await db.add_admin(OWNER_ID, ADMIN_ID, "mod_admin")

    await db.upsert_user(PUBLIC_EN_ID, "pub_en")
    await db.set_user_language(PUBLIC_EN_ID, "en")

    await db.upsert_user(PUBLIC_BN_ID, "pub_bn")
    await db.set_user_language(PUBLIC_BN_ID, "bn")

    notifier = NotificationService(
        db=db, bot=bot, cache=cache, owner_telegram_id=OWNER_ID
    )
    svc = EventService(db=db, notifier=notifier, cache=cache)
    ctx = FakeContext(
        bot,
        {
            "settings": settings,
            "db": db,
            "cache": cache,
            "notifier": notifier,
            "event_service": svc,
        },
    )
    return store, db, cache, bot, ctx


@pytest.mark.asyncio
async def test_admin_toggle_each_category_independently_bn_and_en_with_audit_log() -> None:
    """Owner & appointed admin can independently flip each of the 3 categories BN/EN with confirmation & audit log."""
    _, db, _, _, ctx = await _setup_env()

    # 1. Owner opens EN panel -> sees 👁️ Category Visibility
    u_owner = FakeUpdate(OWNER_ID, text="/admin", username="owner_user")
    await admin_handlers.admin_command(u_owner, ctx)
    panel_btns = extract_button_texts(u_owner.effective_message.replies[0]["reply_markup"])
    assert "👁️ Category Visibility" in panel_btns

    # Open Category Visibility screen (all 3 Showing by default)
    r_vis = await tap_button(OWNER_ID, "👁️ Category Visibility", ctx)
    vis_btns = extract_button_texts(r_vis["reply_markup"])
    assert "🏦 Binance Internal — 🟢 Showing" in vis_btns
    assert "🌐 Binance Web3 — 🟢 Showing" in vis_btns
    assert "🔺 Binance Alpha — 🟢 Showing" in vis_btns

    # Flip Binance Alpha -> Hidden (other 2 stay Showing!)
    r_hide_alpha = await tap_button(OWNER_ID, "🔺 Binance Alpha — 🟢 Showing", ctx)
    assert "Hidden" in r_hide_alpha["text"]
    assert "suppressed" in r_hide_alpha["text"].lower()
    btns_after_alpha = extract_button_texts(r_hide_alpha["reply_markup"])
    assert "🏦 Binance Internal — 🟢 Showing" in btns_after_alpha
    assert "🌐 Binance Web3 — 🟢 Showing" in btns_after_alpha
    assert "🔺 Binance Alpha — 🔴 Hidden" in btns_after_alpha

    # Flip Binance Web3 -> Hidden (Internal stays Showing, Alpha stays Hidden)
    r_hide_web3 = await tap_button(OWNER_ID, "🌐 Binance Web3 — 🟢 Showing", ctx)
    btns_after_web3 = extract_button_texts(r_hide_web3["reply_markup"])
    assert "🏦 Binance Internal — 🟢 Showing" in btns_after_web3
    assert "🌐 Binance Web3 — 🔴 Hidden" in btns_after_web3
    assert "🔺 Binance Alpha — 🔴 Hidden" in btns_after_web3

    # Flip Binance Internal -> Hidden (all 3 Hidden)
    r_hide_int = await tap_button(OWNER_ID, "🏦 Binance Internal — 🟢 Showing", ctx)
    btns_all_hidden = extract_button_texts(r_hide_int["reply_markup"])
    assert "🏦 Binance Internal — 🔴 Hidden" in btns_all_hidden
    assert "🌐 Binance Web3 — 🔴 Hidden" in btns_all_hidden
    assert "🔺 Binance Alpha — 🔴 Hidden" in btns_all_hidden

    # Appointed admin switches to BN and flips Binance Internal back to Showing
    await db.set_user_language(ADMIN_ID, "bn")
    u_adm = FakeUpdate(ADMIN_ID, text="/admin", username="mod_admin")
    await admin_handlers.admin_command(u_adm, ctx)
    adm_panel_btns = extract_button_texts(u_adm.effective_message.replies[0]["reply_markup"])
    assert "👁️ ক্যাটাগরি দেখানো-লুকানো" in adm_panel_btns

    r_adm_vis = await tap_button(ADMIN_ID, "👁️ ক্যাটাগরি দেখানো-লুকানো", ctx)
    bn_vis_btns = extract_button_texts(r_adm_vis["reply_markup"])
    assert "🏦 Binance Internal — 🔴 লুকানো" in bn_vis_btns
    assert "🌐 Binance Web3 — 🔴 লুকানো" in bn_vis_btns
    assert "🔺 Binance Alpha — 🔴 লুকানো" in bn_vis_btns

    r_show_int_bn = await tap_button(ADMIN_ID, "🏦 Binance Internal — 🔴 লুকানো", ctx)
    assert "দেখানো হচ্ছে" in r_show_int_bn["text"]
    assert "পুরনো নোটিফিকেশন" in r_show_int_bn["text"]
    bn_after = extract_button_texts(r_show_int_bn["reply_markup"])
    assert "🏦 Binance Internal — 🟢 দেখানো হচ্ছে" in bn_after
    assert "🌐 Binance Web3 — 🔴 লুকানো" in bn_after
    assert "🔺 Binance Alpha — 🔴 লুকানো" in bn_after

    # Verify audit log recorded every toggle with who, category, new state, time
    vis_audits = [
        a for a in db.store.audit_log if a["action"] == "category_visibility_change"
    ]
    assert len(vis_audits) == 4
    assert vis_audits[0]["admin_id"] == OWNER_ID
    assert vis_audits[0]["details"]["category_key"] == "binance_alpha"
    assert vis_audits[0]["details"]["old_visible"] is True
    assert vis_audits[0]["details"]["new_visible"] is False
    assert vis_audits[0]["details"]["new_state"] == "hidden"
    assert vis_audits[0]["details"]["changed_at_utc"].endswith("Z")
    assert vis_audits[0]["created_at"] is not None

    assert vis_audits[3]["admin_id"] == ADMIN_ID
    assert vis_audits[3]["details"]["admin_role"] == "admin"
    assert vis_audits[3]["details"]["category_key"] == "binance_internal"
    assert vis_audits[3]["details"]["old_visible"] is False
    assert vis_audits[3]["details"]["new_visible"] is True
    assert vis_audits[3]["details"]["new_state"] == "showing"


@pytest.mark.asyncio
async def test_public_menu_list_detail_guide_official_leaderboard_and_calculator_blocking() -> None:
    """Hidden category is absent from Home and all stale paths + calculator are blocked gracefully (BN & EN)."""
    _, db, cache, _, ctx = await _setup_env()
    svc: EventService = ctx.bot_data["event_service"]

    ev_spot, _ = await svc.ingest_candidate(_make_spot_candidate(1), now_utc=NOW_REF, notify=False)
    ev_defi, _ = await svc.ingest_candidate(_make_web3_defi_candidate(1), now_utc=NOW_REF, notify=False)
    ev_alpha, _ = await svc.ingest_candidate(_make_alpha_candidate(1), now_utc=NOW_REF, notify=False)
    assert ev_spot and ev_defi and ev_alpha

    # Public EN user opens Main Menu -> sees all 3 categories and warms caches
    u_en = FakeUpdate(PUBLIC_EN_ID, text="/start")
    await start_handlers.start_command(u_en, ctx)
    home_btns_before = extract_button_texts(u_en.effective_message.replies[0]["reply_markup"])
    assert "🏦 Binance Internal" in home_btns_before
    assert "🌐 Binance Web3" in home_btns_before
    assert "⚡ Binance Alpha" in home_btns_before

    # Navigate into Internal -> Spot -> Event Detail to warm detail & list caches
    await tap_button(PUBLIC_EN_ID, "🏦 Binance Internal", ctx)
    r_sub = await tap_button(PUBLIC_EN_ID, "📌 Spot Trading Tournament", ctx)
    spot_btn = next(b for b in extract_button_texts(r_sub["reply_markup"]) if "Spot" in b)
    r_det = await tap_button(PUBLIC_EN_ID, spot_btn, ctx)
    assert "Spot Season 1" in r_det["text"]

    # Also open BN user Home menu & calculator home list (warms calc cache)
    u_bn = FakeUpdate(PUBLIC_BN_ID, text="/start")
    await start_handlers.start_command(u_bn, ctx)
    r_calc_before = await tap_button(PUBLIC_BN_ID, "🧮 রিওয়ার্ড ক্যালকুলেটর", ctx)
    calc_btns_before = extract_button_texts(r_calc_before["reply_markup"])
    spot_calc_btn = next(b for b in calc_btns_before if "Season 1" in b or "Spot" in b or "স্পট" in b)

    # Now Owner hides Binance Internal via Admin UI (invalidates cache immediately!)
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "👁️ Category Visibility", ctx)
    await tap_button(OWNER_ID, "🏦 Binance Internal — 🟢 Showing", ctx)

    # 1. Public EN user taps stale "📘 How to Join & Earn" on event detail -> blocked + refreshed menu!
    r_stale_guide = await tap_button(PUBLIC_EN_ID, "📘 How to Join & Earn", ctx)
    assert "Step 1: Join" not in r_stale_guide["text"]
    assert "unavailable" in r_stale_guide["text"].lower()
    refreshed_en_btns = extract_button_texts(r_stale_guide["reply_markup"])
    assert "🏦 Binance Internal" not in refreshed_en_btns
    assert "🌐 Binance Web3" in refreshed_en_btns
    assert "⚡ Binance Alpha" in refreshed_en_btns

    # 2. Direct stale calls to category, subcategory, event detail, official link, leaderboard -> ALL blocked!
    for fn, args in (
        (browse_handlers.show_category, (1,)),
        (browse_handlers.show_subcategory, (1,)),
        (browse_handlers.show_event_detail, (ev_spot["id"],)),
        (browse_handlers.show_event_official_link, (ev_spot["id"],)),
        (browse_handlers.show_event_join_guide, (ev_spot["id"],)),
        (browse_handlers.show_event_leaderboard, (ev_spot["id"],)),
    ):
        u_try = FakeUpdate(PUBLIC_EN_ID, text="stale")
        await fn(u_try, ctx, *args)
        reply = u_try.effective_message.replies[0]
        assert "catvis-spot-1" not in reply["text"]
        assert "Spot Season 1" not in reply["text"]
        assert "🏦 Binance Internal" not in extract_button_texts(reply["reply_markup"])

    # 3. Public BN user taps stale Spot event button on Home Calculator list -> blocked + calculator empty state!
    r_stale_calc = await tap_button(PUBLIC_BN_ID, spot_calc_btn, ctx)
    assert "এখন কোনো Spot ইভেন্ট চলছে না" in r_stale_calc["text"]
    assert not any("Season 1" in b for b in extract_button_texts(r_stale_calc["reply_markup"]))

    # 4. Fresh Home Calculator open (EN & BN) -> calculator empty state (no Spot events)
    u_calc_en = FakeUpdate(PUBLIC_EN_ID, text="calc")
    await browse_handlers.show_spot_calculator_home_list(u_calc_en, ctx)
    assert "No Spot Tournament event is running right now" in u_calc_en.effective_message.replies[0]["text"]

    # 5. Stale calculator volume input when category gets hidden mid-session -> blocked cleanly
    # Re-show Internal briefly so user enters volume input screen, then hide Internal again!
    await tap_button(OWNER_ID, "🏦 Binance Internal — 🔴 Hidden", ctx)
    await browse_handlers.start_spot_reward_calculator(
        FakeUpdate(PUBLIC_EN_ID), ctx, ev_spot["id"], origin="detail"
    )
    await tap_button(OWNER_ID, "🏦 Binance Internal — 🟢 Showing", ctx)
    r_vol_blocked = await tap_button(PUBLIC_EN_ID, "5000", ctx)
    assert "unavailable" in r_vol_blocked["text"].lower()
    assert "🏦 Binance Internal" not in extract_button_texts(r_vol_blocked["reply_markup"])

    # 6. Web3 & Alpha remain completely accessible to public users while Internal is hidden!
    u_web3 = FakeUpdate(PUBLIC_EN_ID, text="web3")
    await browse_handlers.show_event_detail(u_web3, ctx, ev_defi["id"])
    assert "DeFi Vault 1" in u_web3.effective_message.replies[0]["text"]

    # 7. Hide ALL 3 categories -> Main Menu renders gracefully without crash
    await tap_button(OWNER_ID, "🌐 Binance Web3 — 🟢 Showing", ctx)
    await tap_button(OWNER_ID, "🔺 Binance Alpha — 🟢 Showing", ctx)
    u_all_hid = FakeUpdate(PUBLIC_EN_ID, text="/menu")
    await start_handlers.menu_command(u_all_hid, ctx)
    all_hid_btns = extract_button_texts(u_all_hid.effective_message.replies[0]["reply_markup"])
    assert not any(
        k in b
        for b in all_hid_btns
        for k in ("Binance Internal", "Binance Web3", "Binance Alpha")
    )
    assert "🧮 Reward Calculator" in all_hid_btns
    assert "⚙️ Profile / Settings" in all_hid_btns


@pytest.mark.asyncio
async def test_per_event_hide_remains_separate_and_both_apply() -> None:
    """Category hide and per-event hide are independent; either hides from public."""
    _, db, cache, _, ctx = await _setup_env()
    svc: EventService = ctx.bot_data["event_service"]

    ev1, _ = await svc.ingest_candidate(_make_spot_candidate(1), now_utc=NOW_REF, notify=False)
    ev2, _ = await svc.ingest_candidate(_make_spot_candidate(2), now_utc=NOW_REF, notify=False)
    assert ev1 and ev2

    # Per-event hide ev1 only
    await db.update_event_fields(ev1["id"], {"is_hidden": True})
    cache.invalidate_event(ev1["id"], ev1["subcategory_id"])
    vis = await db.list_visible_events_for_subcategory(1, "en", now_utc=NOW_REF)
    assert [e["id"] for e, _ in vis] == [ev2["id"]]

    # Now hide Binance Internal category -> BOTH ev1 and ev2 hidden from public
    await db.set_category_visibility(1, False)
    cache.invalidate_category_visibility()
    assert await db.list_visible_events_for_subcategory(1, "en", now_utc=NOW_REF) == []

    # Re-show Binance Internal category -> ev2 returns immediately, ev1 STAYS hidden!
    await db.set_category_visibility(1, True)
    cache.invalidate_category_visibility()
    vis_after = await db.list_visible_events_for_subcategory(1, "en", now_utc=NOW_REF)
    assert [e["id"] for e, _ in vis_after] == [ev2["id"]]
    ev1_row = await db.get_event(ev1["id"])
    assert ev1_row is not None and ev1_row["is_hidden"] is True


@pytest.mark.asyncio
async def test_notification_suppression_all_types_and_no_backlog_on_reshow() -> None:
    """NO public notifications for hidden category (all 4 types), logged as suppressed, NO backlog on re-show, future changes notify."""
    _, db, cache, bot, ctx = await _setup_env()
    notifier: NotificationService = ctx.bot_data["notifier"]
    svc: EventService = ctx.bot_data["event_service"]

    # Hide Binance Internal (category 1)
    await db.set_category_visibility(1, False)
    cache.invalidate_category_visibility()

    # 1. new_event while hidden -> ZERO public messages; suppressed logged; owner missing Event ID alert STILL fires!
    ev1, act = await svc.ingest_candidate(
        _make_spot_candidate(1, start_offset_hours=-12, end_offset_hours=36),
        now_utc=NOW_REF,
        notify=True,
    )
    assert ev1 is not None and act == "created"
    public_msgs = [m for m in bot.sent_messages if m["chat_id"] in (PUBLIC_EN_ID, PUBLIC_BN_ID)]
    owner_msgs = [m for m in bot.sent_messages if m["chat_id"] == OWNER_ID]
    assert public_msgs == []
    assert len(owner_msgs) == 1  # Owner missing Event ID alert unaffected!
    assert "Event ID" in owner_msgs[0]["text"]

    # 2. leaderboard update while hidden -> ZERO public messages; suppressed logged
    lb = LeaderboardChecker(http_client=None, db=db, notifier=notifier, cache=cache)
    await lb.process_snapshot(
        ev1,
        [{"rank": 1, "user_masked": "aa***1", "volume": "$500,000", "reward": "4 BNB"}],
        total_participants=1200,
        after_1000_count=200,
        after_1000_total_volume=Decimal("1000000"),
    )
    public_msgs = [m for m in bot.sent_messages if m["chat_id"] in (PUBLIC_EN_ID, PUBLIC_BN_ID)]
    assert public_msgs == []
    # Snapshot WAS stored in DB (background stays fresh!)
    snap = await db.get_latest_leaderboard(ev1["id"])
    assert snap is not None and snap["total_participants"] == 1200

    # 3. ending_soon while hidden -> ZERO public messages; suppressed logged
    await notifier.process_lifecycle_notifications(now_utc=NOW_REF + timedelta(hours=20))
    public_msgs = [m for m in bot.sent_messages if m["chat_id"] in (PUBLIC_EN_ID, PUBLIC_BN_ID)]
    assert public_msgs == []

    # 4. ended while hidden -> ZERO public messages; status STILL updated to 'ended'; suppressed logged
    await notifier.process_lifecycle_notifications(now_utc=NOW_REF + timedelta(hours=40))
    public_msgs = [m for m in bot.sent_messages if m["chat_id"] in (PUBLIC_EN_ID, PUBLIC_BN_ID)]
    assert public_msgs == []
    ev1_after_end = await db.get_event(ev1["id"])
    assert ev1_after_end is not None and ev1_after_end["status"] == "ended"

    # Verify ALL 4 kinds were logged as suppressed (dedupe) with sent_count=0
    suppressed_rows = [
        r
        for r in db.store.notifications_log
        if r["event_id"] == ev1["id"] and r.get("suppressed") is True
    ]
    suppressed_kinds = {r["kind"] for r in suppressed_rows}
    assert suppressed_kinds == {"new_event", "leaderboard", "ending_soon", "ended"}
    assert all(
        r["sent_count"] == 0
        and r["failed_count"] == 0
        and r["suppressed_reason"] == "category_hidden:binance_internal"
        for r in suppressed_rows
    )

    # Also verify a VISIBLE category (Binance Web3) STILL notifies normally while Internal is hidden!
    ev_defi, _ = await svc.ingest_candidate(_make_web3_defi_candidate(1), now_utc=NOW_REF, notify=True)
    assert ev_defi is not None
    defi_public_msgs = [m for m in bot.sent_messages if m["chat_id"] in (PUBLIC_EN_ID, PUBLIC_BN_ID)]
    assert len(defi_public_msgs) == 2

    # Now RE-SHOW Binance Internal!
    bot.sent_messages.clear()
    await db.set_category_visibility(1, True)
    cache.invalidate_category_visibility()

    # Re-trying past notifications (same event / same snapshot / lifecycle tick) sends ZERO backlog!
    await notifier.notify_new_event(ev1)
    await notifier.notify_leaderboard_update(ev1, snap["snapshot_hash"], snap["top_10_json"])
    await notifier.notify_ending_soon(ev1)
    await notifier.notify_event_ended(ev1)
    assert bot.sent_messages == []

    # Create a brand-new Spot event ev2 while STILL hidden -> suppress new_event -> re-show -> future leaderboard & ended DO notify!
    await db.set_category_visibility(1, False)
    cache.invalidate_category_visibility()
    ev2, _ = await svc.ingest_candidate(
        _make_spot_candidate(2, start_offset_hours=-2, end_offset_hours=50, resource_id="100099999"),
        now_utc=NOW_REF,
        notify=True,
    )
    assert ev2 is not None
    assert [m for m in bot.sent_messages if m["chat_id"] in (PUBLIC_EN_ID, PUBLIC_BN_ID)] == []

    # Re-show Binance Internal
    bot.sent_messages.clear()
    await db.set_category_visibility(1, True)
    cache.invalidate_category_visibility()

    # Past new_event for ev2 is NOT backlogged
    await notifier.notify_new_event(ev2)
    assert bot.sent_messages == []

    # But ev2 IS immediately visible on public menu & list!
    vis_now = await db.list_visible_events_for_subcategory(1, "en", now_utc=NOW_REF)
    assert any(e["id"] == ev2["id"] for e, _ in vis_now)

    # And FUTURE changes on ev2 (new leaderboard update, future ending_soon, future ended) DO notify!
    await lb.process_snapshot(
        ev2,
        [{"rank": 1, "user_masked": "bb***2", "volume": "$900,000", "reward": "4 BNB"}],
        total_participants=1300,
        after_1000_count=300,
        after_1000_total_volume=Decimal("1500000"),
    )
    lb_pub = [m for m in bot.sent_messages if m["chat_id"] in (PUBLIC_EN_ID, PUBLIC_BN_ID)]
    assert len(lb_pub) == 2

    bot.sent_messages.clear()
    await notifier.process_lifecycle_notifications(now_utc=NOW_REF + timedelta(hours=30))
    soon_pub = [m for m in bot.sent_messages if m["chat_id"] in (PUBLIC_EN_ID, PUBLIC_BN_ID)]
    assert len(soon_pub) == 2


@pytest.mark.asyncio
async def test_background_continues_while_hidden_and_admin_completely_unaffected() -> None:
    """Detection, leaderboard probe, translation, join guide, price continue while hidden; Admin/Owner & admin alerts unaffected."""
    _, db, cache, bot, ctx = await _setup_env()
    svc: EventService = ctx.bot_data["event_service"]
    notifier: NotificationService = ctx.bot_data["notifier"]

    # Hide Binance Internal
    await db.set_category_visibility(1, False)
    cache.invalidate_category_visibility()

    # 1. Background detection works
    cand = _make_spot_candidate(10)
    cand.detail_bn = None  # Force pending BN translation
    cand.detail_en["extra_json"].pop("join_guide_text", None)
    ev, act = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=True)
    assert ev is not None and act == "created"

    # 2. Translation & Join Guide services still pick up events in hidden categories!
    tr_svc = EventTranslationService(db=db, gemini=None, cache=cache)
    exp_svc = EventExplanationService(db=db, gemini=None, cache=cache)
    bn_counts = await tr_svc.count_missing_bn()
    guide_counts = await exp_svc.count_pending_explanations()
    assert bn_counts["missing_bn"] >= 1
    assert guide_counts["pending_en"] >= 1

    # 3. Price service cache continues normally
    price_svc = TokenPriceService(http_client=None, cache=cache)
    price_svc._quotes["BNB"] = TokenPriceQuote(
        token="BNB",
        symbol="BNBUSDT",
        price_usdt=Decimal("650.50"),
        source="binance_gcp",
        fetched_at=NOW_REF,
    )
    assert price_svc.get_cached_quote("BNB", now_utc=NOW_REF) is not None

    # 4. Critical error alerts to Owner still deliver while all categories hidden!
    await db.set_category_visibility(2, False)
    await db.set_category_visibility(3, False)
    cache.invalidate_category_visibility()

    err_svc = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID)
    bot.sent_messages.clear()
    await err_svc.log(
        severity="CRITICAL",
        component="db",
        error_type="DbCriticalTest",
        message="Simulated critical DB failure",
        bot_action="alerted owner",
    )
    owner_crit = [m for m in bot.sent_messages if m["chat_id"] == OWNER_ID]
    assert len(owner_crit) == 1
    assert "CRITICAL" in owner_crit[0]["text"]

    # 5. Admin/Owner still see ALL events (All Events, Event ID Setup, Manual Add Wizard categories)
    admin_running = await db.list_events_for_admin("running", "en")
    assert any(e["id"] == ev["id"] for e, _ in admin_running)

    evid_spots = await db.list_spot_events_for_event_id_setup("en")
    assert any(e["id"] == ev["id"] for e, _ in evid_spots)

    # Manual add wizard Step 1 still shows ALL 3 categories to admin
    await admin_handlers._wiz_step_1_category(FakeUpdate(OWNER_ID), ctx)
    u_wiz = FakeUpdate(OWNER_ID)
    await admin_handlers._wiz_step_1_category(u_wiz, ctx)
    wiz_btns = extract_button_texts(u_wiz.effective_message.replies[0]["reply_markup"])
    assert "Binance Internal" in wiz_btns
    assert "Binance Web3" in wiz_btns
    assert "Binance Alpha" in wiz_btns

    # Suppress unused warning
    assert notifier is not None


@pytest.mark.asyncio
async def test_persistence_across_restart() -> None:
    """Category visibility persists in DB across simulated worker restart (fresh DB wrapper + fresh cache)."""
    store, db, cache, _, ctx = await _setup_env()

    # Owner hides Binance Alpha
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "👁️ Category Visibility", ctx)
    await tap_button(OWNER_ID, "🔺 Binance Alpha — 🟢 Showing", ctx)

    # Simulate restart: brand-new Database handle & brand-new empty BotCache reading the same store
    db2 = InMemoryDatabase(store)
    cache2 = BotCache()
    bot2 = FakeBot()
    ctx2 = FakeContext(
        bot2,
        {
            "settings": _make_settings(),
            "db": db2,
            "cache": cache2,
        },
    )

    # Public user hits /menu after restart -> Binance Alpha STILL hidden!
    u_pub = FakeUpdate(PUBLIC_EN_ID, text="/menu")
    await start_handlers.menu_command(u_pub, ctx2)
    pub_btns = extract_button_texts(u_pub.effective_message.replies[0]["reply_markup"])
    assert "🏦 Binance Internal" in pub_btns
    assert "🌐 Binance Web3" in pub_btns
    assert "⚡ Binance Alpha" not in pub_btns

    # Owner opens Category Visibility after restart -> Alpha STILL shows 🔴 Hidden!
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx2)
    r_vis2 = await tap_button(OWNER_ID, "👁️ Category Visibility", ctx2)
    vis2_btns = extract_button_texts(r_vis2["reply_markup"])
    assert "🏦 Binance Internal — 🟢 Showing" in vis2_btns
    assert "🌐 Binance Web3 — 🟢 Showing" in vis2_btns
    assert "🔺 Binance Alpha — 🔴 Hidden" in vis2_btns


@pytest.mark.asyncio
async def test_public_typed_label_and_demoted_admin_strictly_blocked() -> None:
    """Public users never see Category Visibility, typed labels are blocked, and demoted admins are immediately blocked."""
    _, db, _, _, ctx = await _setup_env()

    # Public user /start never sees admin button
    u_pub = FakeUpdate(PUBLIC_EN_ID, text="/start")
    await start_handlers.start_command(u_pub, ctx)
    pub_btns = extract_button_texts(u_pub.effective_message.replies[0]["reply_markup"])
    assert "👁️ Category Visibility" not in pub_btns
    assert "👁️ ক্যাটাগরি দেখানো-লুকানো" not in pub_btns

    # Public user types the exact EN, BN, and toggle button labels -> blocked, returns Public Main Menu, zero DB change!
    for typed in (
        "👁️ Category Visibility",
        "👁️ ক্যাটাগরি দেখানো-লুকানো",
        "🏦 Binance Internal — 🟢 Showing",
        "🔺 Binance Alpha — 🟢 দেখানো হচ্ছে",
    ):
        r = await tap_button(PUBLIC_EN_ID, typed, ctx)
        assert "Binance Events Tracker" in r["text"]
        assert "Category Visibility" not in r["text"]

    # Even if someone injects adm_cat_vis / adm_cat_toggle into a public user's session, server-side check blocks it!
    await db.save_user_session(
        PUBLIC_EN_ID,
        screen="adm_cat_visibility",
        language="en",
        button_map={
            "FAKE_TOGGLE": {"action": "adm_cat_toggle", "category_id": 1},
            "FAKE_OPEN": {"action": "adm_cat_vis"},
        },
        keyboard_rows=[["FAKE_TOGGLE", "FAKE_OPEN"]],
    )
    ctx.bot_data["cache"].invalidate_session(PUBLIC_EN_ID)
    r_inj = await tap_button(PUBLIC_EN_ID, "FAKE_TOGGLE", ctx)
    assert "Binance Events Tracker" in r_inj["text"]
    cat1 = await db.get_category(1)
    assert cat1 is not None and cat1["is_visible"] is True

    # Appointed admin opens Category Visibility screen, then Owner demotes them -> next tap blocked immediately!
    await admin_handlers.admin_command(FakeUpdate(ADMIN_ID, text="/admin"), ctx)
    await tap_button(ADMIN_ID, "👁️ Category Visibility", ctx)
    await db.remove_admin(OWNER_ID, ADMIN_ID)

    r_demoted = await tap_button(ADMIN_ID, "🏦 Binance Internal — 🟢 Showing", ctx)
    assert "Binance Events Tracker" in r_demoted["text"]
    cat1_after = await db.get_category(1)
    assert cat1_after is not None and cat1_after["is_visible"] is True


def test_schema_sql_category_visibility_idempotent_and_version_bumped() -> None:
    """Verify db/schema.sql has idempotent categories.is_visible + notifications_log.suppressed without resetting visibility on upsert."""
    assert BOT_VERSION == "2.2.4"
    assert HealthState().build_payload()["version"] == "2.2.4"

    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 2.1.0" in raw_sql
    assert re.search(
        r"ALTER\s+TABLE\s+public\.categories\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+is_visible\s+boolean\s+NOT\s+NULL\s+DEFAULT\s+true",
        raw_sql,
        re.IGNORECASE,
    )
    assert re.search(
        r"ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+suppressed\s+boolean\s+NOT\s+NULL\s+DEFAULT\s+false",
        raw_sql,
        re.IGNORECASE,
    )
    # Seed upsert MUST NOT overwrite is_visible (preserves admin toggle on schema re-run!)
    m_seed = re.search(
        r"INSERT\s+INTO\s+public\.categories.*?ON\s+CONFLICT\s*\(key\)\s+DO\s+UPDATE\s+SET(.*?);",
        raw_sql,
        re.IGNORECASE | re.DOTALL,
    )
    assert m_seed is not None
    assert "is_visible" not in m_seed.group(1)


# ===========================================================================
# Section 3: test_pending_review_and_user_msg_delete.py
# ===========================================================================

import logging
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
from bot.i18n import t
from bot.security import RateLimiter
from bot.services.events import (
    EventCandidate,
    EventService,
    LEGACY_REVIEW_REASON_BN,
    LEGACY_REVIEW_REASON_EN,
    format_review_reason,
)
from bot.services.notify import NotificationService
from bot.ui import is_protected_notification_message, show_screen
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
_2_NOW_REF = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
_2_OWNER_ID = 99001
_2_ADMIN_ID = 99002
PUBLIC_ID = 50001
FAKE_TOKEN = "123456789:AAFakeSecretTelegramToken_9876543210"
FAKE_DB_URL = (
    "postgresql://postgres.projref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
)


def _cand(
    source_event_id: str,
    *,
    event_type: str = "spot_tournament",
    title: str = "Test Event",
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    prize_pool_text: str = "400 BNB",
    prize_pool_amount: Decimal | None = Decimal("400"),
    prize_token: str | None = "BNB",
    official_url: str = "https://www.binance.com/en/support/announcement/detail/test-1",
    rank_table: list[dict[str, Any]] | None = None,
    extra_json: dict[str, Any] | None = None,
) -> EventCandidate:
    return EventCandidate(
        source="binance_announcement",
        source_event_id=source_event_id,
        event_type=event_type,
        start_at=start_at,
        end_at=end_at,
        prize_pool_text=prize_pool_text,
        prize_pool_amount=prize_pool_amount,
        prize_token=prize_token,
        official_url=official_url,
        detail_en={
            "title": title,
            "short_title": title[:26],
            "how_to_join": "Join and participate.",
            "reward_text": prize_pool_text,
            "rank_table_json": rank_table if rank_table is not None else [],
            "extra_json": dict(extra_json or {}),
        },
        detail_bn={
            "title": f"বাংলা {title}",
            "short_title": f"বাংলা {title[:18]}",
            "how_to_join": "জয়েন করে অংশগ্রহণ করুন।",
            "reward_text": prize_pool_text,
            "rank_table_json": rank_table if rank_table is not None else [],
            "extra_json": dict(extra_json or {}),
        },
    )


# ---------------------------------------------------------------------------
# Test 1: All 6 flagging causes set needs_review + specific review_reason
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1_all_six_flagging_causes_set_needs_review_and_specific_reason() -> None:
    db = InMemoryDatabase()
    svc = EventService(db=db)
    s_ok = _2_NOW_REF - timedelta(hours=1)
    e_ok = _2_NOW_REF + timedelta(days=5)

    # Cause 1: Rank-table sum mismatch
    ev1, act1 = await svc.ingest_candidate(
        _cand(
            "c1-rank-sum",
            event_type="spot_tournament",
            title="Spot Rank Mismatch",
            start_at=s_ok,
            end_at=e_ok,
            official_url="https://www.binance.com/en/support/announcement/detail/c1",
            rank_table=[{"rank_range": "1st", "reward": "100 BNB", "amount": "100", "token": "BNB"}],
            extra_json={"pairs": ["BNB/USDT"], "min_volume": "500 USD"},
        ),
        now_utc=_2_NOW_REF,
    )
    assert act1 == "needs_review" and ev1 is not None and ev1["needs_review"] is True
    assert "reconcile" in (ev1["review_reason"] or "").lower()

    # Cause 2 & 3: Half-parsed RWA DeFi announcement missing dates, deposit_token, min_deposit, lock rules
    ev2, act2 = await svc.ingest_candidate(
        _cand(
            "c2-defi-missing",
            event_type="defi",
            title="RWA Earn DeFi Half Parsed",
            start_at=None,
            end_at=None,
            prize_pool_text="50,000 USDC",
            prize_pool_amount=Decimal("50000"),
            prize_token="USDC",
            official_url="https://web3.binance.com/en/earn/c2",
            extra_json={"dates_missing": True},
        ),
        now_utc=_2_NOW_REF,
    )
    assert act2 == "needs_review" and ev2 is not None
    r2 = (ev2["review_reason"] or "").lower()
    assert "start and end timestamps" in r2
    assert "deposit_token" in r2
    assert "min_deposit" in r2
    assert "lock/redemption" in r2

    # Cause 4: start >= end
    ev4, act4 = await svc.ingest_candidate(
        _cand(
            "c4-bad-dates",
            event_type="booster",
            title="Booster Bad Dates",
            start_at=e_ok,
            end_at=s_ok,
            prize_pool_text="10,000 XYZ",
            prize_pool_amount=Decimal("10000"),
            prize_token="XYZ",
            official_url="https://web3.binance.com/en/booster/c4",
            extra_json={"quests": [{"action": "Swap $10", "verification": "Wallet"}]},
        ),
        now_utc=_2_NOW_REF,
    )
    assert act4 == "needs_review" and ev4 is not None
    assert "strictly before" in (ev4["review_reason"] or "").lower()

    # Cause 5: Invalid official Binance link
    ev5, act5 = await svc.ingest_candidate(
        _cand(
            "c5-bad-link",
            event_type="booster",
            title="Booster Bad Link",
            start_at=s_ok,
            end_at=e_ok,
            prize_pool_text="10,000 XYZ",
            prize_pool_amount=Decimal("10000"),
            prize_token="XYZ",
            official_url="https://evil-phishing.example.com/promo",
            extra_json={"quests": [{"action": "Swap $10", "verification": "Wallet"}]},
        ),
        now_utc=_2_NOW_REF,
    )
    assert act5 == "needs_review" and ev5 is not None
    assert "official binance link" in (ev5["review_reason"] or "").lower()

    # Cause 6: Type-specific required fields missing across Spot, Alpha Trading, Alpha Points, Booster
    ev6_spot, _ = await svc.ingest_candidate(
        _cand(
            "c6-spot",
            event_type="spot_tournament",
            start_at=s_ok,
            end_at=e_ok,
            official_url="https://www.binance.com/en/support/announcement/detail/c6-spot",
            rank_table=[{"rank_range": "1st", "reward": "400 BNB", "amount": "400", "token": "BNB"}],
            extra_json={},  # missing pairs & min_volume
        ),
        now_utc=_2_NOW_REF,
    )
    assert "trading pairs" in (ev6_spot["review_reason"] or "").lower()
    assert "minimum volume" in (ev6_spot["review_reason"] or "").lower()

    ev6_at, _ = await svc.ingest_candidate(
        _cand(
            "c6-at",
            event_type="alpha_trading",
            start_at=s_ok,
            end_at=e_ok,
            official_url="https://www.binance.com/en/support/announcement/detail/c6-at",
            extra_json={},  # missing rounds, pool_per_round, per_winner
        ),
        now_utc=_2_NOW_REF,
    )
    r_at = (ev6_at["review_reason"] or "").lower()
    assert "rounds" in r_at and "pool_per_round" in r_at and "per_winner" in r_at

    ev6_ap, _ = await svc.ingest_candidate(
        _cand(
            "c6-ap",
            event_type="alpha_points",
            start_at=s_ok,
            end_at=e_ok,
            official_url="https://www.binance.com/en/support/announcement/detail/c6-ap",
            extra_json={},  # missing threshold & cost_points
        ),
        now_utc=_2_NOW_REF,
    )
    r_ap = (ev6_ap["review_reason"] or "").lower()
    assert "threshold" in r_ap and "cost in points" in r_ap

    ev6_b, _ = await svc.ingest_candidate(
        _cand(
            "c6-booster",
            event_type="booster",
            start_at=s_ok,
            end_at=e_ok,
            official_url="https://web3.binance.com/en/booster/c6-b",
            extra_json={"quests": []},  # missing quest
        ),
        now_utc=_2_NOW_REF,
    )
    assert "at least 1 quest" in (ev6_b["review_reason"] or "").lower()

    # Legacy backfill reason formatting in EN & BN
    assert format_review_reason(None, "en") == LEGACY_REVIEW_REASON_EN
    assert format_review_reason("", "bn") == LEGACY_REVIEW_REASON_BN
    assert format_review_reason(LEGACY_REVIEW_REASON_EN, "bn") == LEGACY_REVIEW_REASON_BN


# ---------------------------------------------------------------------------
# Tests 2, 3, 4, 5: Categorized Queue UI, Review Card (BN+EN), Complete & Publish, Hide & Delete Tombstone
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_2_3_4_5_categorized_queue_review_card_complete_publish_hide_and_delete_tombstone() -> None:
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.ensure_owner(_2_OWNER_ID)
    await db.upsert_user(_2_OWNER_ID, "owner")
    await db.set_user_language(_2_OWNER_ID, "en")
    await db.upsert_user(PUBLIC_ID, "pub_user")
    await db.set_user_language(PUBLIC_ID, "en")

    notifier = NotificationService(db=db, bot=bot, cache=cache, owner_telegram_id=_2_OWNER_ID)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    s_ok = _2_NOW_REF - timedelta(hours=1)
    e_ok = _2_NOW_REF + timedelta(days=5)

    # Seed 2 pending events in Web3 (sharing a title to test disambiguation!) and 1 in Internal; 0 in Alpha
    ev_spot, _ = await svc.ingest_candidate(
        _cand(
            "rev-spot-1",
            event_type="spot_tournament",
            title="Spot Missing Pairs",
            start_at=s_ok,
            end_at=e_ok,
            official_url="https://www.binance.com/en/support/announcement/detail/rev-spot-1",
            rank_table=[{"rank_range": "1st", "reward": "400 BNB", "amount": "400", "token": "BNB"}],
            extra_json={"min_volume": "500 USD"},  # missing pairs only!
        ),
        now_utc=_2_NOW_REF,
    )
    ev_defi1, _ = await svc.ingest_candidate(
        _cand(
            "rev-defi-1",
            event_type="defi",
            title="RWA Yield Vault",
            start_at=s_ok,
            end_at=e_ok,
            prize_pool_text="50,000 USDC",
            prize_pool_amount=Decimal("50000"),
            prize_token="USDC",
            official_url="https://web3.binance.com/en/earn/rev-defi-1",
            extra_json={},  # missing deposit_token, min_deposit, lock_period
        ),
        now_utc=_2_NOW_REF,
    )
    ev_defi2, _ = await svc.ingest_candidate(
        _cand(
            "rev-defi-2",
            event_type="defi",
            title="RWA Yield Vault",  # duplicate title!
            start_at=s_ok,
            end_at=e_ok + timedelta(days=2),
            prize_pool_text="20,000 USDC",
            prize_pool_amount=Decimal("20000"),
            prize_token="USDC",
            official_url="https://web3.binance.com/en/earn/rev-defi-2",
            extra_json={},
        ),
        now_utc=_2_NOW_REF,
    )
    assert ev_spot and ev_defi1 and ev_defi2

    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "event_service": svc,
            "notifier": notifier,
            "rate_limiter": RateLimiter(max_actions=100, window_seconds=60.0),
        },
    )

    # Test 2: Admin Panel shows "⏳ Pending Review (3)" & tapping shows all 3 categories (including 0-count Alpha!)
    u_adm = FakeUpdate(_2_OWNER_ID, username="owner", text="/admin")
    await admin_handlers.admin_command(u_adm, ctx)
    home_btns = extract_button_texts(u_adm.effective_message.replies[-1]["reply_markup"])
    assert "⏳ Pending Review (3)" in home_btns

    r_cats = await tap_button(_2_OWNER_ID, "⏳ Pending Review (3)", ctx, username="owner")
    cat_btns = extract_button_texts(r_cats["reply_markup"])
    assert "🏦 Internal (1)" in cat_btns
    assert "⭐ Alpha (0)" in cat_btns
    assert "🌐 Web3 > DeFi (2)" in cat_btns
    assert "🚀 Web3 > Booster (0)" in cat_btns
    assert "🌱 Web3 > Pre-TGE (0)" in cat_btns
    assert "❓ Web3 > Unclassified (0)" in cat_btns
    assert "⬅️ Back" in cat_btns

    # Verify duplicate titles in Web3 > DeFi are disambiguated
    r_w3 = await tap_button(_2_OWNER_ID, "🌐 Web3 > DeFi (2)", ctx, username="owner")
    w3_btns = extract_button_texts(r_w3["reply_markup"])
    ev_w3_btns = [b for b in w3_btns if b.startswith("⚠️")]
    assert len(ev_w3_btns) == 2 and len(set(ev_w3_btns)) == 2

    # Test 3: Review card shows reason + HTML hyperlink (NO raw URL in visible text!), EN + BN
    r_card_en = await tap_button(_2_OWNER_ID, ev_w3_btns[0], ctx, username="owner")
    card_en = r_card_en["text"]
    assert "⚠️" in card_en
    assert "Category:" in card_en and "Type:" in card_en and "Reason:" in card_en
    assert "deposit_token" in card_en
    assert '<a href="https://web3.binance.com/en/earn/' in card_en
    # No raw visible URL outside href="..."
    visible_no_href = re.sub(r'href="[^"]+"', "", card_en)
    assert "https://web3.binance.com" not in visible_no_href
    card_btns_en = extract_button_texts(r_card_en["reply_markup"])
    assert card_btns_en == ["✏️ Complete info & Publish", "👁️ Hide", "🗑️ Delete", "⬅️ Back"]

    # Check BN review card as well
    await db.set_user_language(_2_OWNER_ID, "bn")
    await admin_handlers._show_pending_review_card(
        FakeUpdate(_2_OWNER_ID, username="owner", text="bn-card"),
        ctx,
        str(ev_defi1["id"]),
        category_key="binance_web3",
    )
    sess_bn = await db.get_user_session(_2_OWNER_ID)
    assert sess_bn is not None
    bn_btns = [b for row in sess_bn["keyboard_rows"] for b in row]
    assert "✏️ তথ্য সম্পূর্ণ ও পাবলিশ" in bn_btns and "👁️ লুকান" in bn_btns and "🗑️ ডিলিট" in bn_btns
    await db.set_user_language(_2_OWNER_ID, "en")
    await admin_handlers._show_pending_review_card(
        FakeUpdate(_2_OWNER_ID, username="owner", text="en-card"),
        ctx,
        str(ev_defi1["id"]),
        category_key="binance_web3",
    )

    # Test 5A: Hide from review removes event from queue
    r_after_hide = await tap_button(_2_OWNER_ID, "👁️ Hide", ctx, username="owner")
    assert "hidden" in r_after_hide["text"].lower()
    # Now only 1 Web3 pending event remains
    counts_after_hide = await db.count_pending_review_by_category()
    assert counts_after_hide["binance_web3"] == 1

    # Test 5B: Delete from review removes event from queue AND tombstones it so checkers never re-detect!
    w3_btns2 = extract_button_texts(r_after_hide["reply_markup"])
    rem_w3_btn = next(b for b in w3_btns2 if b.startswith("⚠️"))
    await tap_button(_2_OWNER_ID, rem_w3_btn, ctx, username="owner")
    r_del_ask = await tap_button(_2_OWNER_ID, "🗑️ Delete", ctx, username="owner")
    yes_del = t("en", "btn_yes_delete")
    r_del_done = await tap_button(_2_OWNER_ID, yes_del, ctx, username="owner")
    assert "deleted" in r_del_done["text"].lower()
    assert (await db.count_pending_review_by_category())["binance_web3"] == 0

    # Verify deleted event is tombstoned and rejected by ingest_candidate (never re-detected!)
    deleted_src_id = (
        ev_defi1["source_event_id"]
        if (await db.get_event(ev_defi1["id"]))["status"] == "deleted"
        else ev_defi2["source_event_id"]
    )
    assert await db.is_event_tombstoned("binance_announcement", deleted_src_id) is True
    res_ev, res_act = await svc.ingest_candidate(
        _cand(
            deleted_src_id,
            event_type="defi",
            start_at=s_ok,
            end_at=e_ok,
            prize_pool_text="50,000 USDC",
            prize_pool_amount=Decimal("50000"),
            prize_token="USDC",
            official_url=f"https://web3.binance.com/en/earn/{deleted_src_id}",
            extra_json={"deposit_token": "USDC", "min_deposit": "10 USDC", "lock_period": "7 days"},
        ),
        now_utc=_2_NOW_REF,
    )
    assert res_ev is None and res_act == "skipped_tombstoned"

    # Test 4: Complete & Publish BLOCKED while checklist fails; SUCCEEDS once fixed, notifies public user, leaves queue!
    await tap_button(_2_OWNER_ID, "⬅️ Back", ctx, username="owner")  # back to sectors
    await tap_button(_2_OWNER_ID, "🏦 Internal (1)", ctx, username="owner")
    sess_int = await db.get_user_session(_2_OWNER_ID)
    assert sess_int is not None
    spot_btn = next(k for k in sess_int["button_map"] if k.startswith("⚠️"))
    await tap_button(_2_OWNER_ID, spot_btn, ctx, username="owner")
    await tap_button(_2_OWNER_ID, "✏️ Complete info & Publish", ctx, username="owner")

    bot.sent_messages.clear()
    # Try publishing while pairs are still missing -> MUST BE BLOCKED!
    r_blocked = await tap_button(_2_OWNER_ID, "✅ Publish Now", ctx, username="owner")
    assert "Cannot publish yet" in r_blocked["text"]
    assert "trading pairs" in r_blocked["text"].lower()
    assert (await db.get_event(ev_spot["id"]))["needs_review"] is True
    assert not any(m["chat_id"] == PUBLIC_ID for m in bot.sent_messages)

    # Now fill in the missing Eligible Pairs via guided Complete flow and publish!
    await tap_button(_2_OWNER_ID, "✏️ Eligible Pairs", ctx, username="owner")
    r_fixed = await tap_button(_2_OWNER_ID, "BNB/USDT, ETH/USDT", ctx, username="owner")
    assert "Pre-publish checklist passed" in r_fixed["text"]

    r_pub = await tap_button(_2_OWNER_ID, "✅ Publish Now", ctx, username="owner")
    assert "published" in r_pub["text"].lower()
    ev_after = await db.get_event(ev_spot["id"])
    assert ev_after is not None and ev_after["needs_review"] is False and ev_after["review_reason"] is None
    assert (await db.count_events_by_state())["review_events"] == 0
    assert any(m["chat_id"] == PUBLIC_ID for m in bot.sent_messages)

    # Admin Panel home still shows "⏳ Pending Review (0)" when N = 0
    u_zero = FakeUpdate(_2_OWNER_ID, username="owner", text="/admin")
    await admin_handlers.admin_command(u_zero, ctx)
    assert "⏳ Pending Review (0)" in extract_button_texts(u_zero.effective_message.replies[-1]["reply_markup"])


# ---------------------------------------------------------------------------
# Tests 6, 7, 8: Admin Pending-Review Notification Dedupe, Non-Admin Auth Block, Hidden Category Publish
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_6_7_8_admin_notification_dedupe_non_admin_blocked_and_hidden_category() -> None:
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.ensure_owner(_2_OWNER_ID)
    await db.add_admin(_2_OWNER_ID, _2_ADMIN_ID, "appointed_adm")
    await db.upsert_user(_2_OWNER_ID, "owner")
    await db.set_user_language(_2_OWNER_ID, "en")
    await db.upsert_user(_2_ADMIN_ID, "appointed_adm")
    await db.set_user_language(_2_ADMIN_ID, "bn")
    await db.upsert_user(PUBLIC_ID, "regular_user")
    await db.set_user_language(PUBLIC_ID, "en")
    # Even if admin disabled public notifications, admin pending-review alert MUST still deliver!
    await db.set_user_notifications(_2_ADMIN_ID, False)

    notifier = NotificationService(db=db, bot=bot, cache=cache, owner_telegram_id=_2_OWNER_ID)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    s_ok = _2_NOW_REF - timedelta(hours=1)
    e_ok = _2_NOW_REF + timedelta(days=5)

    # Test 6: First flagging notifies owner (EN) + appointed admin (BN), NEVER public user!
    bad_cand = _cand(
        "notif-rev-1",
        event_type="alpha_points",
        title="Alpha Missing Cost",
        start_at=s_ok,
        end_at=e_ok,
        prize_pool_text="500 ABC",
        prize_pool_amount=Decimal("500"),
        prize_token="ABC",
        official_url="https://www.binance.com/en/support/announcement/detail/notif-rev-1",
        extra_json={"threshold": 240},  # missing cost_points
    )
    ev, act = await svc.ingest_candidate(bad_cand, now_utc=_2_NOW_REF)
    assert act == "needs_review" and ev is not None

    owner_msgs = [m for m in bot.sent_messages if m["chat_id"] == _2_OWNER_ID]
    admin_msgs = [m for m in bot.sent_messages if m["chat_id"] == _2_ADMIN_ID]
    pub_msgs = [m for m in bot.sent_messages if m["chat_id"] == PUBLIC_ID]
    assert len(owner_msgs) == 1
    assert "⚠️ <b>Pending Review — Alpha</b>" in owner_msgs[0]["text"]
    assert "📌 Alpha Missing Cost" in owner_msgs[0]["text"]
    assert "❌ Issue:" in owner_msgs[0]["text"]
    assert "🕐 Received:" in owner_msgs[0]["text"]
    assert len(admin_msgs) == 1
    assert "⚠️ <b>Pending Review — Alpha</b>" in admin_msgs[0]["text"]
    assert "📌 " in admin_msgs[0]["text"] and "Alpha Missing Cost" in admin_msgs[0]["text"]
    assert "❌ সমস্যা:" in admin_msgs[0]["text"]
    assert "🕐 এসেছে:" in admin_msgs[0]["text"]
    assert pub_msgs == []
    # Admin notification messages are protected from single-screen deletion!
    assert is_protected_notification_message(_2_OWNER_ID, owner_msgs[0]["message_id"]) is True
    assert is_protected_notification_message(_2_ADMIN_ID, admin_msgs[0]["message_id"]) is True

    # Unchanged re-check MUST NOT re-notify!
    bot.sent_messages.clear()
    await svc.ingest_candidate(bad_cand, now_utc=_2_NOW_REF)
    assert bot.sent_messages == []

    # Materially changed reason ALLOWS one new admin notification!
    changed_cand = _cand(
        "notif-rev-1",
        event_type="alpha_points",
        title="Alpha Missing Both",
        start_at=s_ok,
        end_at=e_ok,
        prize_pool_text="500 ABC",
        prize_pool_amount=Decimal("500"),
        prize_token="ABC",
        official_url="https://www.binance.com/en/support/announcement/detail/notif-rev-1",
        extra_json={},  # now missing BOTH threshold AND cost_points
    )
    await svc.ingest_candidate(changed_cand, now_utc=_2_NOW_REF)
    assert len([m for m in bot.sent_messages if m["chat_id"] == _2_OWNER_ID]) == 1
    assert len([m for m in bot.sent_messages if m["chat_id"] == _2_ADMIN_ID]) == 1
    assert [m for m in bot.sent_messages if m["chat_id"] == PUBLIC_ID] == []

    # Test 7: Non-admin typing the Pending Review button text gets Main Menu, ZERO admin data!
    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "event_service": svc,
            "notifier": notifier,
            "rate_limiter": RateLimiter(max_actions=100, window_seconds=60.0),
        },
    )
    for spoof_txt in ("⏳ Pending Review (1)", "⏳ রিভিউ বাকি (1)", "🔍 Review: Alpha Missing Cost"):
        u_pub = FakeUpdate(PUBLIC_ID, username="regular_user", text=spoof_txt)
        await start_handlers.dispatch_text_message(u_pub, ctx)
        txt = u_pub.effective_message.replies[-1]["text"]
        assert "Pending Review" not in txt and "Alpha Missing" not in txt
        sess_p = await db.get_user_session(PUBLIC_ID)
        assert sess_p is not None and sess_p["screen"] == "main_menu"

    # Test 8: Hidden category -> pending still visible to admins; publish sends NO public notification & logs suppressed!
    alpha_cat = await db.get_category_by_key("binance_alpha")
    assert alpha_cat is not None
    await db.set_category_visibility(int(alpha_cat["id"]), False)

    # Admin still sees the Alpha pending event
    assert (await db.count_pending_review_by_category())["binance_alpha"] == 1
    u_o = FakeUpdate(_2_OWNER_ID, username="owner", text="/admin")
    await admin_handlers.admin_command(u_o, ctx)
    await tap_button(_2_OWNER_ID, "⏳ Pending Review (1)", ctx, username="owner")
    r_al = await tap_button(_2_OWNER_ID, "⭐ Alpha (1)", ctx, username="owner")
    al_btn = next(b for b in extract_button_texts(r_al["reply_markup"]) if b.startswith("⚠️"))
    await tap_button(_2_OWNER_ID, al_btn, ctx, username="owner")
    await tap_button(_2_OWNER_ID, "✏️ Complete info & Publish", ctx, username="owner")
    await tap_button(_2_OWNER_ID, "✏️ Threshold", ctx, username="owner")
    await tap_button(_2_OWNER_ID, "240", ctx, username="owner")
    await tap_button(_2_OWNER_ID, "✏️ Cost in Points", ctx, username="owner")
    await tap_button(_2_OWNER_ID, "15", ctx, username="owner")

    bot.sent_messages.clear()
    r_pub_hid = await tap_button(_2_OWNER_ID, "✅ Publish Now", ctx, username="owner")
    assert "published" in r_pub_hid["text"].lower()
    # Public user received ZERO notifications while category is hidden, and suppressed log recorded!
    assert [m for m in bot.sent_messages if m["chat_id"] == PUBLIC_ID] == []
    assert any(
        n.get("suppressed") is True
        and str(n.get("suppressed_reason") or "").startswith("category_hidden")
        for n in db.store.notifications_log
    )


# ---------------------------------------------------------------------------
# Tests 9, 10, 11, 12: User Message Deletion, Protected Notifications, 48h/API Failure, Calculator & Kill-Switch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_9_10_11_12_user_msg_delete_protected_notifs_48h_failure_calculator_and_kill_switch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="bot.ui")
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.ensure_owner(_2_OWNER_ID)
    await db.upsert_user(PUBLIC_ID, "clean_user")
    await db.set_user_language(PUBLIC_ID, "en")

    notifier = NotificationService(db=db, bot=bot, cache=cache, owner_telegram_id=_2_OWNER_ID)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    ev, _ = await svc.ingest_candidate(
        _cand(
            "calc-clean-1",
            event_type="spot_tournament",
            title="BNB Clean Spot",
            start_at=_2_NOW_REF - timedelta(hours=2),
            end_at=_2_NOW_REF + timedelta(days=4),
            official_url="https://www.binance.com/en/support/announcement/detail/calc-clean-1",
            rank_table=[
                {"rank_range": "1-1000", "reward": "320 BNB", "amount": "320", "token": "BNB"},
                {
                    "rank_range": "1001+",
                    "reward": "80 BNB",
                    "amount": "80",
                    "token": "BNB",
                    "note": "Proportional, capped at 0.5 BNB per user",
                },
            ],
            extra_json={
                "pairs": ["BNB/USDT"],
                "min_volume": "500 USD",
                "proportional_pool_amount": "80",
                "proportional_pool_token": "BNB",
                "proportional_cap_per_user": "0.5",
                "leaderboard_after_1000": {
                    "after_1000_count": 200,
                    "after_1000_total_volume": "100000",
                    "reward_per_1000_usd": "0.8",
                    "proportional_pool": "80",
                    "cap_per_user": "0.5",
                },
            },
        ),
        now_utc=_2_NOW_REF,
        notify=True,
    )
    assert ev is not None
    await db.insert_leaderboard_snapshot(
        str(ev["id"]),
        "snap-calc-1",
        [{"rank": 1, "user_masked": "a***1", "volume": "5000", "reward": ""}],
        1200,
        Decimal("200000"),
    )

    # Test 10: Capture protected notification message ID sent to PUBLIC_ID
    notif_ids = {m["message_id"] for m in bot.sent_messages if m["chat_id"] == PUBLIC_ID}
    assert len(notif_ids) == 1
    notif_mid = next(iter(notif_ids))
    assert is_protected_notification_message(PUBLIC_ID, notif_mid) is True

    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "event_service": svc,
            "notifier": notifier,
            "rate_limiter": RateLimiter(max_actions=100, window_seconds=60.0),
        },
    )

    # Test 9: 5 rapid navigations -> EVERY user button message deleted & EVERY previous bot screen replaced!
    user_mids: list[int] = []
    bot_mids: list[int] = []

    u0 = FakeUpdate(PUBLIC_ID, username="clean_user", text="/start")
    user_mids.append(u0.effective_message.message_id)
    await start_handlers.start_command(u0, ctx)
    bot_mids.append(u0.effective_message.replies[-1]["message_id"])

    nav_steps = [
        lambda bmap: next(k for k, v in bmap.items() if v.get("action") == "settings_open"),
        lambda bmap: next(k for k, v in bmap.items() if v.get("action") == "settings_subs"),
        lambda bmap: next(k for k, v in bmap.items() if v.get("action") == "settings_open"),
        lambda bmap: next(k for k, v in bmap.items() if v.get("action") == "main_menu"),
        lambda bmap: next(k for k, v in bmap.items() if v.get("action") == "cat"),
    ]
    for pick in nav_steps:
        sess = await db.get_user_session(PUBLIC_ID)
        assert sess is not None
        lbl = pick(sess["button_map"])
        u_step = FakeUpdate(PUBLIC_ID, username="clean_user", text=lbl)
        user_mids.append(u_step.effective_message.message_id)
        await start_handlers.dispatch_text_message(u_step, ctx)
        bot_mids.append(u_step.effective_message.replies[-1]["message_id"])

    from bot.ui import drain_background_deletes
    await drain_background_deletes(ctx)
    deleted_ids = {mid for cid, mid in bot.deleted_messages if cid == PUBLIC_ID}
    assert set(user_mids).issubset(deleted_ids)  # ALL 6 user messages deleted!
    assert set(bot_mids[:-1]).issubset(deleted_ids)  # ALL 5 prior bot screens deleted!
    assert bot_mids[-1] not in deleted_ids  # Current bot screen remains visible!
    assert notif_mid not in deleted_ids  # Test 10: Notification untouched after 5 navigations!

    # Even if a protected notification ID were somehow set as previous screen_message_id, cleanup MUST skip it!
    await db.update_user_session_screen_message(PUBLIC_ID, screen_message_id=notif_mid, screen_message_sent_at=_2_NOW_REF)
    cache.invalidate_session(PUBLIC_ID)
    u_prot = FakeUpdate(PUBLIC_ID, username="clean_user", text="/menu")
    await start_handlers.menu_command(u_prot, ctx)
    await drain_background_deletes(ctx)
    assert notif_mid not in {mid for _, mid in bot.deleted_messages}

    # Test 11: Delete failure (>=48h user message & API error) -> navigation works, logged at INFO, zero crash!
    caplog.clear()
    u_old_user_msg = FakeUpdate(
        PUBLIC_ID,
        username="clean_user",
        text="/menu",
        message_date=_2_NOW_REF - timedelta(hours=49),
    )
    old_um_id = u_old_user_msg.effective_message.message_id
    await show_screen(
        u_old_user_msg,
        ctx,
        screen="main_menu",
        text="Nav after >48h user msg",
        rows=[["A"]],
        button_map={"A": {"action": "main_menu"}},
        lang="en",
        now_utc=_2_NOW_REF,
    )
    await drain_background_deletes(ctx)
    assert old_um_id not in {mid for _, mid in bot.deleted_messages}
    assert any(">=48h" in r.getMessage() and r.levelno == logging.INFO for r in caplog.records)

    u_api_fail = FakeUpdate(PUBLIC_ID, username="clean_user", text="A")
    bot.undeletable_ids.add(u_api_fail.effective_message.message_id)
    caplog.clear()
    sent_ok = await show_screen(
        u_api_fail,
        ctx,
        screen="settings",
        text="Nav after delete API error",
        rows=[["B"]],
        button_map={"B": {"action": "main_menu"}},
        lang="en",
        now_utc=_2_NOW_REF,
    )
    from bot.ui import drain_background_deletes
    await drain_background_deletes(ctx)
    assert sent_ok is not None
    assert any("Skipped user_nav delete" in r.getMessage() and r.levelno == logging.INFO for r in caplog.records)

    # Test 12: Calculator invalid input kept for correction; valid typed volume deleted after result; result replaced on next nav!
    u_m = FakeUpdate(PUBLIC_ID, username="clean_user", text="/menu")
    await start_handlers.menu_command(u_m, ctx)
    sess_m = await db.get_user_session(PUBLIC_ID)
    assert sess_m is not None
    calc_btn = next(k for k, v in sess_m["button_map"].items() if v.get("action") == "calc_home")
    await tap_button(PUBLIC_ID, calc_btn, ctx, username="clean_user")
    sess_ch = await db.get_user_session(PUBLIC_ID)
    assert sess_ch is not None
    ev_calc_btn = next(k for k, v in sess_ch["button_map"].items() if v.get("action") == "ev_calc")
    await tap_button(PUBLIC_ID, ev_calc_btn, ctx, username="clean_user")

    # Invalid input ("abc") -> user message NOT deleted (kept for correction!)
    u_bad_vol = FakeUpdate(PUBLIC_ID, username="clean_user", text="abc")
    bad_vol_mid = u_bad_vol.effective_message.message_id
    await start_handlers.dispatch_text_message(u_bad_vol, ctx)
    assert bad_vol_mid not in {mid for _, mid in bot.deleted_messages}

    # Valid typed volume ("10000") -> user message DELETED after result screen shows!
    u_good_vol = FakeUpdate(PUBLIC_ID, username="clean_user", text="10000")
    good_vol_mid = u_good_vol.effective_message.message_id
    await start_handlers.dispatch_text_message(u_good_vol, ctx)
    from bot.ui import drain_background_deletes
    await drain_background_deletes(ctx)
    result_bot_mid = u_good_vol.effective_message.replies[-1]["message_id"]
    assert (PUBLIC_ID, good_vol_mid) in bot.deleted_messages

    # Next navigation replaces the result screen itself!
    await tap_button(PUBLIC_ID, t("en", "btn_main_menu"), ctx, username="clean_user")
    assert (PUBLIC_ID, result_bot_mid) in bot.deleted_messages

    # SINGLE_SCREEN_ENABLED=false disables BOTH bot-screen replacement AND user-message deletion!
    bot.deleted_messages.clear()
    s_off = Settings(
        bot_token=FAKE_TOKEN,
        owner_telegram_id=_2_OWNER_ID,
        database_url=FAKE_DB_URL,
        single_screen_enabled=False,
    )
    ctx_off = FakeContext(bot, {"db": db, "cache": BotCache(), "settings": s_off, "rate_limiter": RateLimiter()})
    u_off = FakeUpdate(PUBLIC_ID, username="clean_user", text="/menu")
    await start_handlers.menu_command(u_off, ctx_off)
    assert bot.deleted_messages == []

    # Version 1.21.0 & single db/schema.sql check
    assert BOT_VERSION == "2.2.4"
    assert HealthState().build_payload()["version"] == "2.2.4"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 2.1.0" in raw_sql[:400]
    assert "'pending_review'" in raw_sql
    assert "idx_events_needs_review_subcat_created" in raw_sql
    assert "flagged before reason tracking" in raw_sql


# ===========================================================================
# Section 4: test_event_retention_and_single_screen.py
# ===========================================================================

import asyncio
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from telegram import ReplyKeyboardMarkup

from bot.cache import BotCache
from bot.checkers.alpha import AlphaChecker
from bot.checkers.announcements import AnnouncementChecker
from bot.checkers.web3 import Web3Checker
from bot.config import BOT_VERSION, EVENT_RETENTION_DAYS
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.handlers import start as start_handlers
from bot.health import HealthState
from bot.i18n import BTN_LANG_BN, BTN_LANG_EN, t
from bot.security import RateLimiter
from bot.services.events import EventCandidate, EventService, is_past_retention_window
from bot.services.notify import NotificationService
from bot.ui import show_screen
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    InMemoryStore,
    extract_button_texts,
    tap_button,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
_3_NOW_REF = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
_3_OWNER_ID = 99001


def _3__make_spot_candidate(
    source_event_id: str,
    *,
    start_at: datetime,
    end_at: datetime,
    title: str = "BNB Spot Trading Tournament",
    is_manual: bool = False,
    prize: str = "400 BNB",
) -> EventCandidate:
    return EventCandidate(
        source="manual" if is_manual else "binance_announcement",
        source_event_id=source_event_id,
        event_type="spot_tournament",
        start_at=start_at,
        end_at=end_at,
        prize_pool_text=prize,
        prize_pool_amount=Decimal(prize.split()[0]),
        prize_token=prize.split()[1],
        official_url=f"https://www.binance.com/en/support/announcement/detail/{source_event_id}",
        detail_en={
            "title": title,
            "short_title": title[:26],
            "how_to_join": "Join and trade BNB/USDT.",
            "reward_text": prize,
            "rank_table_json": [
                {"rank_range": "1-1000", "reward": prize, "amount": prize.split()[0], "token": prize.split()[1]}
            ],
            "extra_json": {
                "pairs": ["BNB/USDT"],
                "min_volume": "500 USD",
                "leaderboard_after_1000": {
                    "after_1000_count": 200,
                    "after_1000_total_volume": "100000",
                    "reward_per_1000_usd": "0.8",
                    "proportional_pool": "80",
                    "cap_per_user": "0.5",
                },
            },
        },
        detail_bn={
            "title": f"বাংলা {title}",
            "short_title": f"বাংলা {title[:18]}",
            "how_to_join": "জয়েন করে BNB/USDT ট্রেড করুন।",
            "reward_text": prize,
            "rank_table_json": [
                {"rank_range": "1-1000", "reward": prize, "amount": prize.split()[0], "token": prize.split()[1]}
            ],
            "extra_json": {
                "pairs": ["BNB/USDT"],
                "min_volume": "500 USD",
                "leaderboard_after_1000": {
                    "after_1000_count": 200,
                    "after_1000_total_volume": "100000",
                    "reward_per_1000_usd": "0.8",
                    "proportional_pool": "80",
                    "cap_per_user": "0.5",
                },
            },
        },
        is_manual=is_manual,
    )


# ---------------------------------------------------------------------------
# 1. Event Retention: 19 / 20 / 21-day boundaries, long running kept, cascade & audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_event_retention_boundary_19_20_21_days_cascade_and_audit() -> None:
    assert EVENT_RETENTION_DAYS == 20
    assert is_past_retention_window(_3_NOW_REF - timedelta(days=19), now_utc=_3_NOW_REF) is False
    assert is_past_retention_window(_3_NOW_REF - timedelta(days=20), now_utc=_3_NOW_REF) is True
    assert is_past_retention_window(_3_NOW_REF - timedelta(days=21), now_utc=_3_NOW_REF) is True
    assert is_past_retention_window(_3_NOW_REF + timedelta(days=5), now_utc=_3_NOW_REF) is False
    assert is_past_retention_window(None, now_utc=_3_NOW_REF) is False

    db = InMemoryDatabase()
    cache = BotCache()
    svc = EventService(db=db, cache=cache)

    # 1. Ended 19 days ago -> MUST BE KEPT
    ev19, _ = await svc.ingest_candidate(
        _3__make_spot_candidate(
            "ended-19d",
            start_at=_3_NOW_REF - timedelta(days=25),
            end_at=_3_NOW_REF - timedelta(days=19),
            title="Ended 19 Days Ago",
        ),
        now_utc=_3_NOW_REF,
        allow_ended=True,
        notify=False,
    )
    # 2. Ended exactly 20 days ago -> MUST BE DELETED
    ev20, _ = await svc.ingest_candidate(
        _3__make_spot_candidate(
            "ended-20d",
            start_at=_3_NOW_REF - timedelta(days=28),
            end_at=_3_NOW_REF - timedelta(days=20),
            title="Ended 20 Days Ago",
        ),
        now_utc=_3_NOW_REF,
        allow_ended=True,
        notify=False,
    )
    # 3. Ended 21 days ago -> MUST BE DELETED
    ev21, _ = await svc.ingest_candidate(
        _3__make_spot_candidate(
            "ended-21d",
            start_at=_3_NOW_REF - timedelta(days=30),
            end_at=_3_NOW_REF - timedelta(days=21),
            title="Ended 21 Days Ago",
        ),
        now_utc=_3_NOW_REF,
        allow_ended=True,
        notify=False,
    )
    assert ev19 and ev20 and ev21

    # Attach related rows (snapshots, defi vaults/mints, notifications_log) to ev19 and ev21
    for ev_row in (ev19, ev20, ev21):
        eid = str(ev_row["id"])
        await db.insert_leaderboard_snapshot(eid, f"hash-{eid}", [{"rank": 1}], 100, Decimal("5000"))
        await db.upsert_defi_vault(
            {
                "event_id": eid,
                "chain_id": 1,
                "receipt_token": "0x" + "a" * 40,
                "receipt_decimals": 6,
                "deposit_token": "USDC",
                "min_deposit": Decimal("10"),
                "start_block": 100,
                "last_scanned_block": 200,
            }
        )
        await db.insert_defi_mints_batch(
            eid,
            [{"tx_hash": "0x" + "b" * 64, "log_index": 0, "block_number": 101, "recipient": "0x" + "c" * 40, "amount_raw": 100}],
        )
        await db.log_notification(eid, "new_event", "new_event", 5, 0)

    summary = await svc.run_retention_cleanup(now_utc=_3_NOW_REF)
    assert summary["deleted_events"] == 2
    assert summary["deleted_notifications"] == 2
    assert summary["tombstones_recorded"] == 2

    # 19-day event + all its child rows survived
    assert await db.get_event(ev19["id"]) is not None
    assert await db.get_event_detail(ev19["id"], "en") is not None
    assert await db.get_latest_leaderboard(ev19["id"]) is not None
    assert await db.get_defi_vault(ev19["id"]) is not None
    assert await db.has_notification_been_sent(ev19["id"], "new_event", "new_event") is True

    # 20-day & 21-day events + all child rows safely cascaded
    for dead in (ev20, ev21):
        did = str(dead["id"])
        assert await db.get_event(did) is None
        assert await db.get_event_detail(did, "en") is None
        assert await db.get_event_detail(did, "bn") is None
        assert await db.get_latest_leaderboard(did) is None
        assert await db.get_defi_vault(did) is None
        assert not any(k[0] == did for k in db.store.defi_mints)
        assert not any(str(n.get("event_id")) == did for n in db.store.notifications_log)
        assert await db.is_event_tombstoned("binance_announcement", dead["source_event_id"]) is True

    # Audit log recorded the retention run & deleted count
    retention_audits = [a for a in db.store.audit_log if a["action"] == "event_retention_prune"]
    assert len(retention_audits) == 1
    assert retention_audits[0]["details"]["deleted_count"] == 2
    assert retention_audits[0]["details"]["deleted_notifications"] == 2
    assert retention_audits[0]["details"]["retention_days"] == 20


# ---------------------------------------------------------------------------
# 2. Running Long Event Kept + Admin-Hidden/Manual Rules + Owner-Locked Exemption
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retention_keeps_long_running_event_and_applies_same_rule_to_hidden_and_manual() -> None:
    db = InMemoryDatabase()
    svc = EventService(db=db)

    # Running 90-day event added 80 days ago -> STILL RUNNING, MUST NEVER BE DELETED
    ev_long, _ = await svc.ingest_candidate(
        _3__make_spot_candidate(
            "long-running-90d",
            start_at=_3_NOW_REF - timedelta(days=80),
            end_at=_3_NOW_REF + timedelta(days=10),
            title="Long Running 90d Campaign",
        ),
        now_utc=_3_NOW_REF,
        notify=False,
    )
    assert ev_long is not None
    # Simulate created_at 80 days ago (retention is based on end_at, NOT add date!)
    db.store.events[str(ev_long["id"])]["created_at"] = _3_NOW_REF - timedelta(days=80)

    # Admin-hidden event ended 21 days ago -> DELETED by same 20-day rule
    ev_hidden, _ = await svc.ingest_candidate(
        _3__make_spot_candidate(
            "hidden-old-21d",
            start_at=_3_NOW_REF - timedelta(days=30),
            end_at=_3_NOW_REF - timedelta(days=21),
            title="Hidden Old Event",
        ),
        now_utc=_3_NOW_REF,
        allow_ended=True,
        notify=False,
    )
    assert ev_hidden is not None
    await db.update_event_fields(ev_hidden["id"], {"is_hidden": True, "status": "hidden"})

    # Manual event (has default locked_fields like start_at/end_at) ended 21 days ago -> DELETED by same rule
    ev_manual, _ = await svc.ingest_candidate(
        _3__make_spot_candidate(
            "manual-old-21d",
            start_at=_3_NOW_REF - timedelta(days=30),
            end_at=_3_NOW_REF - timedelta(days=21),
            title="Manual Old Event",
            is_manual=True,
        ),
        now_utc=_3_NOW_REF,
        allow_ended=True,
        notify=False,
    )
    assert ev_manual is not None

    # Owner-locked explicit retention_exempt event ended 25 days ago -> KEPT (documented exemption)
    ev_exempt, _ = await svc.ingest_candidate(
        _3__make_spot_candidate(
            "owner-exempt-25d",
            start_at=_3_NOW_REF - timedelta(days=35),
            end_at=_3_NOW_REF - timedelta(days=25),
            title="Owner Exempt Archive Event",
        ),
        now_utc=_3_NOW_REF,
        allow_ended=True,
        notify=False,
    )
    assert ev_exempt is not None
    await db.update_event_fields(ev_exempt["id"], {"locked_fields": ["retention_exempt"]})

    res = await svc.run_retention_cleanup(now_utc=_3_NOW_REF)
    assert res["deleted_events"] == 2
    assert await db.get_event(ev_long["id"]) is not None
    assert await db.get_event(ev_exempt["id"]) is not None
    assert await db.get_event(ev_hidden["id"]) is None
    assert await db.get_event(ev_manual["id"]) is None


# ---------------------------------------------------------------------------
# 3. Anti-Resurrection Across Announcements, Alpha, Web3 Checkers & EventService
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_checkers_and_event_service_never_resurrect_tombstoned_or_over_20d_ended_events() -> None:
    db = InMemoryDatabase()
    svc = EventService(db=db)

    # Create & prune an expired announcement event -> creates tombstone for code "tomb-ann-1"
    ev_old, _ = await svc.ingest_candidate(
        _3__make_spot_candidate(
            "tomb-ann-1",
            start_at=_3_NOW_REF - timedelta(days=30),
            end_at=_3_NOW_REF - timedelta(days=22),
            title="Old Tombstoned Spot Tournament",
        ),
        now_utc=_3_NOW_REF,
        allow_ended=True,
        notify=False,
    )
    assert ev_old is not None
    await svc.run_retention_cleanup(now_utc=_3_NOW_REF)
    assert await db.get_event(ev_old["id"]) is None
    assert await db.is_event_tombstoned("binance_announcement", "tomb-ann-1") is True

    # 1. EventService blocks resurrection of tombstoned event AND blocks brand-new >20d-ended event
    ev_res, act_res = await svc.ingest_candidate(
        _3__make_spot_candidate(
            "tomb-ann-1",
            start_at=_3_NOW_REF - timedelta(days=30),
            end_at=_3_NOW_REF - timedelta(days=22),
        ),
        now_utc=_3_NOW_REF,
        notify=False,
    )
    assert ev_res is None and act_res == "skipped_tombstoned"

    ev_exp, act_exp = await svc.ingest_candidate(
        _3__make_spot_candidate(
            "never-seen-25d-old",
            start_at=_3_NOW_REF - timedelta(days=35),
            end_at=_3_NOW_REF - timedelta(days=25),
        ),
        now_utc=_3_NOW_REF,
        notify=False,
    )
    assert ev_exp is None and act_exp == "skipped_expired_retention"
    assert await db.get_event_by_source("binance_announcement", "never-seen-25d-old") is None

    # 2. AnnouncementChecker skips tombstoned article with ZERO detail HTTP fetch,
    #    skips >20d-ended unseen announcement, and STILL ingests a long-running event!
    detail_fetches: dict[str, int] = {}

    class _FakeCMS:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            if "list" in url:
                if (params or {}).get("catalogId") == 93 and (params or {}).get("pageNo") == 1:
                    return {
                        "data": {
                            "catalogs": [
                                {
                                    "articles": [
                                        {"code": "tomb-ann-1", "title": "BNB Spot Trading Tournament"},
                                        {"code": "old-unseen-25d", "title": "ETH Spot Trading Tournament"},
                                        {"code": "long-live-ann", "title": "SOL Spot Trading Tournament"},
                                    ]
                                }
                            ]
                        }
                    }
                return {"data": {"catalogs": []}}
            code = (params or {}).get("articleCode", "")
            detail_fetches[code] = detail_fetches.get(code, 0) + 1
            if code == "old-unseen-25d":
                return {
                    "data": {
                        "body": (
                            "ETH Spot Trading Tournament. Promotion Period: 2026-11-10 00:00 (UTC) "
                            "to 2026-11-18 23:59 (UTC). Total prize pool: 200 ETH. "
                            "Trade ETH/USDT. 1st Place: 200 ETH."
                        )
                    }
                }
            return {
                "data": {
                    "body": (
                        "SOL Spot Trading Tournament. Promotion Period: 2026-10-01 00:00 (UTC) "
                        "to 2026-12-25 23:59 (UTC). Total prize pool: 500 SOL. "
                        "Trade SOL/USDT. 1st Place: 500 SOL."
                    )
                }
            }

    ann = AnnouncementChecker(_FakeCMS(), svc, db)  # type: ignore[arg-type]
    cands = await ann.discover_candidates(now_utc=_3_NOW_REF)
    assert detail_fetches.get("tomb-ann-1", 0) == 0  # Tombstone skipped BEFORE detail fetch!
    assert [c.source_event_id for c in cands] == ["long-live-ann"]

    # 3. AlphaChecker & Web3Checker skip >20d-ended items and tombstoned items
    await db.record_event_tombstone("binance_alpha", "alpha-tomb-1")
    await db.record_event_tombstone("binance_web3_defi", "defi-tomb-1")
    old_end_ms = int((_3_NOW_REF - timedelta(days=25)).timestamp() * 1000)
    old_start_ms = int((_3_NOW_REF - timedelta(days=30)).timestamp() * 1000)
    live_end_ms = int((_3_NOW_REF + timedelta(days=5)).timestamp() * 1000)
    live_start_ms = int((_3_NOW_REF - timedelta(days=1)).timestamp() * 1000)

    class _FakeAlphaWeb3Http:
        async def get_json(self, url: str, **kwargs: Any) -> dict[str, Any]:
            if "alpha" in url:
                return {
                    "data": [
                        {
                            "id": "alpha-tomb-1",
                            "title": "Tomb Alpha",
                            "startTime": live_start_ms,
                            "endTime": live_end_ms,
                            "detailUrl": "https://www.binance.com/en/alpha/1",
                            "tokenSymbol": "XYZ",
                            "perUserAmount": "100",
                        },
                        {
                            "id": "alpha-old-25d",
                            "title": "Expired Alpha",
                            "startTime": old_start_ms,
                            "endTime": old_end_ms,
                            "detailUrl": "https://www.binance.com/en/alpha/2",
                            "tokenSymbol": "XYZ",
                            "perUserAmount": "100",
                        },
                        {
                            "id": "alpha-live-1",
                            "title": "Live Alpha",
                            "startTime": live_start_ms,
                            "endTime": live_end_ms,
                            "detailUrl": "https://www.binance.com/en/alpha/3",
                            "tokenSymbol": "XYZ",
                            "perUserAmount": "100",
                        },
                    ]
                }
            return {
                "data": [
                    {
                        "campaignId": "defi-tomb-1",
                        "title": "Tomb DeFi",
                        "startTime": live_start_ms,
                        "endTime": live_end_ms,
                        "detailUrl": "https://web3.binance.com/en/defi/1",
                        "rewardPool": "50000 USDC",
                    },
                    {
                        "campaignId": "defi-old-25d",
                        "title": "Expired DeFi",
                        "startTime": old_start_ms,
                        "endTime": old_end_ms,
                        "detailUrl": "https://web3.binance.com/en/defi/2",
                        "rewardPool": "50000 USDC",
                    },
                    {
                        "campaignId": "defi-live-1",
                        "title": "Live DeFi",
                        "startTime": live_start_ms,
                        "endTime": live_end_ms,
                        "detailUrl": "https://web3.binance.com/en/defi/3",
                        "rewardPool": "50000 USDC",
                    },
                ]
            }

    alpha_chk = AlphaChecker(_FakeAlphaWeb3Http(), svc, db, allow_retired_endpoint=True)  # type: ignore[arg-type]
    web3_chk = Web3Checker(_FakeAlphaWeb3Http(), svc, db, allow_retired_defi_endpoint=True)  # type: ignore[arg-type]
    assert [c.source_event_id for c in await alpha_chk.discover_candidates(now_utc=_3_NOW_REF)] == ["alpha-live-1"]
    assert [c.source_event_id for c in await web3_chk.discover_defi_candidates(now_utc=_3_NOW_REF)] == ["defi-live-1"]


# ---------------------------------------------------------------------------
# 4. Single-Screen Navigation: Replace, Edit-in-Place, BN+EN, Back/Main, Admin & Wizard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_screen_navigation_bn_en_calculator_admin_wizard_and_edit_in_place() -> None:
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.ensure_owner(_3_OWNER_ID)
    svc = EventService(db=db, cache=cache)
    ev, _ = await svc.ingest_candidate(
        _3__make_spot_candidate(
            "nav-spot-1",
            start_at=_3_NOW_REF - timedelta(days=1),
            end_at=_3_NOW_REF + timedelta(days=5),
            title="BNB Spot Nav Test",
        ),
        now_utc=_3_NOW_REF,
        notify=False,
    )
    assert ev is not None

    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "event_service": svc,
            "rate_limiter": RateLimiter(max_actions=50, window_seconds=60.0),
        },
    )

    # A. Public user BN + EN full flow: every screen transition deletes the previous bot screen
    uid = 41001
    user_sent_msg_ids: list[int] = []
    bot_screen_ids: list[int] = []

    u_start = FakeUpdate(uid, username="alice", text="/start")
    user_sent_msg_ids.append(u_start.effective_message.message_id)
    await start_handlers.start_command(u_start, ctx)
    bot_screen_ids.append(u_start.effective_message.replies[-1]["message_id"])

    # Pick English -> Main Menu (deletes language prompt)
    r_main = await tap_button(uid, BTN_LANG_EN, ctx, username="alice")
    bot_screen_ids.append(r_main["message_id"])
    assert (uid, bot_screen_ids[0]) in bot.deleted_messages

    # Main Menu -> Binance Internal -> Spot Trading Tournament -> Event Card -> Official Link -> Back -> Main Menu
    sess = await db.get_user_session(uid)
    assert sess is not None
    cat_btn = next(k for k, v in sess["button_map"].items() if v.get("action") == "cat" and "Internal" in k)
    r_cat = await tap_button(uid, cat_btn, ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_cat["message_id"])

    sess = await db.get_user_session(uid)
    assert sess is not None
    sub_btn = next(k for k, v in sess["button_map"].items() if v.get("action") == "sub")
    r_sub = await tap_button(uid, sub_btn, ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_sub["message_id"])

    # Open event card
    sess = await db.get_user_session(uid)
    assert sess is not None
    ev_btn = next(k for k, v in sess["button_map"].items() if v.get("action") == "ev")
    r_card = await tap_button(uid, ev_btn, ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_card["message_id"])

    # Open Calculator input step -> enter volume -> result screen replaces input screen -> Main Menu replaces result
    r_calc_in = await tap_button(uid, t("en", "btn_calc_reward"), ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_calc_in["message_id"])

    r_calc_res = await tap_button(uid, "10000", ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_calc_res["message_id"])

    r_home = await tap_button(uid, t("en", "btn_main_menu"), ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_home["message_id"])

    # Switch to Bengali (BN) -> verify BN navigation also keeps only 1 screen visible
    r_set = await tap_button(uid, t("en", "btn_settings"), ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_set["message_id"])

    r_lang = await tap_button(uid, t("en", "btn_change_lang"), ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_lang["message_id"])

    r_bn_main = await tap_button(uid, BTN_LANG_BN, ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_bn_main["message_id"])
    assert isinstance(r_bn_main["reply_markup"], ReplyKeyboardMarkup)

    # Every previous bot screen message AND user's own nav messages were deleted; ONLY the latest screen remains live!
    deleted_ids = {mid for cid, mid in bot.deleted_messages if cid == uid}
    assert set(bot_screen_ids[:-1]).issubset(deleted_ids)
    assert bot_screen_ids[-1] not in deleted_ids
    for umid in user_sent_msg_ids:
        assert umid in deleted_ids

    # B. Explicit edit-in-place when ReplyKeyboard is unchanged (prefer_edit=True),
    #    including silent "Message is not modified" and clean fallback when uneditable
    u_ed = FakeUpdate(uid, text="refresh")
    cur_mid = bot_screen_ids[-1]
    cur_sess = await db.get_user_session(uid)
    assert cur_sess is not None
    await show_screen(
        u_ed,
        ctx,
        screen=cur_sess["screen"],
        text="Updated in-place text",
        rows=cur_sess["keyboard_rows"],
        button_map=cur_sess["button_map"],
        lang="bn",
        prefer_edit=True,
    )
    assert any(e["message_id"] == cur_mid and e["text"] == "Updated in-place text" for e in bot.edited_messages)
    assert cur_mid not in {mid for _, mid in bot.deleted_messages}
    assert u_ed.effective_message.replies == []

    # Fallback to send-new + delete-old if edit fails with BadRequest("Message to edit not found")
    bot.uneditable_ids.add(cur_mid)
    u_fb = FakeUpdate(uid, text="refresh")
    await show_screen(
        u_fb,
        ctx,
        screen=cur_sess["screen"],
        text="Fallback after edit failed",
        rows=cur_sess["keyboard_rows"],
        button_map=cur_sess["button_map"],
        lang="bn",
        prefer_edit=True,
    )
    from bot.ui import drain_background_deletes
    await drain_background_deletes(ctx)
    assert len(u_fb.effective_message.replies) == 1
    assert (uid, cur_mid) in bot.deleted_messages

    # C. Owner/Admin panel + Edit Field input -> bad input error -> valid confirm replaces previous screen
    await db.upsert_user(_3_OWNER_ID, "owner")
    await db.set_user_language(_3_OWNER_ID, "en")
    u_adm = FakeUpdate(_3_OWNER_ID, username="owner", text="/admin")
    await admin_handlers.admin_command(u_adm, ctx)
    adm_panel_mid = u_adm.effective_message.replies[-1]["message_id"]

    adm_sess0 = await db.get_user_session(_3_OWNER_ID)
    assert adm_sess0 is not None
    all_ev_btn = next(k for k, v in adm_sess0["button_map"].items() if v.get("action") == "adm_events")
    r_manage = await tap_button(_3_OWNER_ID, all_ev_btn, ctx, username="owner")
    assert (_3_OWNER_ID, adm_panel_mid) in bot.deleted_messages

    adm_sess1 = await db.get_user_session(_3_OWNER_ID)
    assert adm_sess1 is not None
    run_btn = next(
        k for k, v in adm_sess1["button_map"].items()
        if v.get("action") == "adm_list" and v.get("filter") == "running"
    )
    r_run = await tap_button(_3_OWNER_ID, run_btn, ctx, username="owner")
    assert (_3_OWNER_ID, r_manage["message_id"]) in bot.deleted_messages

    adm_sess = await db.get_user_session(_3_OWNER_ID)
    assert adm_sess is not None
    adm_ev_btn = next(k for k, v in adm_sess["button_map"].items() if v.get("action") == "adm_ev")
    r_ev_act = await tap_button(_3_OWNER_ID, adm_ev_btn, ctx, username="owner")
    assert (_3_OWNER_ID, r_run["message_id"]) in bot.deleted_messages

    # Open Edit Field -> end_at -> send invalid bad input -> send valid date
    ev_act_sess = await db.get_user_session(_3_OWNER_ID)
    assert ev_act_sess is not None
    edit_btn = next(k for k, v in ev_act_sess["button_map"].items() if v.get("action") == "adm_edit_start")
    r_edit_menu = await tap_button(_3_OWNER_ID, edit_btn, ctx, username="owner")
    assert (_3_OWNER_ID, r_ev_act["message_id"]) in bot.deleted_messages
    edit_sess = await db.get_user_session(_3_OWNER_ID)
    assert edit_sess is not None
    end_btn = next(k for k, v in edit_sess["button_map"].items() if v.get("field") == "end_at")
    r_prompt = await tap_button(_3_OWNER_ID, end_btn, ctx, username="owner")
    assert (_3_OWNER_ID, r_edit_menu["message_id"]) in bot.deleted_messages

    # Bad date sends transient validation prompt and deletes previous input prompt
    r_bad_date = await tap_button(_3_OWNER_ID, "not-a-valid-date", ctx, username="owner")
    assert (_3_OWNER_ID, r_prompt["message_id"]) in bot.deleted_messages

    # Valid date shows updated event action confirm screen and deletes the validation error prompt!
    r_confirm = await tap_button(_3_OWNER_ID, "2026-12-28 23:59", ctx, username="owner")
    assert (_3_OWNER_ID, r_bad_date["message_id"]) in bot.deleted_messages
    assert "end_at" in r_confirm["text"] or "Saved" in r_confirm["text"] or "Updated" in r_confirm["text"]


# ---------------------------------------------------------------------------
# 5. Notifications Preserved + 48h Undeletable Silent + Already-Deleted Ignored
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notifications_preserved_48h_limit_silent_and_already_deleted_ignored() -> None:
    from bot.ui import drain_background_deletes

    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.ensure_owner(_3_OWNER_ID)
    await db.upsert_user(_3_OWNER_ID, "owner")
    await db.set_user_language(_3_OWNER_ID, "en")
    uid = 42001
    await db.upsert_user(uid, "bob")
    await db.set_user_language(uid, "en")

    notifier = NotificationService(db=db, bot=bot, cache=cache, owner_telegram_id=_3_OWNER_ID)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    ev, _ = await svc.ingest_candidate(
        _3__make_spot_candidate(
            "notif-preserve-1",
            start_at=_3_NOW_REF - timedelta(hours=1),
            end_at=_3_NOW_REF + timedelta(days=3),
            title="Notification Preserve Spot",
        ),
        now_utc=_3_NOW_REF,
        notify=True,
    )
    assert ev is not None

    # Capture ALL notification message IDs (new_event to user + owner, missing_event_id to owner)
    notif_msg_ids = {m["message_id"] for m in bot.sent_messages}
    assert len(notif_msg_ids) >= 2

    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "event_service": svc,
            "rate_limiter": RateLimiter(max_actions=50, window_seconds=60.0),
        },
    )

    # User opens /start and navigates multiple screens -> NONE of the notifications may be deleted!
    u1 = FakeUpdate(uid, username="bob", text="/start")
    await start_handlers.start_command(u1, ctx)
    s1_mid = u1.effective_message.replies[-1]["message_id"]

    s1_sess = await db.get_user_session(uid)
    assert s1_sess is not None
    cat_btn = next(k for k, v in s1_sess["button_map"].items() if v.get("action") == "cat")
    r2 = await tap_button(uid, cat_btn, ctx, username="bob")
    s2_mid = r2["message_id"]
    assert (uid, s1_mid) in bot.deleted_messages

    # Owner had a screen open, received a missing-event-id notification -> owner's screen_message_id preserved,
    # notification NEVER deleted!
    u_own = FakeUpdate(_3_OWNER_ID, username="owner", text="/admin")
    await admin_handlers.admin_command(u_own, ctx)
    own_s1 = u_own.effective_message.replies[-1]["message_id"]
    await notifier.notify_owner_missing_event_id(ev)
    all_notif_ids = {m["message_id"] for m in bot.sent_messages}
    own_sess_after_notif = await db.get_user_session(_3_OWNER_ID)
    assert own_sess_after_notif is not None
    assert own_sess_after_notif["screen_message_id"] == own_s1  # Notification did NOT overwrite screen ID!

    u_own2 = FakeUpdate(_3_OWNER_ID, username="owner", text="/admin")
    await admin_handlers.admin_command(u_own2, ctx)
    await drain_background_deletes(ctx)
    assert (_3_OWNER_ID, own_s1) in bot.deleted_messages
    all_deleted = {mid for _, mid in bot.deleted_messages}
    assert all_deleted.isdisjoint(all_notif_ids)

    # 48h Telegram deletion limit: screen sent 48h+1m ago is NOT passed to delete_message & causes ZERO error
    u_48_old = FakeUpdate(uid, text="old-screen")
    t_old = _3_NOW_REF - timedelta(hours=48, minutes=1)
    sent_old = await show_screen(
        u_48_old,
        ctx,
        screen="main_menu",
        text="Old >48h screen",
        rows=[["A"]],
        button_map={"A": {"action": "main"}},
        lang="en",
        now_utc=t_old,
    )
    old_mid = sent_old.message_id
    await drain_background_deletes(ctx)
    assert (uid, s2_mid) in bot.deleted_messages

    bot.deleted_messages.clear()
    u_now = FakeUpdate(uid, text="new-screen")
    sent_now = await show_screen(
        u_now,
        ctx,
        screen="settings",
        text="Fresh screen after 48h",
        rows=[["B"]],
        button_map={"B": {"action": "main"}},
        lang="en",
        now_utc=_3_NOW_REF,
    )
    assert (uid, old_mid) not in bot.deleted_messages  # Left silently (>=48h)!
    assert sent_now.message_id != old_mid

    # 47h 59m old screen IS still deleted cleanly
    t_47 = _3_NOW_REF - timedelta(hours=47, minutes=59)
    await db.update_user_session_screen_message(uid, screen_message_id=sent_now.message_id, screen_message_sent_at=t_47)
    cache.invalidate_session(uid)
    u_47_next = FakeUpdate(uid, text="next-47")
    sent_47_next = await show_screen(
        u_47_next,
        ctx,
        screen="main_menu",
        text="Replaced 47h59m screen",
        rows=[["A"]],
        button_map={"A": {"action": "main"}},
        lang="en",
        now_utc=_3_NOW_REF,
    )
    await drain_background_deletes(ctx)
    assert (uid, sent_now.message_id) in bot.deleted_messages

    # Already-deleted (MessageToDeleteNotFound) & undeletable errors are ignored silently without crashing
    bot.missing_delete_ids.add(sent_47_next.message_id)
    u_missing = FakeUpdate(uid, text="missing-del")
    sent_after_missing = await show_screen(
        u_missing,
        ctx,
        screen="settings",
        text="Works even if old deleted",
        rows=[["B"]],
        button_map={"B": {"action": "main"}},
        lang="en",
        now_utc=_3_NOW_REF,
    )
    assert sent_after_missing is not None

    bot.undeletable_ids.add(sent_after_missing.message_id)
    u_undel = FakeUpdate(uid, text="undel")
    sent_after_undel = await show_screen(
        u_undel,
        ctx,
        screen="main_menu",
        text="Works even if old undeletable",
        rows=[["A"]],
        button_map={"A": {"action": "main"}},
        lang="en",
        now_utc=_3_NOW_REF,
    )
    assert sent_after_undel is not None


# ---------------------------------------------------------------------------
# 6. Restart-Safe Screen Persistence + Rapid Taps + Rate-Limit Notice Cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restart_persistence_rapid_taps_zero_orphans_and_rate_limit_cleanup() -> None:
    from bot.ui import drain_background_deletes

    shared_store = InMemoryStore()
    db_before = InMemoryDatabase(shared_store)
    bot = FakeBot()
    uid = 43001
    await db_before.upsert_user(uid, "charlie")
    await db_before.set_user_language(uid, "en")

    # Worker 1 sends Screen 1
    ctx1 = FakeContext(bot, {"db": db_before, "cache": BotCache(), "rate_limiter": RateLimiter()})
    u1 = FakeUpdate(uid, username="charlie", text="/start")
    await start_handlers.start_command(u1, ctx1)
    pre_restart_mid = u1.effective_message.replies[-1]["message_id"]

    # Simulate FULL WORKER RESTART (brand-new DB handle & empty BotCache, same Postgres store)
    # Also simulate 30h elapsed (>24h session TTL, still <48h Telegram delete window!)
    _ref_now = datetime.now(timezone.utc)
    shared_store.user_sessions[uid]["expires_at"] = _ref_now - timedelta(hours=6)
    shared_store.user_sessions[uid]["screen_message_sent_at"] = _ref_now - timedelta(hours=30)
    db_after = InMemoryDatabase(shared_store)
    ctx2 = FakeContext(bot, {"db": db_after, "cache": BotCache(), "rate_limiter": RateLimiter()})

    # Even prune_expired_sessions keeps the <48h session row intact so single-screen delete still works!
    assert await db_after.prune_expired_sessions(now_utc=_ref_now) == 0

    u2 = FakeUpdate(uid, username="charlie", text="/start")
    await start_handlers.start_command(u2, ctx2)
    await drain_background_deletes(ctx2)
    post_restart_mid = u2.effective_message.replies[-1]["message_id"]
    assert (uid, pre_restart_mid) in bot.deleted_messages
    assert post_restart_mid != pre_restart_mid

    # Rapid concurrent taps (10 simultaneous show_screen calls) -> ZERO orphan screens!
    bot.deleted_messages.clear()
    rapid_sent_ids: list[int] = []

    async def _rapid_tap(idx: int) -> None:
        u_r = FakeUpdate(uid, username="charlie", text=f"tap-{idx}")
        msg = await show_screen(
            u_r,
            ctx2,
            screen=f"screen_{idx}",
            text=f"Rapid screen {idx}",
            rows=[[f"Btn {idx}"]],
            button_map={f"Btn {idx}": {"action": "main"}},
            lang="en",
        )
        rapid_sent_ids.append(msg.message_id)

    await asyncio.gather(*(_rapid_tap(i) for i in range(10)))
    await drain_background_deletes(ctx2)
    assert len(rapid_sent_ids) == 10
    final_sess = await db_after.get_user_session(uid)
    assert final_sess is not None
    final_mid = final_sess["screen_message_id"]
    assert final_mid in rapid_sent_ids

    deleted_set = {mid for cid, mid in bot.deleted_messages if cid == uid}
    expected_deleted = {post_restart_mid} | (set(rapid_sent_ids) - {final_mid})
    assert expected_deleted.issubset(deleted_set)
    assert final_mid not in deleted_set  # ONLY the single latest screen remains visible!

    # Rate-limit pause notice is tracked & cleaned up on next navigation after pause ends
    rl = RateLimiter(max_actions=2, window_seconds=60.0)
    ctx_rl = FakeContext(bot, {"db": db_after, "cache": ctx2.bot_data["cache"], "rate_limiter": rl})
    t_past = datetime.now(timezone.utc) - timedelta(minutes=5)
    assert await start_handlers.enforce_rate_limit(FakeUpdate(uid, text="a"), ctx_rl, now_utc=t_past) is True
    assert await start_handlers.enforce_rate_limit(FakeUpdate(uid, text="b"), ctx_rl, now_utc=t_past) is True
    u_lim = FakeUpdate(uid, text="c")
    assert await start_handlers.enforce_rate_limit(u_lim, ctx_rl, now_utc=t_past) is False
    assert len(u_lim.effective_message.replies) == 1
    pause_notice_mid = u_lim.effective_message.replies[0]["message_id"]
    # Active screen was NOT deleted while user is paused
    assert final_mid not in {mid for _, mid in bot.deleted_messages}

    # Now (5 min later, pause already expired!) next navigation deletes BOTH old screen AND pause notice!
    u_after = FakeUpdate(uid, username="charlie", text="/menu")
    await start_handlers.menu_command(u_after, ctx_rl)
    await drain_background_deletes(ctx_rl)
    after_deleted = {mid for cid, mid in bot.deleted_messages if cid == uid}
    assert final_mid in after_deleted
    assert pause_notice_mid in after_deleted


# ---------------------------------------------------------------------------
# 7. Version v1.11.0 & Single db/schema.sql Verification
# ---------------------------------------------------------------------------


def test_version_1110_and_single_schema_sql_retention_and_screen_columns() -> None:
    assert BOT_VERSION == "2.2.4"
    assert HealthState().build_payload()["version"] == "2.2.4"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 2.1.0" in raw_sql[:400]
    assert "CREATE TABLE IF NOT EXISTS public.event_retention_tombstones" in raw_sql
    assert "screen_message_id bigint" in raw_sql
    assert "screen_message_sent_at timestamptz" in raw_sql
    assert "idx_event_retention_tombstones_url_rtrim" in raw_sql
    assert "idx_events_end_at" in raw_sql
    # Remains strictly non-destructive (strip SQL comments before checking DDL)
    ddl_sql = "\n".join(line.split("--", 1)[0] for line in raw_sql.splitlines())
    assert not re.search(r"\b(DROP\s+TABLE|TRUNCATE|DELETE\s+FROM|DROP\s+COLUMN)\b", ddl_sql, re.IGNORECASE)


# ===========================================================================
# Section 5: test_error_logs.py
# ===========================================================================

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
_4_FAKE_DB_URL = f"postgres://postgres:{FAKE_DB_PASS}@db.myproj.supabase.co:5432/postgres?sslmode=require"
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
        secrets=[FAKE_BOT_TOKEN, _4_FAKE_DB_URL, FAKE_DB_PASS, FAKE_RPC_URL, FAKE_RPC_KEY],
    )

    try:
        raise ConnectionError(
            f"Failed connecting to {_4_FAKE_DB_URL} with rpc {FAKE_RPC_URL} "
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
    assert re.fullmatch(r"ERR-20261212-\d{4}-[0-9A-F]{4}", entry["log_id"])
    assert entry["severity"] == "ERROR"
    assert entry["component"] == "leaderboard"
    assert Path(__file__).name in entry["traceback_short"]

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

    # 3. Appointed admin CAN view, download .txt & copy logs, CANNOT see or use Clear logs!
    await admin_handlers.admin_command(FakeUpdate(8101, text="/admin"), ctx)
    r_adm_logs = await tap_button(8101, "🧾 Error Logs", ctx)
    adm_btns = extract_button_texts(r_adm_logs["reply_markup"])
    assert "📄 Download Error Logs (.txt)" in adm_btns
    assert "📄 Download Last 50 (.txt)" in adm_btns
    assert "📋 Copy last 10 errors" in adm_btns
    assert "🗑 Clear logs" not in adm_btns

    # Direct Copy for Muse helper still works cleanly
    await admin_handlers._copy_error_log_for_muse(
        FakeUpdate(8101, text="📋 Copy for Muse"), ctx, entry["log_id"]
    )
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


# ===========================================================================
# Section 6: test_health.py
# ===========================================================================

import asyncio
import socket
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest

from bot.health import HealthServer, HealthState, get_health_port
from bot.services.error_log import ErrorLogService
from tests.conftest import FakeBot, InMemoryDatabase
from tests.test_acceptance import OWNER_ID


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.mark.asyncio
async def test_health_endpoints_get_head_404_post_405() -> None:
    db = InMemoryDatabase()
    await db.record_checker_run("announcements", True)
    await db.record_checker_run("leaderboard", True)

    state = HealthState(db=db, cache_ttl_seconds=30.0)
    state.set_bot_polling(True)
    server = HealthServer(state, host="127.0.0.1", port=0)
    port = await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            for path in ("/healthz", "/health", "/"):
                resp = await client.get(path)
                assert resp.status_code == 200
                assert "application/json" in resp.headers["content-type"]
                body = resp.json()
                assert body["status"] == "ok"
                assert body["service"] == "binance-events-bot"
                assert isinstance(body["uptime_seconds"], int)
                assert body["bot_polling"] is True
                assert body["database"] == "ok"
                assert "announcements" in body["checkers"]
                assert body["checkers"]["announcements"]["last_success_utc"] is not None
                assert body["checkers"]["announcements"]["last_error_utc"] is None
                assert body["version"]

            # HEAD works for cron monitors
            head_resp = await client.head("/healthz")
            assert head_resp.status_code == 200
            assert "application/json" in head_resp.headers["content-type"]
            assert int(head_resp.headers["content-length"]) > 0
            assert head_resp.content == b""

            # Unknown paths -> 404
            r404 = await client.get("/admin")
            assert r404.status_code == 404
            assert (await client.get("/not-a-real-route")).status_code == 404

            # POST rejected safely -> 405
            r405 = await client.post("/healthz", json={"hack": True})
            assert r405.status_code == 405
            assert "GET" in r405.headers.get("allow", "")
    finally:
        await server.stop()
    assert not server.is_running


@pytest.mark.asyncio
async def test_health_response_never_leaks_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_tok = "111222333:AAHSuperSecretHealthTestToken99999"
    secret_db = "postgres://postgres:UltraSecretDbPw777@db.proj.supabase.co:5432/postgres?sslmode=require"
    secret_rpc = "https://eth-mainnet.g.alchemy.com/v2/SUPERSECRETRPCKEY888888"
    monkeypatch.setenv("BOT_TOKEN", secret_tok)
    monkeypatch.setenv("DATABASE_URL", secret_db)
    monkeypatch.setenv("ETH_RPC_URL", secret_rpc)

    db = InMemoryDatabase()
    # Even if a checker's internal last_error string somehow contained a secret, health must NEVER emit it!
    await db.record_checker_run("onchain", False, f"RPC failed: {secret_rpc}")

    state = HealthState(db=db, cache_ttl_seconds=30.0)
    state.set_bot_polling(True)
    server = HealthServer(state, host="127.0.0.1", port=0)
    port = await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            resp = await client.get("/healthz")
            assert resp.status_code == 200
            raw = resp.text
            for secret in (secret_tok, secret_db, "UltraSecretDbPw777", secret_rpc, "SUPERSECRETRPCKEY888888"):
                assert secret not in raw
            data = resp.json()
            assert data["status"] == "degraded"  # checker failed -> degraded, still HTTP 200!
            assert data["checkers"]["onchain"]["last_error_utc"] is not None
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_health_degraded_db_still_returns_http_200() -> None:
    class FailingDB:
        async def list_checker_states(self) -> list[dict[str, Any]]:
            raise ConnectionError("Supabase temporarily unreachable")

    state = HealthState(db=FailingDB(), cache_ttl_seconds=30.0)
    state.set_bot_polling(True)
    server = HealthServer(state, host="127.0.0.1", port=0)
    port = await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            resp = await client.get("/healthz")
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "degraded"
            assert body["database"] == "degraded_network"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_health_caches_db_status_and_does_not_query_on_every_ping() -> None:
    class CountingCheckerDB(InMemoryDatabase):
        def __init__(self) -> None:
            super().__init__()
            self.list_calls = 0

        async def list_checker_states(self) -> list[dict[str, Any]]:
            self.list_calls += 1
            return await super().list_checker_states()

    db = CountingCheckerDB()
    await db.record_checker_run("announcements", True)
    state = HealthState(db=db, cache_ttl_seconds=30.0)
    state.set_bot_polling(True)
    server = HealthServer(state, host="127.0.0.1", port=0)
    port = await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            for _ in range(10):
                r = await client.get("/healthz")
                assert r.status_code == 200
            # 10 pings within TTL -> ONLY 1 DB query!
            assert db.list_calls == 1
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_health_binds_env_port_runs_alongside_polling_and_logs_bind_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    free_port = _find_free_port()
    monkeypatch.setenv("PORT", str(free_port))
    assert get_health_port() == free_port

    db = InMemoryDatabase()
    err_svc = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=OWNER_ID)

    state = HealthState(db=db, cache_ttl_seconds=30.0)
    server = HealthServer(state, host="0.0.0.0")  # picks up $PORT from env
    bound = await server.start()
    assert bound == free_port

    # Simulate polling task running concurrently without any real Telegram token
    polling_ticks = 0
    stop_evt = asyncio.Event()

    async def _fake_polling() -> None:
        nonlocal polling_ticks
        state.set_bot_polling(True)
        while not stop_evt.is_set():
            polling_ticks += 1
            await asyncio.sleep(0.01)

    poll_task = asyncio.create_task(_fake_polling())
    try:
        await asyncio.sleep(0.03)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{free_port}") as client:
            r = await client.get("/healthz")
            assert r.status_code == 200
            assert r.json()["bot_polling"] is True
        assert polling_ticks >= 1

        # Trying to bind a SECOND server to the SAME port fails and logs CRITICAL to ErrorLogService
        conflict = HealthServer(state, host="0.0.0.0", port=free_port)
        try:
            await conflict.start()
            pytest.fail("Expected OSError when binding an already-occupied port")
        except OSError as exc:
            await err_svc.log(
                severity="CRITICAL",
                component="health",
                error_type=type(exc).__name__,
                message=f"Port {free_port} already in use: {exc}",
                exc=exc,
                bot_action="logged CRITICAL, continued polling",
            )
        assert any(
            row["component"] == "health" and row["severity"] == "CRITICAL"
            for row in db.store.error_logs
        )
    finally:
        stop_evt.set()
        await poll_task
        await server.stop()
    assert not server.is_running


# ===========================================================================
# Section 7: Ended Event Rule (v1.21.0 — Owner Update 2026-12-14)
# ===========================================================================


@pytest.mark.asyncio
async def test_v1190_ended_first_seen_skipped_zero_card_zero_notify_all_categories_and_checkers() -> None:
    """Bot NEVER adds an already-ended event as new across all categories, checkers, scanner & AI drafts."""
    from bot.checkers.alpha import AlphaChecker
    from bot.checkers.announcements import AnnouncementChecker
    from bot.checkers.booster import BoosterChecker
    from bot.checkers.web3 import Web3Checker
    from bot.services.notify import NotificationService
    from bot.services.scanner import FullScanService

    now_t = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(77001, "sub_user")
    await db.set_user_language(77001, "en")
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)

    # 1. Direct ingest_candidate across ALL 6 event types ended 2 hours before first seen -> SKIPPED!
    ended_samples = [
        ("spot_tournament", "spot-ended-1", {"pairs": ["BTC/USDT"], "min_volume": "$100"}, [{"rank_range": "1", "reward": "100 BNB", "amount": "100", "token": "BNB"}]),
        ("alpha_trading", "alpha-tr-ended-1", {"rounds": "Round 1", "pool_per_round": "100 BNB", "per_winner": "1 BNB"}, []),
        ("alpha_points", "alpha-pt-ended-1", {"threshold": 200, "cost_points": 15}, []),
        ("defi", "defi-ended-1", {"deposit_token": "USDC", "min_deposit": "100 USDC", "lock_period": "30 days"}, []),
        ("booster", "booster-ended-1", {"quests": [{"action": "Follow", "verification": "Wallet"}]}, []),
        ("pre_tge", "pretge-ended-1", {"token": "XYZ"}, []),
    ]
    for etype, eid, extra_d, rtable in ended_samples:
        cand = EventCandidate(
            source="binance_announcement",
            source_event_id=eid,
            event_type=etype,
            start_at=now_t - timedelta(days=5),
            end_at=now_t - timedelta(hours=2),
            prize_pool_text="100 BNB",
            prize_pool_amount=Decimal("100"),
            prize_token="BNB",
            official_url=f"https://www.binance.com/en/support/announcement/detail/{eid}",
            detail_en={
                "title": f"Ended {etype}",
                "short_title": f"Ended {etype}",
                "how_to_join": "Join",
                "reward_text": "100 BNB",
                "rank_table_json": rtable,
                "extra_json": extra_d,
            },
        )
        ev, act = await svc.ingest_candidate(cand, now_utc=now_t, notify=True)
        assert ev is None
        assert act == "skipped_ended_new"

    # AI review draft already ended before first seen -> SKIPPED!
    ai_draft = await svc.ingest_ai_review_draft(
        EventCandidate(
            source="binance_announcement",
            source_event_id="ai-ended-1",
            event_type="defi",
            start_at=now_t - timedelta(days=4),
            end_at=now_t - timedelta(hours=1),
            prize_pool_text="50,000 USDC",
            official_url="https://www.binance.com/en/support/announcement/detail/ai-ended-1",
            detail_en={"title": "AI Ended DeFi", "short_title": "AI Ended", "how_to_join": "", "extra_json": {}},
        ),
        review_reason="AI suggested",
        now_utc=now_t,
    )
    assert ai_draft is None
    assert len(db.store.events) == 0
    assert len(bot.sent_messages) == 0

    # 2. All 4 checkers skip ended-first-seen items cleanly (and ONLY pass running/upcoming!)
    ended_ms = int((now_t - timedelta(days=2)).timestamp() * 1000)
    start_ms = int((now_t - timedelta(days=10)).timestamp() * 1000)
    upcoming_start_ms = int((now_t + timedelta(days=1)).timestamp() * 1000)
    upcoming_end_ms = int((now_t + timedelta(days=10)).timestamp() * 1000)

    class _FakeMultiHttp:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            if "article/list/query" in url:
                if params and params.get("catalogId") == 93 and params.get("pageNo") == 1:
                    return {
                        "data": {
                            "catalogs": [
                                {
                                    "articles": [
                                        {"code": "cms-ended-defi", "title": "Binance Wallet DeFi Vault — Share 100,000 USDC"},
                                    ]
                                }
                            ]
                        }
                    }
                return {"data": {"catalogs": [{"articles": []}]}}
            if "article/detail/query" in url:
                return {
                    "data": {
                        "code": "cms-ended-defi",
                        "title": "Binance Wallet DeFi Vault — Share 100,000 USDC",
                        "body": (
                            "Activity Period: 2026-12-01 00:00 (UTC) to 2026-12-10 23:59 (UTC)\n"
                            "Deposit >= 100 USDC into the Binance Wallet DeFi vault to share 100,000 USDC. Lock period: 30 days."
                        ),
                    }
                }
            if "earn/campaign/list" in url:
                return {
                    "data": [
                        {
                            "campaignId": "w3-defi-ended",
                            "title": "Old Web3 DeFi Vault",
                            "startTime": start_ms,
                            "endTime": ended_ms,
                            "detailUrl": "/en/earn/old-defi",
                            "rewardPool": "50,000 USDC",
                            "depositToken": "USDC",
                            "minDeposit": "100",
                            "lockPeriod": "14 days",
                        }
                    ]
                }
            if "booster/campaign/list" in url:
                return {
                    "data": [
                        {
                            "campaignId": "w3-boost-ended",
                            "title": "Old Web3 Booster",
                            "startTime": start_ms,
                            "endTime": ended_ms,
                            "detailUrl": "/en/booster/old-boost",
                            "rewardPool": "10,000 TOK",
                        }
                    ]
                }
            if "exclusive-booster" in url:
                if params and params.get("projectId"):
                    return {
                        "data": {
                            "campaignsByProject": [
                                {
                                    "projectId": 99,
                                    "projectName": "EndedBoostProj",
                                    "campaignsBySection": {
                                        "EXCLUSIVE_BOOSTER": [
                                            {
                                                "opCampaignIdStr": "boost-ended-99",
                                                "nameKey": "Ended Booster 99",
                                                "startTime": start_ms,
                                                "endTime": ended_ms,
                                                "status": "ENDED",
                                            }
                                        ]
                                    },
                                }
                            ]
                        }
                    }
                return {
                    "data": {
                        "campaignsByProject": [
                            {"projectId": 99, "projectName": "EndedBoostProj", "projectIsActive": False, "newestStartTime": start_ms}
                        ]
                    }
                }
            if "alpha-trade/airdrop/list" in url:
                return {
                    "data": [
                        {
                            "id": "alpha-ended-1",
                            "title": "Ended Alpha Airdrop",
                            "startTime": start_ms,
                            "endTime": ended_ms,
                            "detailUrl": "/en/alpha/ended-1",
                            "tokenSymbol": "XYZ",
                            "perUserAmount": "50",
                            "initialThreshold": 200,
                            "consumePoints": 15,
                        },
                        {
                            "id": "alpha-upcoming-1",
                            "title": "Upcoming Alpha Airdrop",
                            "startTime": upcoming_start_ms,
                            "endTime": upcoming_end_ms,
                            "detailUrl": "/en/alpha/upcoming-1",
                            "tokenSymbol": "NEW",
                            "perUserAmount": "100",
                            "initialThreshold": 210,
                            "consumePoints": 15,
                        },
                    ]
                }
            return {"data": []}

    http = _FakeMultiHttp()
    ann = AnnouncementChecker(http, svc, db)
    web3 = Web3Checker(http, svc, db, allow_retired_defi_endpoint=True)
    booster = BoosterChecker(http, svc, db)
    alpha = AlphaChecker(http, svc, db, allow_retired_endpoint=True)

    assert await ann.discover_candidates(now_utc=now_t) == []
    assert await web3.discover_defi_candidates(now_utc=now_t) == []
    assert await web3.discover_booster_candidates(now_utc=now_t) == []
    assert await booster.discover_candidates(now_utc=now_t) == []

    # AlphaChecker skips the ended item and ONLY returns the upcoming item!
    alpha_cands = await alpha.discover_candidates(now_utc=now_t)
    assert [c.source_event_id for c in alpha_cands] == ["alpha-upcoming-1"]

    # FullScanService skips ended candidates cleanly (never marks failed_invalid or needs_review),
    # and adds & notifies ONLY the upcoming event!
    class _StubChecker:
        async def discover_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            return [
                EventCandidate(
                    source="binance_web3_defi",
                    source_event_id="scan-ended-1",
                    event_type="defi",
                    start_at=now_t - timedelta(days=5),
                    end_at=now_t - timedelta(hours=3),
                    prize_pool_text="50,000 USDC",
                    official_url="https://web3.binance.com/en/earn/scan-ended-1",
                    detail_en={
                        "title": "Scan Ended Vault",
                        "short_title": "Scan Ended",
                        "how_to_join": "Deposit",
                        "extra_json": {"deposit_token": "USDC", "min_deposit": "100 USDC", "lock_period": "7 days"},
                    },
                ),
                alpha_cands[0],
            ]

    scanner = FullScanService(db=db, event_service=svc, checkers={"alpha": _StubChecker()}, cooldown_seconds=0.0)
    rep = await scanner.run_full_scan(owner_id=OWNER_ID, now_utc=now_t)
    assert len(rep.failed_invalid) == 0
    assert len(rep.newly_added) == 1
    assert rep.newly_added[0]["title"] == "Upcoming Alpha Airdrop"
    assert len(db.store.events) == 1
    assert await db.get_event_by_source("binance_web3_defi", "scan-ended-1") is None
    # Only the upcoming event triggered notification!
    assert len(bot.sent_messages) == 1
    assert "NEW" in bot.sent_messages[0]["text"]


@pytest.mark.asyncio
async def test_v1190_running_to_ended_kept_visible_20_days_then_cleared_and_tombstoned_no_readd() -> None:
    """Running event that ends while in bot stays visible for 20 days, then is cleared + tombstoned and never re-added."""
    from bot.services.notify import NotificationService

    t0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    end_at = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(77002, "user_en")
    await db.set_user_language(77002, "en")
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)
    sub = await db.get_subcategory_by_key("defi_event")
    assert sub is not None

    # 1. Event is added while RUNNING -> created & notified
    running_cand = EventCandidate(
        source="binance_web3_defi",
        source_event_id="vault-lifecycle-20d",
        event_type="defi",
        start_at=t0 - timedelta(days=1),
        end_at=end_at,
        prize_pool_text="100,000 USDC",
        prize_pool_amount=Decimal("100000"),
        prize_token="USDC",
        official_url="https://web3.binance.com/en/earn/vault-lifecycle-20d",
        detail_en={
            "title": "Lifecycle 20d Vault",
            "short_title": "Lifecycle 20d",
            "how_to_join": "Subscribe >= 100 USDC",
            "extra_json": {"deposit_token": "USDC", "min_deposit": "100 USDC", "lock_period": "14 days"},
        },
    )
    ev, act = await svc.ingest_candidate(running_cand, now_utc=t0, notify=True)
    assert act == "created" and ev is not None and ev["status"] == "running"
    assert len(bot.sent_messages) == 1

    # 2. Event ends while in bot -> lifecycle transitions it to status='ended'
    t_ended = end_at + timedelta(minutes=5)
    await notifier.process_lifecycle_notifications(now_utc=t_ended)
    ev_ended = await db.get_event(ev["id"])
    assert ev_ended is not None and ev_ended["status"] == "ended"

    # 3. Stays visible across the entire 20-day window (Day 1, Day 10, Day 19d23h)
    for days_after, hrs_after in ((1, 0), (10, 0), (19, 23)):
        check_t = end_at + timedelta(days=days_after, hours=hrs_after)
        vis = await db.list_visible_events_for_subcategory(sub["id"], "en", now_utc=check_t)
        assert any(e["id"] == ev["id"] and e["status"] == "ended" for e, _ in vis)

    # 4. At Day 20 + 1h: no longer visible, daily retention cleanup clears + tombstones it
    t_after_20d = end_at + timedelta(days=20, hours=1)
    vis_expired = await db.list_visible_events_for_subcategory(sub["id"], "en", now_utc=t_after_20d)
    assert all(e["id"] != ev["id"] for e, _ in vis_expired)

    prune = await svc.run_retention_cleanup(now_utc=t_after_20d)
    assert prune["deleted_events"] == 1
    assert prune["tombstones_recorded"] == 1
    assert await db.get_event(ev["id"]) is None
    assert await db.is_event_tombstoned("binance_web3_defi", "vault-lifecycle-20d", official_url=running_cand.official_url) is True

    # 5. Never re-detected / re-added after tombstoning (even if source returns it again!)
    bot.sent_messages.clear()
    re_ev, re_act = await svc.ingest_candidate(running_cand, now_utc=t_after_20d, notify=True)
    assert re_ev is None
    assert re_act == "skipped_tombstoned"
    assert len(db.store.events) == 0
    assert len(bot.sent_messages) == 0


def test_v1190_version_and_single_schema_sql() -> None:
    assert BOT_VERSION == "2.2.4"
    assert HealthState().build_payload()["version"] == "2.2.4"
    sql_files = list((REPO_ROOT / "db").glob("*.sql"))
    assert len(sql_files) == 1 and sql_files[0].name == "schema.sql"
    raw_sql = sql_files[0].read_text(encoding="utf-8")
    assert "Schema Version : 2.1.0" in raw_sql[:400]


@pytest.mark.asyncio
async def test_v1200_zero_gemini_calls_missing_end_at_review_and_upcoming_not_running() -> None:
    """Rules 1, 2, 5: zero Gemini call on ended-first-seen; upcoming labelled upcoming (never running); missing end_at -> Pending Review."""
    from bot.checkers.announcements import AnnouncementChecker
    from bot.formatting import render_event_detail
    from bot.services.notify import NotificationService

    now_t = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)

    # 1. Ambiguous announcement with ended dates -> ZERO Gemini API calls + seen marker stored!
    class _SpyGemini:
        enabled = True
        calls = 0

        async def classify_ambiguous_announcement(self, title: str, body: str) -> Any:
            self.calls += 1
            return None

        async def extract_draft_fields(self, title: str, body: str, etype: str) -> Any:
            self.calls += 1
            return None

    spy_gem = _SpyGemini()
    ann = AnnouncementChecker(http_client=None, event_service=svc, db=db, gemini=spy_gem)  # type: ignore[arg-type]
    row, status = await ann.try_gemini_ambiguous_draft(
        "ambig-ended-1",
        "Special Mystery Campaign on Binance",
        "Activity Period: 2026-12-01 00:00 (UTC) to 2026-12-10 23:59 (UTC)\nShare 50,000 USDC.",
        now_utc=now_t,
    )
    assert row is None
    assert status == "skipped_ended_new"
    assert spy_gem.calls == 0
    assert await db.get_ended_first_seen("binance_announcement", "ambig-ended-1") is not None

    # 2. Rule 5: Missing end_at is NOT skipped as ended and NOT published -> routes to Pending Review!
    missing_cand = EventCandidate(
        source="binance_announcement",
        source_event_id="defi-missing-end-1",
        event_type="defi",
        start_at=None,
        end_at=None,
        prize_pool_text="100,000 USDC",
        prize_pool_amount=Decimal("100000"),
        prize_token="USDC",
        official_url="https://www.binance.com/en/support/announcement/detail/defi-missing-end-1",
        detail_en={
            "title": "DeFi Missing Dates",
            "short_title": "DeFi Missing",
            "how_to_join": "Deposit USDC",
            "extra_json": {"dates_missing": True, "deposit_token": "USDC", "min_deposit": "100 USDC", "lock_period": "30 days"},
        },
    )
    ev_miss, act_miss = await svc.ingest_candidate(missing_cand, now_utc=now_t, notify=False)
    assert act_miss == "needs_review"
    assert ev_miss is not None and ev_miss["needs_review"] is True

    # 3. Rule 2: Upcoming event is added with status='upcoming', labelled Upcoming/আসন্ন with start countdown, NEVER Running/চলছে!
    up_cand = EventCandidate(
        source="binance_web3_defi",
        source_event_id="defi-upcoming-1",
        event_type="defi",
        start_at=now_t + timedelta(days=2),
        end_at=now_t + timedelta(days=20),
        prize_pool_text="200,000 USDC",
        prize_pool_amount=Decimal("200000"),
        prize_token="USDC",
        official_url="https://web3.binance.com/en/earn/defi-upcoming-1",
        detail_en={
            "title": "Upcoming Yield Vault",
            "short_title": "Upcoming Yield",
            "how_to_join": "Deposit >= 100 USDC",
            "extra_json": {"deposit_token": "USDC", "min_deposit": "100 USDC", "lock_period": "30 days"},
        },
    )
    ev_up, act_up = await svc.ingest_candidate(up_cand, now_utc=now_t, notify=False)
    assert act_up == "created" and ev_up is not None and ev_up["status"] == "upcoming"
    det_en = await db.get_event_detail(ev_up["id"], "en")
    det_bn = await db.get_event_detail(ev_up["id"], "bn")
    card_en = render_event_detail(ev_up, det_en, "en", now_utc=now_t)
    card_bn = render_event_detail(ev_up, det_bn, "bn", now_utc=now_t)
    assert "🟡 Upcoming · Starts in" in card_en and "🟢 Running" not in card_en
    assert "🟡 আসন্ন · শুরু হতে বাকি" in card_bn and "🟢 চলছে" not in card_bn


@pytest.mark.asyncio
async def test_v1200_post_end_claim_alerts_fire_and_claim_deadline_never_marks_running() -> None:
    """Rule 4: end_at decides ended (claim deadline does not extend running); post-end Booster & Alpha claim alerts still fire inside 20d."""
    from bot.services.events import compute_status_from_dates
    from bot.services.notify import NotificationService

    t0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    end_at = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    claim_dl = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)

    # Even with claim deadline 5 days later, status after end_at is strictly 'ended'
    assert compute_status_from_dates(t0, end_at, end_at + timedelta(hours=1)) == "ended"

    db = InMemoryDatabase()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(77101, "booster_user")
    await db.set_user_language(77101, "en")
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)

    # Booster added while RUNNING, with claim_deadline 5 days after end_at
    b_cand = EventCandidate(
        source="binance_web3_booster",
        source_event_id="booster-claim-rule4",
        event_type="booster",
        start_at=t0,
        end_at=end_at,
        prize_pool_text="100,000 TOK",
        prize_pool_amount=Decimal("100000"),
        prize_token="TOK",
        official_url="https://web3.binance.com/en/booster/1/booster-claim-rule4",
        detail_en={
            "title": "Rule4 Booster Campaign",
            "short_title": "Rule4 Booster",
            "how_to_join": "Complete tasks",
            "extra_json": {
                "quests": [{"action": "Swap $10", "verification": "Wallet"}],
                "claim_deadline_at": claim_dl.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        },
    )
    ev, act = await svc.ingest_candidate(b_cand, now_utc=t0 + timedelta(days=1), notify=False)
    assert act == "created" and ev is not None and ev["status"] == "running"

    # Event ends at end_at -> flips to status='ended' (claim_dl does NOT keep it running!) & sends event-ended alert
    await notifier.process_lifecycle_notifications(now_utc=end_at + timedelta(minutes=10))
    ev_after_end = await db.get_event(ev["id"])
    assert ev_after_end is not None and ev_after_end["status"] == "ended"
    assert len(bot.sent_messages) == 1

    # 12 hours before claim_deadline (4.5 days after end_at, inside 20d): Booster post-end claim alert STILL fires!
    bot.sent_messages.clear()
    await notifier.process_lifecycle_notifications(now_utc=claim_dl - timedelta(hours=12))
    assert len(bot.sent_messages) == 1
    assert "claim" in bot.sent_messages[0]["text"].lower()


@pytest.mark.asyncio
async def test_v1200_seen_marker_blocks_reparse_but_extended_future_end_allows_add() -> None:
    """Rule 6: lightweight seen marker blocks repeated detail fetches/re-parse, while extended future end_at clears marker and adds normally."""
    from bot.checkers.announcements import AnnouncementChecker

    now_t = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    db = InMemoryDatabase()
    svc = EventService(db=db)

    state = {"end_str": "2026-12-10 23:59", "detail_calls": 0}

    class _FakeCms:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            if "article/list/query" in url:
                if params and params.get("catalogId") == 93 and params.get("pageNo") == 1:
                    return {
                        "data": {
                            "catalogs": [
                                {"articles": [{"code": "ext-defi-1", "title": "Binance Wallet DeFi Vault — Share 100,000 USDC"}]}
                            ]
                        }
                    }
                return {"data": {"catalogs": [{"articles": []}]}}
            if "article/detail/query" in url:
                state["detail_calls"] += 1
                return {
                    "data": {
                        "code": "ext-defi-1",
                        "title": "Binance Wallet DeFi Vault — Share 100,000 USDC",
                        "body": (
                            f"Activity Period: 2026-12-01 00:00 (UTC) to {state['end_str']} (UTC)\n"
                            "Deposit >= 100 USDC into the Binance Wallet DeFi vault to share 100,000 USDC. Lock period: 30 days."
                        ),
                    }
                }
            return {"data": {}}

    ann = AnnouncementChecker(_FakeCms(), svc, db)  # type: ignore[arg-type]

    # Poll 1: First seen ended -> skipped, detail fetched once, lightweight seen marker recorded
    cands1 = await ann.discover_candidates(bypass_cache=False, now_utc=now_t)
    assert cands1 == []
    assert state["detail_calls"] == 1
    marker = await db.get_ended_first_seen("binance_announcement", "ext-defi-1")
    assert marker is not None

    # Poll 2 (normal poll): Blocked by lightweight seen marker -> ZERO detail fetch / re-parse!
    cands2 = await ann.discover_candidates(bypass_cache=False, now_utc=now_t)
    assert cands2 == []
    assert state["detail_calls"] == 1

    # Poll 3: Source extends end_at to future (2027-01-15) -> bypass_cache re-check clears marker and adds normally!
    state["end_str"] = "2027-01-15 23:59"
    cands3 = await ann.discover_candidates(bypass_cache=True, now_utc=now_t)
    assert len(cands3) == 1
    assert await db.get_ended_first_seen("binance_announcement", "ext-defi-1") is None
    ev, act = await svc.ingest_candidate(cands3[0], now_utc=now_t, notify=False)
    assert act == "created" and ev is not None and ev["status"] == "running"


@pytest.mark.asyncio
async def test_v1200_rule7_cleanup_removes_only_created_after_end_keeps_running_and_manual_locked() -> None:
    """Rule 7: one-time cleanup removes auto rows with created_at > end_at + seen-marks + audits,
    keeps rows created while running/upcoming AND keeps manual/locked rows, zero notifications.
    """
    from bot.services.notify import NotificationService

    now_t = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(77201, "user_en")
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)
    sub = await db.get_subcategory_by_key("booster_campaign")
    assert sub is not None

    # 1. Auto row created AFTER its end_at (ended Booster backfill) -> MUST BE REMOVED + seen-marked!
    bad_auto = await db.insert_event_with_details(
        {
            "source": "binance_web3_booster",
            "source_event_id": "backfill-ended-1",
            "subcategory_id": sub["id"],
            "event_type": "booster",
            "status": "ended",
            "is_hidden": False,
            "is_manual": False,
            "start_at": now_t - timedelta(days=15),
            "end_at": now_t - timedelta(days=5),
            "created_at": now_t - timedelta(days=1),  # created AFTER end_at!
            "prize_pool_text": "10,000 TOK",
            "prize_pool_amount": Decimal("10000"),
            "prize_token": "TOK",
            "official_url": "https://web3.binance.com/en/booster/1/backfill-ended-1",
            "source_hash": "h1",
            "locked_fields": [],
            "needs_review": False,
            "review_reason": None,
            "notify_on_change": False,
            "leaderboard_url": None,
        },
        {"title": "Ended Backfill Booster", "short_title": "Ended Backfill", "how_to_join": "", "reward_text": "10,000 TOK", "rank_table_json": [], "extra_json": {}},
        {"title": "Ended Backfill Booster", "short_title": "Ended Backfill", "how_to_join": "", "reward_text": "10,000 TOK", "rank_table_json": [], "extra_json": {}},
    )

    # 2. Row created WHILE running, now ended -> MUST BE KEPT per Rule 3!
    good_ended = await db.insert_event_with_details(
        {
            "source": "binance_web3_booster",
            "source_event_id": "tracked-while-running-1",
            "subcategory_id": sub["id"],
            "event_type": "booster",
            "status": "ended",
            "is_hidden": False,
            "is_manual": False,
            "start_at": now_t - timedelta(days=15),
            "end_at": now_t - timedelta(days=3),
            "created_at": now_t - timedelta(days=14),  # created BEFORE end_at!
            "prize_pool_text": "50,000 TOK",
            "prize_pool_amount": Decimal("50000"),
            "prize_token": "TOK",
            "official_url": "https://web3.binance.com/en/booster/1/tracked-while-running-1",
            "source_hash": "h2",
            "locked_fields": [],
            "needs_review": False,
            "review_reason": None,
            "notify_on_change": False,
            "leaderboard_url": None,
        },
        {"title": "Tracked Running Then Ended", "short_title": "Tracked Ended", "how_to_join": "", "reward_text": "50,000 TOK", "rank_table_json": [], "extra_json": {}},
        {"title": "Tracked Running Then Ended", "short_title": "Tracked Ended", "how_to_join": "", "reward_text": "50,000 TOK", "rank_table_json": [], "extra_json": {}},
    )

    # 3. Manual row created after end_at -> MUST BE KEPT & listed in report!
    manual_ended = await db.insert_event_with_details(
        {
            "source": "manual",
            "source_event_id": "manual-ended-1",
            "subcategory_id": sub["id"],
            "event_type": "booster",
            "status": "ended",
            "is_hidden": False,
            "is_manual": True,
            "start_at": now_t - timedelta(days=10),
            "end_at": now_t - timedelta(days=2),
            "created_at": now_t - timedelta(days=1),
            "prize_pool_text": "20,000 TOK",
            "prize_pool_amount": Decimal("20000"),
            "prize_token": "TOK",
            "official_url": "https://web3.binance.com/en/booster/1/manual-ended-1",
            "source_hash": "h3",
            "locked_fields": ["end_at"],
            "needs_review": False,
            "review_reason": None,
            "notify_on_change": False,
            "leaderboard_url": None,
        },
        {"title": "Owner Manual Ended Booster", "short_title": "Manual Ended", "how_to_join": "", "reward_text": "20,000 TOK", "rank_table_json": [], "extra_json": {}},
        {"title": "Owner Manual Ended Booster", "short_title": "Manual Ended", "how_to_join": "", "reward_text": "20,000 TOK", "rank_table_json": [], "extra_json": {}},
    )

    # 4. Auto row with locked_fields created after end_at -> MUST BE KEPT & listed in report!
    locked_ended = await db.insert_event_with_details(
        {
            "source": "binance_web3_booster",
            "source_event_id": "locked-ended-1",
            "subcategory_id": sub["id"],
            "event_type": "booster",
            "status": "ended",
            "is_hidden": False,
            "is_manual": False,
            "start_at": now_t - timedelta(days=10),
            "end_at": now_t - timedelta(days=2),
            "created_at": now_t - timedelta(days=1),
            "prize_pool_text": "30,000 TOK",
            "prize_pool_amount": Decimal("30000"),
            "prize_token": "TOK",
            "official_url": "https://web3.binance.com/en/booster/1/locked-ended-1",
            "source_hash": "h4",
            "locked_fields": ["bn.title"],
            "needs_review": False,
            "review_reason": None,
            "notify_on_change": False,
            "leaderboard_url": None,
        },
        {"title": "Owner Locked Ended Booster", "short_title": "Locked Ended", "how_to_join": "", "reward_text": "30,000 TOK", "rank_table_json": [], "extra_json": {}},
        {"title": "Owner Locked Ended Booster", "short_title": "Locked Ended", "how_to_join": "", "reward_text": "30,000 TOK", "rank_table_json": [], "extra_json": {}},
    )

    res = await svc.cleanup_ended_first_seen_rows(now_utc=now_t)
    assert res["removed"] == 1
    assert res["kept_running_when_added"] == 1
    assert res["kept_manual_or_locked"] == 2
    assert {r["source_event_id"] for r in res["manual_or_locked_rows"]} == {"manual-ended-1", "locked-ended-1"}

    assert await db.get_event(bad_auto["id"]) is None
    assert await db.get_ended_first_seen("binance_web3_booster", "backfill-ended-1") is not None
    assert await db.get_event(good_ended["id"]) is not None
    assert await db.get_event(manual_ended["id"]) is not None
    assert await db.get_event(locked_ended["id"]) is not None

    # Audit logged, ZERO notifications!
    assert any(a["action"] == "cleanup_ended_first_seen_rows" for a in db.store.audit_log)
    assert len(bot.sent_messages) == 0


@pytest.mark.asyncio
async def test_v1200_rule8_manual_wizard_ended_warn_default_cancel_and_explicit_confirm_bn_en() -> None:
    """Rule 8: Manual add wizard warns clearly (BN+EN) on already-ended event; default is Cancel; explicit confirm adds per Rule 3."""
    from bot.handlers import admin as admin_handlers

    db = InMemoryDatabase()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    svc = EventService(db=db)
    ctx = FakeContext(bot, {"db": db, "owner_id": OWNER_ID, "event_service": svc})

    past_start = (datetime.now(timezone.utc) - timedelta(days=5)).replace(second=0, microsecond=0)
    past_end = (datetime.now(timezone.utc) - timedelta(days=1)).replace(second=0, microsecond=0)
    end_str = past_end.strftime("%Y-%m-%d %H:%M")

    # Test BOTH BN and EN warnings + default Cancel on unrecognized text
    for lang, expected_warn, expected_cancel_btn in (
        ("bn", "ইতিমধ্যেই শেষ হয়ে গেছে", "❌ বাতিল (ডিফল্ট)"),
        ("en", "ALREADY ENDED", "❌ Cancel (Default)"),
    ):
        await db.set_user_language(OWNER_ID, lang)
        sess = {
            "screen": "wiz_end_at",
            "state_json": {
                "wiz": {
                    "category_id": 2,
                    "subcategory_id": 2,
                    "subcategory_key": "defi_event",
                    "event_type": "defi",
                    "title_bn": "শেষ হওয়া ভল্ট",
                    "title_en": "Ended Vault",
                    "start_at": past_start.isoformat(),
                }
            },
        }
        upd = FakeUpdate(OWNER_ID, text=end_str)
        await admin_handlers._wiz_receive_end_at(upd, ctx, sess)
        reply = upd.effective_message.replies[-1]
        assert expected_warn in reply["text"]
        btns = [b.text for row in reply["reply_markup"].keyboard for b in row]
        assert btns[0] == expected_cancel_btn
        assert len(btns) == 2

        # Unrecognized text on wiz_confirm_ended defaults to Cancel!
        saved_sess = await db.get_user_session(OWNER_ID)
        assert saved_sess is not None and saved_sess["screen"] == "wiz_confirm_ended"
        upd_other = FakeUpdate(OWNER_ID, text="random text")
        await admin_handlers.handle_admin_text_input(upd_other, ctx, saved_sess)
        assert len(db.store.events) == 0

    # Explicit confirm proceeds to Step 8 with ended_confirmed=True and allows Rule-3 publish
    await db.set_user_language(OWNER_ID, "en")
    sess_en = {
        "screen": "wiz_end_at",
        "state_json": {
            "wiz": {
                "category_id": 2,
                "subcategory_id": 2,
                "subcategory_key": "defi_event",
                "event_type": "defi",
                "title_bn": "ম্যানুয়াল শেষ ভল্ট",
                "title_en": "Manual Confirmed Ended Vault",
                "start_at": past_start.isoformat(),
            }
        },
    }
    upd_enter = FakeUpdate(OWNER_ID, text=end_str)
    await admin_handlers._wiz_receive_end_at(upd_enter, ctx, sess_en)
    saved_confirm = await db.get_user_session(OWNER_ID)
    assert saved_confirm is not None
    tok = saved_confirm["state_json"]["token"]
    upd_ok = FakeUpdate(OWNER_ID, text="⚠️ Yes, Add Ended Event")
    await admin_handlers.handle_admin_action(
        upd_ok, ctx, saved_confirm, {"action": "wiz_ended_confirm", "token": tok}
    )
    after_confirm = await db.get_user_session(OWNER_ID)
    assert after_confirm is not None
    assert after_confirm["screen"] == "wiz_prize_pool"
    assert after_confirm["state_json"]["wiz"]["ended_confirmed"] is True


# ---------------------------------------------------------------------------
# Section 8 (v1.23.0): Pending Review 6 Sectors (incl. Web3 > Unclassified)
# & Tidy Protected Deduplicated Review Notification (BN + EN)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v1220_pending_review_6_sectors_unclassified_and_tidy_notice_bn_en() -> None:
    """v1.23.0:
    1. Pending Review lists Internal, Alpha, Web3 > DeFi, Web3 > Booster, Web3 > Pre-TGE, Web3 > Unclassified
       with live counts (including 0 and hidden categories) and Reply Keyboard + Back navigation.
    2. Unknown Web3 subtype routes strictly to Web3 > Unclassified (counted, never dropped or guessed).
    3. Tidy 4-line Pending Review notification (BN + EN) is protected and deduplicated.
    """
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.ensure_owner(_2_OWNER_ID)
    await db.add_admin(_2_OWNER_ID, _2_ADMIN_ID, "adm_bn")
    await db.upsert_user(_2_OWNER_ID, "owner")
    await db.set_user_language(_2_OWNER_ID, "en")
    await db.upsert_user(_2_ADMIN_ID, "adm_bn")
    await db.set_user_language(_2_ADMIN_ID, "bn")
    # Hide Web3 publicly -> Pending Review MUST still count & show Web3 sectors!
    w3_cat = await db.get_category_by_key("binance_web3")
    assert w3_cat is not None
    await db.set_category_visibility(int(w3_cat["id"]), False)

    notifier = NotificationService(db=db, bot=bot, cache=cache, owner_telegram_id=_2_OWNER_ID)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    s_ok = _2_NOW_REF - timedelta(hours=1)
    e_ok = _2_NOW_REF + timedelta(days=5)

    # 1. Seed DeFi, Booster, Pre-TGE pending events
    ev_defi, act_d = await svc.ingest_candidate(
        _cand(
            "rev-sec-defi",
            event_type="defi",
            title="RWA DeFi Missing Dates",
            start_at=None,
            end_at=None,
            prize_pool_text="$1,000,000",
            official_url="https://www.binance.com/en/events/rwa-test",
            extra_json={"dates_missing": True},
        ),
        now_utc=_2_NOW_REF,
    )
    assert ev_defi is not None and act_d == "needs_review"

    ev_boost, _ = await svc.ingest_candidate(
        _cand(
            "rev-sec-boost",
            event_type="booster",
            title="Booster Missing Prize",
            start_at=s_ok,
            end_at=e_ok,
            prize_pool_text="",
            official_url="https://web3.binance.com/en/booster/rev-sec-boost",
            extra_json={},
        ),
        now_utc=_2_NOW_REF,
    )
    assert ev_boost is not None

    ev_pretge, _ = await svc.ingest_candidate(
        _cand(
            "rev-sec-pretge",
            event_type="pre_tge",
            title="Pre-TGE Missing Prize",
            start_at=s_ok,
            end_at=e_ok,
            prize_pool_text="",
            official_url="https://web3.binance.com/en/pretge/rev-sec-pretge",
            extra_json={},
        ),
        now_utc=_2_NOW_REF,
    )
    assert ev_pretge is not None

    # 2. Seed an UNKNOWN Web3 subtype event -> MUST land in Web3 > Unclassified (never dropped or guessed!)
    uncl_ev, _ = await svc.ingest_candidate(
        _cand(
            "rev-sec-unclassified",
            event_type="defi",
            title="Mystery Web3 Campaign",
            start_at=s_ok,
            end_at=e_ok,
            prize_pool_text="10,000 USDT",
            official_url="https://web3.binance.com/en/unknown/rev-sec-unclassified",
            extra_json={"web3_subtype_unknown": True},
        ),
        now_utc=_2_NOW_REF,
    )
    assert uncl_ev is not None
    await db.update_event_fields(
        uncl_ev["id"],
        {
            "event_type": "web3_unknown",
            "needs_review": True,
            "review_reason": "Unknown Web3 subtype — classify as DeFi, Booster, or Pre-TGE",
        },
    )
    uncl_det_en = await db.get_event_detail(uncl_ev["id"], "en")
    assert uncl_det_en is not None
    await db.upsert_event_detail(
        uncl_ev["id"],
        "en",
        {
            **uncl_det_en,
            "title": "Mystery Web3 Campaign",
            "short_title": "Mystery Web3",
            "extra_json": {"web3_subtype_unknown": True},
        },
    )

    counts = await db.count_pending_review_by_sector()
    assert counts == {
        "internal": 0,
        "alpha": 0,
        "web3_defi": 1,
        "web3_booster": 1,
        "web3_pre_tge": 1,
        "web3_unclassified": 1,
    }

    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "event_service": svc,
            "notifier": notifier,
            "rate_limiter": RateLimiter(max_actions=100, window_seconds=60.0),
        },
    )
    u_adm = FakeUpdate(_2_OWNER_ID, username="owner", text="/admin")
    await admin_handlers.admin_command(u_adm, ctx)
    r_sectors = await tap_button(_2_OWNER_ID, "⏳ Pending Review (4)", ctx, username="owner")
    sec_btns = extract_button_texts(r_sectors["reply_markup"])
    assert sec_btns == [
        "🏦 Internal (0)",
        "⭐ Alpha (0)",
        "🌐 Web3 > DeFi (1)",
        "🚀 Web3 > Booster (1)",
        "🌱 Web3 > Pre-TGE (1)",
        "❓ Web3 > Unclassified (1)",
        "⬅️ Back",
    ]

    # Navigate into Web3 > Unclassified and back cleanly
    r_uncl = await tap_button(_2_OWNER_ID, "❓ Web3 > Unclassified (1)", ctx, username="owner")
    assert "Mystery Web3" in " ".join(extract_button_texts(r_uncl["reply_markup"]))
    r_back = await tap_button(_2_OWNER_ID, "⬅️ Back", ctx, username="owner")
    assert "❓ Web3 > Unclassified (1)" in extract_button_texts(r_back["reply_markup"])

    # Verify tidy 4-line BN + EN notification for Web3 > DeFi (protected + deduplicated)
    defi_en_msg = next(
        m for m in bot.sent_messages if m["chat_id"] == _2_OWNER_ID and "RWA DeFi Missing Dates" in m["text"]
    )
    defi_bn_msg = next(
        m for m in bot.sent_messages if m["chat_id"] == _2_ADMIN_ID and "RWA DeFi Missing Dates" in m["text"]
    )
    assert defi_en_msg["text"].splitlines()[0] == "⚠️ <b>Pending Review — Web3 &gt; DeFi</b>"
    assert defi_en_msg["text"].splitlines()[1] == "📌 RWA DeFi Missing Dates"
    assert defi_en_msg["text"].splitlines()[2].startswith("❌ Issue:")
    assert defi_en_msg["text"].splitlines()[3].startswith("🕐 Received:")
    assert defi_bn_msg["text"].splitlines()[0] == "⚠️ <b>Pending Review — Web3 &gt; DeFi</b>"
    assert defi_bn_msg["text"].splitlines()[1].startswith("📌 ") and "RWA DeFi Missing Dates" in defi_bn_msg["text"].splitlines()[1]
    assert defi_bn_msg["text"].splitlines()[2].startswith("❌ সমস্যা:")
    assert defi_bn_msg["text"].splitlines()[3].startswith("🕐 এসেছে:")
    assert is_protected_notification_message(_2_OWNER_ID, defi_en_msg["message_id"]) is True
    assert is_protected_notification_message(_2_ADMIN_ID, defi_bn_msg["message_id"]) is True
