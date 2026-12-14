"""Comprehensive tests for Admin Category Visibility (hide/show per category for public users)."""

from __future__ import annotations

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
    assert "Web3 DeFi Vault Campaign 1" in u_web3.effective_message.replies[0]["text"]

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
    assert BOT_VERSION == "1.18.0"
    assert HealthState().build_payload()["version"] == "1.18.0"

    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 1.18.0" in raw_sql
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
