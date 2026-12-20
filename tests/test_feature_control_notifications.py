"""v2.0.3 Feature Free/Premium Control + Notifications Comprehensive Test Suite (BN & EN).

Covers ALL 10 granular controlled features:
  1. spot_tournament           (Binance Internal Spot)
  2. web3_defi                 (Binance Web3 DeFi)
  3. web3_booster              (Booster)
  4. web3_pre_tge              (Pre-TGE)
  5. alpha_points              (Alpha Points)
  6. alpha_trading             (Alpha Trading)
  7. calculators               (Reward Calculator)
  8. leaderboard_notifications (Leaderboard Notifications)
  9. new_event_notifications   (New Event Notifications)
 10. join_guides               (Join Guides)

Verifies for every feature (BN + EN):
  - Owner & Admin toggle Free/Premium (WebApp API + Bot Admin Panel)
  - Public users forbidden (403)
  - Confirmation required before any change
  - Current status & exact affected non-premium users count
  - Audit log entry on every toggle
  - Instant cache invalidation (SubscriptionService + BotCache)
  - Locked BN/EN broadcast templates (lock 🔒 + benefits + Premium WebApp button; unlock 🔓 + use now)
  - Protected notification flag (never deleted by single-screen cleanup)
  - Rate-limit safety (429 retry once), dedupe, blocked users skipped (pre-blocked & live 403), exact counts
  - Bot menu visibility, subcategory/event/guide/calculator server-side gating (BN & EN)
  - WebApp visibility (/api/webapp/auth + /api/webapp/admin/overview + HTML DOM markers)
  - Notification gating (per notification type & per event type; Premium users always receive)
  - Schema & version 2.0.3 alignment
"""

from __future__ import annotations

import hashlib
import hmac
import json
import urllib.parse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.cache import BotCache
from bot.config import BOT_VERSION
from bot.formatting import escape
from bot.handlers import admin as admin_handlers
from bot.handlers import start as start_handlers
from bot.i18n import t
from bot.services.notify import NotificationService
from bot.services.subscription import (
    CONTROLLED_FEATURES,
    CONTROLLED_FEATURE_KEYS,
    CONTROLLED_FEATURE_MAP,
    PaymentVerifyService,
    SubscriptionService,
    render_feature_toggle_broadcast,
)
from bot.ui import is_protected_notification_message
from bot.webapp import WebAppRouter
from tests.conftest import (
    FakeBot,
    FakeContext,
    InMemoryDatabase,
    FakeUpdate,
    extract_button_texts,
    tap_button,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
BOT_TOKEN = "987654321:TEST_FEATURE_CONTROL_TOKEN_V203"
OWNER_ID = 900001
ADMIN_ID = 900002
USER_BN = 710001
USER_EN = 710002
USER_PREM = 710003
USER_BLOCKED = 710004
USER_403_LIVE = 710005
USER_429_RETRY = 710006
WEBAPP_URL = "https://bme-bot.onrender.com/webapp"
NOW_REF = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def _make_init_data(
    user_id: int,
    *,
    username: str = "tester",
    first_name: str = "Test",
    language_code: str = "en",
) -> str:
    auth_date = int(datetime.now(timezone.utc).timestamp())
    user_json = json.dumps(
        {
            "id": int(user_id),
            "first_name": first_name,
            "username": username,
            "language_code": language_code,
        },
        separators=(",", ":"),
    )
    pairs = {
        "auth_date": str(auth_date),
        "query_id": f"QID-{user_id}",
        "user": user_json,
    }
    dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs.keys()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret_key, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
    pairs["hash"] = sig
    return urllib.parse.urlencode(pairs)


async def _build_fixture_env() -> tuple[
    InMemoryDatabase,
    FakeBot,
    BotCache,
    SubscriptionService,
    WebAppRouter,
    NotificationService,
    FakeContext,
]:
    db = InMemoryDatabase()
    db.store.feature_flags["bme_advisor"] = False
    await db.ensure_owner(OWNER_ID)
    await db.add_admin(OWNER_ID, ADMIN_ID, "staff_admin")
    await db.upsert_user(OWNER_ID, "owner_boss")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(ADMIN_ID, "staff_admin")
    await db.set_user_language(ADMIN_ID, "bn")

    # Non-premium BN + EN users
    await db.upsert_user(USER_BN, "bn_user")
    await db.set_user_language(USER_BN, "bn")
    await db.upsert_user(USER_EN, "en_user")
    await db.set_user_language(USER_EN, "en")

    # Active Premium user (must NEVER be counted in affected non-premium users or get lock spam)
    await db.upsert_user(USER_PREM, "prem_vip")
    await db.set_user_language(USER_PREM, "en")
    await db.upsert_subscription(
        USER_PREM,
        plan="monthly",
        starts_at=NOW_REF - timedelta(days=5),
        expires_at=NOW_REF + timedelta(days=25),
        unlimited=False,
        source="payment",
        status="active",
    )

    # Pre-blocked user (must be excluded from affected count & skipped cleanly)
    await db.upsert_user(USER_BLOCKED, "blocked_u")
    await db.set_user_language(USER_BLOCKED, "en")
    await db.mark_user_blocked(USER_BLOCKED)

    bot = FakeBot()
    cache = BotCache()
    sub_svc = SubscriptionService(
        db=db,
        premium_enabled=True,
        webapp_url=WEBAPP_URL,
        bot=bot,
        owner_telegram_id=OWNER_ID,
        cache=cache,
    )
    verifier = PaymentVerifyService(db=db, subscription_service=sub_svc)
    router = WebAppRouter(
        db=db,
        bot_token=BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        subscription_service=sub_svc,
        payment_verifier=verifier,
    )
    notifier = NotificationService(
        db=db,
        bot=bot,
        cache=cache,
        owner_telegram_id=OWNER_ID,
        subscription_service=sub_svc,
    )
    ctx = FakeContext(
        bot=bot,
        bot_data={
            "db": db,
            "cache": cache,
            "owner_id": OWNER_ID,
            "subscription_service": sub_svc,
            "notifier": notifier,
        },
    )
    return db, bot, cache, sub_svc, router, notifier, ctx


async def _seed_all_event_types(db: InMemoryDatabase) -> dict[str, dict[str, Any]]:
    """Seed one running event for each of the 6 browse event types."""
    by_key: dict[str, int] = {}
    for cat in await db.list_categories():
        for s in await db.list_subcategories(int(cat["id"])):
            by_key[str(s["key"])] = int(s["id"])
    specs = [
        ("spot_tournament", "spot_trading_tournament", "Spot Tournament S99", "স্পট টুর্নামেন্ট S99", "400 BNB"),
        ("defi", "defi_event", "Plume nFXCF Vault", "প্লুম nFXCF ভল্ট", "50,000 USDC"),
        ("booster", "booster_campaign", "Booster Quest W1", "বুস্টার কোয়েস্ট W1", "100,000 BST"),
        ("pre_tge", "pre_tge", "Alpha Pre-TGE Round", "আলফা Pre-TGE রাউন্ড", "500,000 PTG"),
        ("alpha_points", "alpha_points_events", "Alpha Points Drop X", "আলফা পয়েন্টস ড্রপ X", "60 CYS"),
        ("alpha_trading", "alpha_trading_competition", "STRN Alpha Trading", "STRN আলফা ট্রেডিং", "1,000,000 STRN"),
    ]
    out: dict[str, dict[str, Any]] = {}
    for et, sk, title_en, title_bn, pool in specs:
        ev = await db.insert_event_with_details(
            {
                "source": "binance_announcement",
                "source_event_id": f"seed-{et}-v203",
                "subcategory_id": by_key[sk],
                "event_type": et,
                "status": "running",
                "is_hidden": False,
                "is_manual": False,
                "needs_review": False,
                "start_at": NOW_REF - timedelta(days=1),
                "end_at": NOW_REF + timedelta(days=5),
                "prize_pool_text": pool,
                "prize_pool_amount": Decimal("400"),
                "prize_token": pool.split()[-1],
                "official_url": f"https://www.binance.com/en/support/announcement/{et}-v203",
                "source_hash": f"hash-{et}-v203",
                "locked_fields": [],
            },
            {
                "title": title_en,
                "short_title": title_en,
                "how_to_join": "Click Join and complete activity.",
                "reward_text": pool,
                "rank_table_json": [],
                "extra_json": {
                    "join_guide_en": "Step 1: Register. Step 2: Participate.",
                    "join_guide_bn": "ধাপ ১: রেজিস্টার করুন। ধাপ ২: অংশ নিন।",
                },
            },
            {
                "title": title_bn,
                "short_title": title_bn,
                "how_to_join": "জয়েন বাটনে ক্লিক করে অংশ নিন।",
                "reward_text": pool,
                "rank_table_json": [],
                "extra_json": {
                    "join_guide_en": "Step 1: Register. Step 2: Participate.",
                    "join_guide_bn": "ধাপ ১: রেজিস্টার করুন। ধাপ ২: অংশ নিন।",
                },
            },
        )
        out[et] = ev
    return out


# =====================================================================
# 1. Exact 10-Feature Catalog, Schema v2.0.3 & Template Lock Verification
# =====================================================================
def test_v203_catalog_schema_and_locked_templates() -> None:
    assert BOT_VERSION == "2.2.5"
    assert len(CONTROLLED_FEATURES) == 25
    assert CONTROLLED_FEATURE_KEYS == (
        "spot_tournament",
        "web3_defi",
        "web3_booster",
        "web3_pre_tge",
        "alpha_points",
        "alpha_trading",
        "calculators",
        "leaderboard_notifications",
        "new_event_notifications",
        "join_guides",
        "tools_price",
        "tools_chart",
        "tools_hourly",
        "tools_search",
        "tools_info",
        "tools_top_losers",
        "alerts_price",
        "alerts_whale",
        "alerts_spike",
        "details_airdrops",
        "details_upcoming",
        "details_project",
        "details_backers",
        "details_unlocks",
        "bme_advisor",
    )

    sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 2.2.5" in sql[:400]
    assert "'feature_toggle'" in sql
    for key in CONTROLLED_FEATURE_KEYS:
        assert f"'{key}'" in sql

    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert "feature-control-card" in html
    assert "feature-toggle-sheet" in html
    assert "/api/webapp/admin/features/toggle" in html
    assert "BME WebApp v2.2.5" in html

    # Verify locked BN & EN templates for ALL 10 features
    for key in CONTROLLED_FEATURE_KEYS:
        spec = CONTROLLED_FEATURE_MAP[key]
        # Lock BN
        lock_bn, kb_bn = render_feature_toggle_broadcast(key, False, "bn", webapp_url=WEBAPP_URL)
        assert f"🔒 <b>{escape(spec['name_bn'])} এখন Premium</b>" in lock_bn
        assert escape(spec["benefits_bn"]) in lock_bn
        assert kb_bn is not None and kb_bn.inline_keyboard[0][0].web_app.url == WEBAPP_URL
        # Lock EN
        lock_en, kb_en = render_feature_toggle_broadcast(key, False, "en", webapp_url=WEBAPP_URL)
        assert f"🔒 <b>{escape(spec['name_en'])} is now Premium</b>" in lock_en
        assert escape(spec["benefits_en"]) in lock_en
        assert kb_en is not None and kb_en.inline_keyboard[0][0].web_app.url == WEBAPP_URL
        # Unlock BN
        unlock_bn, ukb_bn = render_feature_toggle_broadcast(key, True, "bn", webapp_url=WEBAPP_URL)
        assert f"🔓 <b>{spec['name_bn']} এখন Free</b>" in unlock_bn
        assert "এখনই ব্যবহার করুন" in unlock_bn
        assert ukb_bn is None
        # Unlock EN
        unlock_en, ukb_en = render_feature_toggle_broadcast(key, True, "en", webapp_url=WEBAPP_URL)
        assert f"🔓 <b>{spec['name_en']} is now Free</b>" in unlock_en
        assert "Use it now" in unlock_en
        assert ukb_en is None


# =====================================================================
# 2. All 10 Features Parametrized: Toggle, Confirmation, Affected Count,
#    Audit Log, Cache Invalidation, BN/EN Lock+Unlock Protected Broadcast,
#    WebApp Visibility & Admin/Owner RBAC
# =====================================================================
@pytest.mark.asyncio
@pytest.mark.parametrize("feature_key", CONTROLLED_FEATURE_KEYS)
async def test_v203_all_10_features_toggle_confirm_audit_cache_broadcast_webapp(
    feature_key: str,
) -> None:
    db, bot, cache, sub_svc, router, _, _ = await _build_fixture_env()
    spec = CONTROLLED_FEATURE_MAP[feature_key]

    owner_hdr = {"x-telegram-init-data": _make_init_data(OWNER_ID, username="owner_boss")}
    admin_hdr = {"x-telegram-init-data": _make_init_data(ADMIN_ID, username="staff_admin")}
    pub_hdr = {"x-telegram-init-data": _make_init_data(USER_EN, username="en_user")}

    # 1. Public user is strictly blocked (403)
    st_pub, _, _, body_pub, _ = await router.handle(
        "POST",
        "/api/webapp/admin/features/toggle",
        "",
        pub_hdr,
        json.dumps({"feature": feature_key, "is_free": True, "confirmed": True}).encode(),
    )
    assert st_pub == 403 and json.loads(body_pub)["error"] == "admin_required"

    # 2. Without confirmation -> rejected (400 confirmation_required) with exact affected_users=2 (USER_BN + USER_EN)
    st_noconf, _, _, body_nc, _ = await router.handle(
        "POST",
        "/api/webapp/admin/features/toggle",
        "",
        admin_hdr,
        json.dumps({"feature": feature_key, "is_free": True, "confirmed": False}).encode(),
    )
    data_nc = json.loads(body_nc)
    assert st_noconf == 400
    assert data_nc["error"] == "confirmation_required"
    assert data_nc["affected_users"] == 2
    assert len(bot.sent_messages) == 0

    # 3. Prime SubscriptionService cache + BotCache BEFORE toggle to verify instant invalidation
    assert await sub_svc.has_feature_access(USER_EN, feature_key, now_utc=NOW_REF) is False
    cache.set_categories(await db.list_categories())

    # 4. Admin confirms UNLOCK (Premium -> Free) via WebApp API
    st_un, _, _, body_un, _ = await router.handle(
        "POST",
        "/api/webapp/admin/features/toggle",
        "",
        admin_hdr,
        json.dumps({"feature": feature_key, "is_free": True, "confirmed": True}).encode(),
    )
    data_un = json.loads(body_un)
    assert st_un == 200 and data_un["ok"] is True
    assert data_un["changed"] is True
    assert data_un["is_free"] is True
    assert data_un["status"] == "free"
    assert data_un["affected_users"] == 2
    assert data_un["sent"] == 2
    assert data_un["skipped"] == 1  # USER_BLOCKED skipped
    assert data_un["failed"] == 0

    # Instant cache invalidation: free user immediately has access without manual cache clear!
    assert await sub_svc.has_feature_access(USER_EN, feature_key, now_utc=NOW_REF) is True
    assert await sub_svc.has_feature_access(USER_BN, feature_key, now_utc=NOW_REF) is True

    # Verify audit log recorded
    assert any(
        a["action"] == "feature_access_toggle"
        and a["admin_id"] == ADMIN_ID
        and a["details"]["feature"] == feature_key
        and a["details"]["is_free"] is True
        for a in db.store.audit_log
    )

    # Verify BN & EN unlock messages delivered ONLY to USER_BN and USER_EN (NOT USER_PREM or USER_BLOCKED)
    by_chat = {m["chat_id"]: m for m in bot.sent_messages}
    assert set(by_chat.keys()) == {USER_BN, USER_EN}
    assert f"🔓 <b>{spec['name_bn']} এখন Free</b>" in by_chat[USER_BN]["text"]
    assert "এখনই ব্যবহার করুন" in by_chat[USER_BN]["text"]
    assert f"🔓 <b>{spec['name_en']} is now Free</b>" in by_chat[USER_EN]["text"]
    assert "Use it now" in by_chat[USER_EN]["text"]
    # Protected notifications!
    assert is_protected_notification_message(USER_BN, by_chat[USER_BN]["message_id"]) is True
    assert is_protected_notification_message(USER_EN, by_chat[USER_EN]["message_id"]) is True

    # Verify WebApp public /api/webapp/auth visibility immediately reflects Free
    st_auth, _, _, body_auth, _ = await router.handle("POST", "/api/webapp/auth", "", pub_hdr, b"{}")
    assert st_auth == 200
    auth_ctrl = {f["key"]: f for f in json.loads(body_auth)["controlled_features"]}
    assert auth_ctrl[feature_key]["is_free"] is True
    assert auth_ctrl[feature_key]["status"] == "free"

    # 5. Dedupe: repeating the same Free state sends ZERO broadcasts!
    bot.sent_messages.clear()
    st_dup, _, _, body_dup, _ = await router.handle(
        "POST",
        "/api/webapp/admin/features/toggle",
        "",
        owner_hdr,
        json.dumps({"feature": feature_key, "is_free": True, "confirmed": True}).encode(),
    )
    data_dup = json.loads(body_dup)
    assert st_dup == 200 and data_dup["changed"] is False and data_dup["deduped"] is True
    assert data_dup["sent"] == 0 and len(bot.sent_messages) == 0

    # 6. Owner confirms LOCK (Free -> Premium)
    st_lk, _, _, body_lk, _ = await router.handle(
        "POST",
        "/api/webapp/admin/features/toggle",
        "",
        owner_hdr,
        json.dumps({"feature": feature_key, "is_free": False, "confirmed": True}).encode(),
    )
    data_lk = json.loads(body_lk)
    assert st_lk == 200 and data_lk["changed"] is True
    assert data_lk["is_free"] is False
    assert data_lk["status"] == "premium"
    assert data_lk["sent"] == 2
    assert data_lk["skipped"] == 1

    # Instant server-side revocation for non-premium users (Premium user still has access!)
    assert await sub_svc.has_feature_access(USER_EN, feature_key, now_utc=NOW_REF) is False
    assert await sub_svc.has_feature_access(USER_PREM, feature_key, now_utc=NOW_REF) is True

    # Verify BN & EN lock messages include locked template + benefits + inline WebApp Premium button
    lk_by_chat = {m["chat_id"]: m for m in bot.sent_messages}
    assert set(lk_by_chat.keys()) == {USER_BN, USER_EN}
    assert f"🔒 <b>{escape(spec['name_bn'])} এখন Premium</b>" in lk_by_chat[USER_BN]["text"]
    assert escape(spec["benefits_bn"]) in lk_by_chat[USER_BN]["text"]
    assert lk_by_chat[USER_BN]["reply_markup"].inline_keyboard[0][0].web_app.url == WEBAPP_URL
    assert f"🔒 <b>{escape(spec['name_en'])} is now Premium</b>" in lk_by_chat[USER_EN]["text"]
    assert escape(spec["benefits_en"]) in lk_by_chat[USER_EN]["text"]
    assert lk_by_chat[USER_EN]["reply_markup"].inline_keyboard[0][0].web_app.url == WEBAPP_URL
    assert is_protected_notification_message(USER_BN, lk_by_chat[USER_BN]["message_id"]) is True
    assert is_protected_notification_message(USER_EN, lk_by_chat[USER_EN]["message_id"]) is True

    # Verify WebApp admin overview reflects locked Premium status + exact affected count
    st_ov, _, _, body_ov, _ = await router.handle("GET", "/api/webapp/admin/overview", "", owner_hdr, b"")
    ov_data = json.loads(body_ov)
    assert st_ov == 200
    ov_ctrl = {f["key"]: f for f in ov_data["controlled_features"]}
    assert ov_ctrl[feature_key]["is_free"] is False
    assert ov_ctrl[feature_key]["affected_users"] == 2


# =====================================================================
# 3. Bot Menu Visibility & Server-Side Gating for All 10 Features (BN & EN)
# =====================================================================
@pytest.mark.asyncio
@pytest.mark.parametrize("lang", ["en", "bn"])
async def test_v203_bot_menu_visibility_and_server_gating_all_10_features(lang: str) -> None:
    db, bot, cache, sub_svc, _, _, ctx = await _build_fixture_env()
    events = await _seed_all_event_types(db)
    uid = USER_BN if lang == "bn" else USER_EN

    # Baseline: ALL features Premium -> ALL buttons visible on Home, Premium ones marked 🔒!
    upd0 = FakeUpdate(user_id=uid, username="u", text="/menu")
    await start_handlers.menu_command(upd0, ctx)
    sess0 = await db.get_user_session(uid)
    assert sess0["screen"] == "nonpremium_menu"
    labels0 = [b for row in sess0["keyboard_rows"] for b in row]
    assert any("🏦" in l and "🔒" in l for l in labels0)
    assert any("🌐" in l and "🔒" in l for l in labels0)
    assert any("⚡" in l and "🔒" in l for l in labels0)
    assert any(t(lang, "btn_reward_calculator") in l and "🔒" in l for l in labels0)

    # Tapping locked Binance Internal -> blocked server-side, prompt + inline WebApp button, ZERO event leak!
    locked_internal_btn = next(l for l in labels0 if "🏦" in l)
    upd_blk = FakeUpdate(user_id=uid, username="u", text=locked_internal_btn)
    await start_handlers.dispatch_text_message(upd_blk, ctx)
    assert (await db.get_user_session(uid))["screen"] == "nonpremium_menu"
    assert not any("Spot Tournament S99" in r["text"] or "স্পট টুর্নামেন্ট S99" in r["text"] for r in upd_blk.effective_message.replies)
    assert any(
        getattr(r.get("reply_markup"), "inline_keyboard", None)
        and r["reply_markup"].inline_keyboard[0][0].web_app.url == WEBAPP_URL
        for r in upd_blk.effective_message.replies
    )

    # 1. Spot Tournament toggle Free -> Binance Internal loses 🔒 immediately; Web3/Alpha/Calculator KEEP 🔒!
    await sub_svc.toggle_feature_access("spot_tournament", True, actor_id=OWNER_ID, actor_role="owner", confirmed=True, cache=cache)
    upd1 = FakeUpdate(user_id=uid, username="u", text="/menu")
    await start_handlers.menu_command(upd1, ctx)
    sess1 = await db.get_user_session(uid)
    labels1 = [b for row in sess1["keyboard_rows"] for b in row]
    internal_btn = next(l for l in labels1 if "🏦" in l)
    assert "🔒" not in internal_btn
    assert any("🌐" in l and "🔒" in l for l in labels1)
    assert any("⚡" in l and "🔒" in l for l in labels1)
    assert f"{t(lang, 'btn_reward_calculator')} 🔒" in labels1

    # Enter Spot -> Subcategory -> Spot Event Detail:
    # Because join_guides=False & calculators=False, BOTH buttons ARE visible AND marked 🔒!
    await tap_button(uid, internal_btn, ctx)
    sess_cat = await db.get_user_session(uid)
    spot_sub_btn = next(lbl for lbl, act in sess_cat["button_map"].items() if act.get("action") == "sub")
    assert "🔒" not in spot_sub_btn
    await tap_button(uid, spot_sub_btn, ctx)
    sess_sub = await db.get_user_session(uid)
    ev_btn = next(lbl for lbl, act in sess_sub["button_map"].items() if act.get("action") == "ev")
    await tap_button(uid, ev_btn, ctx)
    sess_det = await db.get_user_session(uid)
    det_labels = [b for row in sess_det["keyboard_rows"] for b in row]
    assert f"{t(lang, 'btn_how_to_join_guide')} 🔒" in det_labels
    assert f"{t(lang, 'btn_reward_calculator')} 🔒" in det_labels

    # Tapping locked Join Guide on event detail -> blocked server-side, ZERO guide leak!
    upd_glk = FakeUpdate(user_id=uid, username="u", text=f"{t(lang, 'btn_how_to_join_guide')} 🔒")
    await start_handlers.dispatch_text_message(upd_glk, ctx)
    assert (await db.get_user_session(uid))["screen"] == "nonpremium_menu"
    assert any("🔒" in r["text"] for r in upd_glk.effective_message.replies)
    assert not any("Step 1: Register" in r["text"] or "ধাপ ১" in r["text"] for r in upd_glk.effective_message.replies)

    # 2. Unlock join_guides + calculators -> BOTH buttons immediately lose 🔒!
    await sub_svc.toggle_feature_access("join_guides", True, actor_id=OWNER_ID, actor_role="owner", confirmed=True, cache=cache)
    await sub_svc.toggle_feature_access("calculators", True, actor_id=OWNER_ID, actor_role="owner", confirmed=True, cache=cache)
    await tap_button(uid, internal_btn, ctx)
    await tap_button(uid, spot_sub_btn, ctx)
    await tap_button(uid, ev_btn, ctx)
    sess_det2 = await db.get_user_session(uid)
    det_labels2 = [b for row in sess_det2["keyboard_rows"] for b in row]
    assert t(lang, "btn_how_to_join_guide") in det_labels2
    assert t(lang, "btn_reward_calculator") in det_labels2
    assert not any("🔒" in l for l in det_labels2)

    # Tapping Join Guide succeeds when join_guides=True (returns friendly join guide text!)
    guide_reply = await tap_button(uid, t(lang, "btn_how_to_join_guide"), ctx)
    assert (await db.get_user_session(uid))["screen"] == "event_detail"
    assert ("Spot Tournament S99" in guide_reply["text"]) or ("স্পট টুর্নামেন্ট S99" in guide_reply["text"])

    # Now LOCK join_guides -> direct stale unlocked tap is blocked server-side!
    await sub_svc.toggle_feature_access("join_guides", False, actor_id=OWNER_ID, actor_role="owner", confirmed=True, cache=cache)
    await tap_button(uid, t(lang, "btn_how_to_join_guide"), ctx)
    assert (await db.get_user_session(uid))["screen"] == "nonpremium_menu"

    # 3. Granular Web3 visible-locked: unlock ONLY web3_defi -> ALL 3 subcats visible, DeFi normal, Booster & Pre-TGE 🔒!
    await sub_svc.toggle_feature_access("web3_defi", True, actor_id=ADMIN_ID, actor_role="admin", confirmed=True, cache=cache)
    upd_w3 = FakeUpdate(user_id=uid, username="u", text="/menu")
    await start_handlers.menu_command(upd_w3, ctx)
    sess_m = await db.get_user_session(uid)
    web3_btn = next(lbl for lbl, act in sess_m["button_map"].items() if "🌐" in lbl)
    assert "🔒" not in web3_btn
    await tap_button(uid, web3_btn, ctx)
    sess_w3 = await db.get_user_session(uid)
    w3_subs = [lbl for lbl, act in sess_w3["button_map"].items() if act.get("action") == "sub"]
    assert len(w3_subs) == 3
    unlocked_w3 = [s for s in w3_subs if "🔒" not in s]
    locked_w3 = [s for s in w3_subs if "🔒" in s]
    assert len(unlocked_w3) == 1 and "DeFi" in unlocked_w3[0]
    assert len(locked_w3) == 2

    # Tapping a locked Web3 subcategory (Booster 🔒) -> blocked server-side, ZERO Booster event leak!
    upd_blk_b = FakeUpdate(user_id=uid, username="u", text=locked_w3[0])
    await start_handlers.dispatch_text_message(upd_blk_b, ctx)
    assert (await db.get_user_session(uid))["screen"] == "nonpremium_menu"
    assert not any("Booster Quest W1" in r["text"] or "বুস্টার কোয়েস্ট W1" in r["text"] for r in upd_blk_b.effective_message.replies)

    # Unlock web3_booster & web3_pre_tge -> locks disappear immediately!
    await sub_svc.toggle_feature_access("web3_booster", True, actor_id=ADMIN_ID, actor_role="admin", confirmed=True, cache=cache)
    await sub_svc.toggle_feature_access("web3_pre_tge", True, actor_id=ADMIN_ID, actor_role="admin", confirmed=True, cache=cache)
    await tap_button(uid, web3_btn, ctx)
    w3_subs_all_free = [lbl for lbl, act in (await db.get_user_session(uid))["button_map"].items() if act.get("action") == "sub"]
    assert len(w3_subs_all_free) == 3 and not any("🔒" in s for s in w3_subs_all_free)

    # 4. Granular Alpha visible-locked: unlock ONLY alpha_points -> Alpha shows BOTH subcats (Points normal, Trading 🔒)!
    await sub_svc.toggle_feature_access("alpha_points", True, actor_id=OWNER_ID, actor_role="owner", confirmed=True, cache=cache)
    await tap_button(uid, t(lang, "btn_main_menu"), ctx)
    sess_ma = await db.get_user_session(uid)
    alpha_btn = next(l for l in sess_ma["button_map"] if "⚡" in l)
    assert "🔒" not in alpha_btn
    await tap_button(uid, alpha_btn, ctx)
    a_subs = [lbl for lbl, act in (await db.get_user_session(uid))["button_map"].items() if act.get("action") == "sub"]
    assert len(a_subs) == 2
    assert len([s for s in a_subs if "🔒" not in s]) == 1
    assert len([s for s in a_subs if "🔒" in s]) == 1

    await sub_svc.toggle_feature_access("alpha_trading", True, actor_id=OWNER_ID, actor_role="owner", confirmed=True, cache=cache)
    await tap_button(uid, t(lang, "btn_main_menu"), ctx)
    sess_ma2 = await db.get_user_session(uid)
    await tap_button(uid, next(l for l in sess_ma2["button_map"] if "⚡" in l), ctx)
    a_subs2 = [lbl for lbl, act in (await db.get_user_session(uid))["button_map"].items() if act.get("action") == "sub"]
    assert len(a_subs2) == 2 and not any("🔒" in s for s in a_subs2)

    # 5. Settings visible-locked: open Settings BEFORE unlocking notifications -> Notification buttons carry 🔒 & block on tap!
    await tap_button(uid, t(lang, "btn_main_menu"), ctx)
    await tap_button(uid, t(lang, "btn_settings"), ctx)
    sess_set_lk = await db.get_user_session(uid)
    assert sess_set_lk["screen"] == "settings"
    notif_btn_lk = next(lbl for lbl, act in sess_set_lk["button_map"].items() if act.get("action") == "settings_toggle_notif")
    subs_btn_lk = next(lbl for lbl, act in sess_set_lk["button_map"].items() if act.get("action") == "settings_subs")
    assert "🔒" in notif_btn_lk and "🔒" in subs_btn_lk
    await tap_button(uid, notif_btn_lk, ctx)
    assert (await db.get_user_session(uid))["screen"] == "nonpremium_menu"

    # Unlock leaderboard_notifications -> Settings notification buttons lose 🔒 immediately!
    await sub_svc.toggle_feature_access("leaderboard_notifications", True, actor_id=OWNER_ID, actor_role="owner", confirmed=True, cache=cache)
    await tap_button(uid, t(lang, "btn_settings"), ctx)
    sess_set_free = await db.get_user_session(uid)
    notif_btn_free = next(lbl for lbl, act in sess_set_free["button_map"].items() if act.get("action") == "settings_toggle_notif")
    subs_btn_free = next(lbl for lbl, act in sess_set_free["button_map"].items() if act.get("action") == "settings_subs")
    assert "🔒" not in notif_btn_free and "🔒" not in subs_btn_free

    # 6. Active Premium user sees ZERO 🔒 markers on Home, Category, Event Detail & Settings!
    upd_p = FakeUpdate(user_id=USER_PREM, username="prem_vip", text="/menu")
    await start_handlers.menu_command(upd_p, ctx)
    sess_p = await db.get_user_session(USER_PREM)
    assert sess_p["screen"] == "main_menu"
    assert not any("🔒" in b for row in sess_p["keyboard_rows"] for b in row)
    await tap_button(USER_PREM, t("en", "btn_settings"), ctx)
    sess_p_set = await db.get_user_session(USER_PREM)
    assert sess_p_set["screen"] == "settings"
    assert not any("🔒" in b for row in sess_p_set["keyboard_rows"] for b in row)
    _ = events


# =====================================================================
# 4. Notification Gating Across All Event Types + Leaderboard vs New Event
# =====================================================================
@pytest.mark.asyncio
async def test_v203_notification_gating_all_event_types_and_channels() -> None:
    db, bot, cache, sub_svc, _, notifier, _ = await _build_fixture_env()
    events = await _seed_all_event_types(db)

    # All flags False -> free users (USER_BN, USER_EN) are strictly gated out; USER_PREM receives it!
    bot.sent_messages.clear()
    await notifier.notify_new_event(events["spot_tournament"])
    recips0 = {m["chat_id"] for m in bot.sent_messages}
    assert USER_PREM in recips0
    assert USER_BN not in recips0
    assert USER_EN not in recips0

    # Unlock ONLY spot_tournament (new_event_notifications still False) -> free users STILL blocked from notifications!
    await sub_svc.toggle_feature_access("spot_tournament", True, actor_id=OWNER_ID, actor_role="owner", confirmed=True, cache=cache)
    assert await sub_svc.has_notification_access(USER_EN, "binance_internal", kind="new_event", event_type="spot_tournament", now_utc=NOW_REF) is False
    assert await sub_svc.has_notification_access(USER_EN, "binance_internal", kind="leaderboard", event_type="spot_tournament", now_utc=NOW_REF) is False

    # Unlock leaderboard_notifications ONLY -> Spot leaderboard allowed, Spot new_event STILL blocked!
    await sub_svc.toggle_feature_access("leaderboard_notifications", True, actor_id=OWNER_ID, actor_role="owner", confirmed=True, cache=cache)
    assert await sub_svc.has_notification_access(USER_EN, "binance_internal", kind="leaderboard", event_type="spot_tournament", now_utc=NOW_REF) is True
    assert await sub_svc.has_notification_access(USER_EN, "binance_internal", kind="new_event", event_type="spot_tournament", now_utc=NOW_REF) is False

    # Unlock new_event_notifications -> Spot new_event allowed, but Web3 DeFi / Booster / Pre-TGE / Alpha STILL blocked!
    await sub_svc.toggle_feature_access("new_event_notifications", True, actor_id=OWNER_ID, actor_role="owner", confirmed=True, cache=cache)
    assert await sub_svc.has_notification_access(USER_EN, "binance_internal", kind="new_event", event_type="spot_tournament", now_utc=NOW_REF) is True
    assert await sub_svc.has_notification_access(USER_EN, "binance_web3", kind="new_event", event_type="defi", now_utc=NOW_REF) is False
    assert await sub_svc.has_notification_access(USER_EN, "binance_web3", kind="new_event", event_type="booster", now_utc=NOW_REF) is False
    assert await sub_svc.has_notification_access(USER_EN, "binance_web3", kind="new_event", event_type="pre_tge", now_utc=NOW_REF) is False
    assert await sub_svc.has_notification_access(USER_EN, "binance_alpha", kind="new_event", event_type="alpha_points", now_utc=NOW_REF) is False
    assert await sub_svc.has_notification_access(USER_EN, "binance_alpha", kind="new_event", event_type="alpha_trading", now_utc=NOW_REF) is False

    # Unlock each remaining event feature individually and prove live NotificationService broadcast delivers to USER_BN + USER_EN + USER_PREM
    for feat_key, ev_type in (
        ("web3_defi", "defi"),
        ("web3_booster", "booster"),
        ("web3_pre_tge", "pre_tge"),
        ("alpha_points", "alpha_points"),
        ("alpha_trading", "alpha_trading"),
    ):
        await sub_svc.toggle_feature_access(feat_key, True, actor_id=ADMIN_ID, actor_role="admin", confirmed=True, cache=cache)
        bot.sent_messages.clear()
        await notifier.notify_new_event(events[ev_type])
        recips_n = {m["chat_id"] for m in bot.sent_messages}
        assert {USER_BN, USER_EN, USER_PREM}.issubset(recips_n)

    # Lock leaderboard_notifications -> Spot leaderboard notifications immediately revoked for free users (USER_PREM still allowed)
    await sub_svc.toggle_feature_access("leaderboard_notifications", False, actor_id=OWNER_ID, actor_role="owner", confirmed=True, cache=cache)
    assert await sub_svc.has_notification_access(USER_EN, "binance_internal", kind="leaderboard", event_type="spot_tournament", now_utc=NOW_REF) is False
    assert await sub_svc.has_notification_access(USER_PREM, "binance_internal", kind="leaderboard", event_type="spot_tournament", now_utc=NOW_REF) is True


# =====================================================================
# 5. Rate-Limit Safety (429 Retry), Live 403 Block Handling, Dedupe Key,
#    and Bot Admin Panel End-to-End Flow (BN & EN)
# =====================================================================
@pytest.mark.asyncio
async def test_v203_rate_limit_429_retry_403_block_dedupe_and_bot_admin_panel() -> None:
    db, bot, cache, sub_svc, _, _, ctx = await _build_fixture_env()

    # Add a live 403 user and a 429 retry-once user
    await db.upsert_user(USER_403_LIVE, "live_403")
    await db.set_user_language(USER_403_LIVE, "en")
    await db.upsert_user(USER_429_RETRY, "retry_429")
    await db.set_user_language(USER_429_RETRY, "bn")
    bot.blocked_user_ids.add(USER_403_LIVE)
    bot.retry_once_user_ids.add(USER_429_RETRY)

    # Toggle calculators FREE with explicit dedupe_key
    res = await sub_svc.toggle_feature_access(
        "calculators",
        True,
        actor_id=OWNER_ID,
        actor_role="owner",
        confirmed=True,
        cache=cache,
        dedupe_key="calc-unlock-batch-1",
    )
    assert res["ok"] is True and res["changed"] is True
    assert res["affected_users"] == 4  # USER_BN, USER_EN, USER_403_LIVE, USER_429_RETRY
    assert res["sent"] == 3            # USER_BN, USER_EN, USER_429_RETRY (succeeded after 429 retry!)
    assert res["retried_429"] == 1
    assert res["blocked_403"] == 1
    assert res["skipped"] == 2         # USER_BLOCKED (pre-blocked) + USER_403_LIVE (live 403)
    assert res["failed"] == 0
    assert (await db.get_user(USER_403_LIVE))["is_blocked"] is True

    # Repeat with same dedupe_key -> deduped cleanly!
    bot.sent_messages.clear()
    res_dup = await sub_svc.toggle_feature_access(
        "calculators",
        False,
        actor_id=OWNER_ID,
        actor_role="owner",
        confirmed=True,
        cache=cache,
        dedupe_key="calc-unlock-batch-1",
    )
    assert res_dup["changed"] is False and res_dup["deduped"] is True and len(bot.sent_messages) == 0

    # Bot Admin Panel end-to-end (Admin in BN toggles Reward Calculator back to Premium with confirmation!)
    upd_adm = FakeUpdate(user_id=ADMIN_ID, username="staff_admin", text="/admin")
    await admin_handlers.admin_command(upd_adm, ctx)
    sess_adm = await db.get_user_session(ADMIN_ID)
    assert sess_adm["screen"] == "admin_menu"
    feat_btn = t("bn", "btn_admin_feature_control")
    assert feat_btn in extract_button_texts(upd_adm.effective_message.replies[-1]["reply_markup"])

    await tap_button(ADMIN_ID, feat_btn, ctx)
    sess_fl = await db.get_user_session(ADMIN_ID)
    assert sess_fl["screen"] == "adm_feat_list"
    calc_row_btn = next(
        lbl for lbl, act in sess_fl["button_map"].items()
        if act.get("action") == "adm_feat_ask" and act.get("feature") == "calculators"
    )
    assert "🔓 Free" in calc_row_btn

    # Tap Reward Calculator -> opens Confirmation screen BEFORE mutating DB!
    await tap_button(ADMIN_ID, calc_row_btn, ctx)
    sess_cf = await db.get_user_session(ADMIN_ID)
    assert sess_cf["screen"] == "adm_feat_confirm"
    assert (await sub_svc.get_feature_flags(bypass_cache=True))["calculators"] is True  # Not changed yet!

    # Tap Confirm & Notify -> executes lock, audit log, broadcast, returns to adm_feat_list with report!
    bot.sent_messages.clear()
    reply_done = await tap_button(ADMIN_ID, t("bn", "btn_admin_feat_confirm"), ctx)
    assert (await db.get_user_session(ADMIN_ID))["screen"] == "adm_feat_list"
    assert (await sub_svc.get_feature_flags(bypass_cache=True))["calculators"] is False
    assert "পাঠানো হয়েছে" in reply_done["text"]
    assert len(bot.sent_messages) == 3  # USER_BN, USER_EN, USER_429_RETRY (USER_403_LIVE now skipped!)


# =====================================================================
# 6. v2.0.4 Server-Driven Checkout Feature List (Plans + Pay Page, BN/EN)
# =====================================================================
@pytest.mark.asyncio
async def test_v204_checkout_feature_list_server_driven_bn_en_auto_updates() -> None:
    """Plans & Checkout show ONLY currently Premium features; free features hidden;
    auto-updates instantly on admin toggle (premium->free removes, free->premium adds), BN & EN.
    """
    _, _, _, sub_svc, router, _, _ = await _build_fixture_env()

    admin_hdr = {"x-telegram-init-data": _make_init_data(ADMIN_ID, username="staff_admin")}
    owner_hdr = {"x-telegram-init-data": _make_init_data(OWNER_ID, username="owner_boss")}
    bn_hdr = {"x-telegram-init-data": _make_init_data(USER_BN, username="bn_user", language_code="bn")}
    en_hdr = {"x-telegram-init-data": _make_init_data(USER_EN, username="en_user", language_code="en")}

    # Verify WebApp HTML embeds server-driven checkout list & auto-refresh hook
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert "pay-checkout-features-card" in html
    assert "pay-checkout-features-list" in html
    assert "/api/webapp/checkout-features" in html
    assert "refreshCheckoutFeatures" in html
    assert "প্রিমিয়ামে যা থাকছে" in html
    assert "Included in Premium" in html

    # 1. Baseline: ALL 10 features are Premium -> checkout_features returns all 10 in BN & EN
    st_a, _, _, b_a, _ = await router.handle("POST", "/api/webapp/auth", "", bn_hdr, b"{}")
    assert st_a == 200
    auth_cf = json.loads(b_a)["checkout_features"]
    assert [f["key"] for f in auth_cf] == list(CONTROLLED_FEATURE_KEYS)
    for item in auth_cf:
        spec = CONTROLLED_FEATURE_MAP[item["key"]]
        assert item["name_bn"] == spec["name_bn"]
        assert item["name_en"] == spec["name_en"]
        assert item["status"] == "premium"

    # 2. For EVERY ONE of the 10 features:
    #    - Admin toggles Premium -> Free: feature immediately REMOVED from checkout_features
    #    - Admin toggles Free -> Premium: feature immediately ADDED BACK in canonical order
    for key in CONTROLLED_FEATURE_KEYS:
        # Premium -> Free
        st_off, _, _, b_off, _ = await router.handle(
            "POST",
            "/api/webapp/admin/features/toggle",
            "",
            admin_hdr,
            json.dumps({"feature": key, "is_free": True, "confirmed": True}).encode(),
        )
        assert st_off == 200
        d_off = json.loads(b_off)
        assert key not in [f["key"] for f in d_off["checkout_features"]]
        assert len(d_off["checkout_features"]) == len(CONTROLLED_FEATURE_KEYS) - 1

        # Live GET /api/webapp/checkout-features (EN user) immediately hides freed feature
        st_cf, _, _, b_cf, _ = await router.handle("GET", "/api/webapp/checkout-features", "", en_hdr, b"")
        assert st_cf == 200
        live_keys = [f["key"] for f in json.loads(b_cf)["checkout_features"]]
        assert key not in live_keys and len(live_keys) == len(CONTROLLED_FEATURE_KEYS) - 1

        # Live POST /api/webapp/auth (BN user) also hides freed feature
        st_bn, _, _, b_bn, _ = await router.handle("POST", "/api/webapp/auth", "", bn_hdr, b"{}")
        assert st_bn == 200
        assert key not in [f["key"] for f in json.loads(b_bn)["checkout_features"]]

        # Free -> Premium
        st_on, _, _, b_on, _ = await router.handle(
            "POST",
            "/api/webapp/admin/features/toggle",
            "",
            admin_hdr,
            json.dumps({"feature": key, "is_free": False, "confirmed": True}).encode(),
        )
        assert st_on == 200
        d_on = json.loads(b_on)
        assert [f["key"] for f in d_on["checkout_features"]] == list(CONTROLLED_FEATURE_KEYS)

        # Live GET /api/webapp/checkout-features immediately adds it back in canonical order
        st_cf2, _, _, b_cf2, _ = await router.handle("GET", "/api/webapp/checkout-features", "", bn_hdr, b"")
        assert st_cf2 == 200
        assert [f["key"] for f in json.loads(b_cf2)["checkout_features"]] == list(CONTROLLED_FEATURE_KEYS)

    # 3. Multiple features toggled Free at once -> ONLY remaining Premium features appear
    for free_k in ("spot_tournament", "calculators", "join_guides"):
        await sub_svc.toggle_feature_access(free_k, True, actor_id=OWNER_ID, actor_role="owner", confirmed=True)
    st_mix, _, _, b_mix, _ = await router.handle("GET", "/api/webapp/checkout-features", "", en_hdr, b"")
    mix_keys = [f["key"] for f in json.loads(b_mix)["checkout_features"]]
    assert mix_keys == [k for k in CONTROLLED_FEATURE_KEYS if k not in ("spot_tournament", "calculators", "join_guides")]

    # 4. Global free_for_everyone=True -> checkout_features is empty ([])
    st_all, _, _, _, _ = await router.handle(
        "POST",
        "/api/webapp/admin/settings",
        "",
        owner_hdr,
        json.dumps({"free_for_everyone": True}).encode(),
    )
    assert st_all == 200
    st_empty, _, _, b_empty, _ = await router.handle("GET", "/api/webapp/checkout-features", "", bn_hdr, b"")
    empty_data = json.loads(b_empty)
    assert st_empty == 200 and empty_data["free_for_everyone"] is True
    assert empty_data["checkout_features"] == []

