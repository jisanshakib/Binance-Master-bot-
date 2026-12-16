"""v2.0.6 Acceptance Tests: Admin Users List, Premium Gift, and Channel Application Rules.

Covers EVERY numbered acceptance test in sections 2.4, 3.6, 4.5, 5.4, and 6.3:
  - Change 1 (2.4): Dashboard Total Users == Users List total == users table count (0, 1, 6+);
    tappable card UI; no-username rendering BN/EN; case-insensitive partial search across all users;
    non-admin 403 & zero leak.
  - Change 2 (3.6): Gift 7d to free user (active, expiry=now+7d, locked BN/EN protected notification,
    buttons unmarked, revenue unchanged); gift 30d to active extends by 30d; gift to expired restarts
    from now; unlimited rejected; invalid days (0, -5, 1.5, 366, text) rejected BN+EN; double submit
    grants once (idempotency); non-admin 403; blocked-bot user keeps gift & reports delivery failed.
  - Change 3 (4.5): Same channel via 6 formats/cases from 6 accounts -> 1st succeeds, 5 rejected with
    privacy-safe duplicate message & 1 row; two simultaneous submits -> exactly 1 succeeds;
    rejected channel cooldown (24h wait before, allowed after); approval-time re-check blocks 2nd
    unlimited; owner-only release frees key (admin gets 403); migration/duplicate audit.
  - Change 4 (5.4): 2,999 rejected with current=2,999 & needed=1 (no row); 3,000 accepted; 4,500
    accepted; nonexistent channel -> not-found message (no invented count); API failure -> try-again
    message & no row; zero "5,000" / "৫,০০০" left in channel-application UI text BN or EN.
  - Change 5 (6.3): Submit without contact username blocked; invalid formats (@ab, space, leading
    digit, 40 chars) rejected; "@Name"/"name"/"NAME" normalized to "name" & displayed "@name";
    admin sees tappable contact link; normal users never see other users' contact usernames.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from telegram.error import BadRequest, NetworkError

from bot.cache import BotCache
from bot.config import BOT_VERSION
from bot.handlers import start as start_handlers
from bot.services.subscription import (
    MIN_CHANNEL_ADMIN_SUBS,
    PaymentVerifyService,
    SubscriptionService,
    format_dhaka_gift_date,
    normalize_channel_reference,
    normalize_contact_username,
)
from bot.ui import is_protected_notification_message
from bot.webapp import WebAppRouter
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase

REPO_ROOT = Path(__file__).resolve().parents[1]
BOT_TOKEN = "112233445:TEST_V206_USERS_GIFT_CHANNEL_TOKEN"
OWNER_ID = 910001
ADMIN_ID = 910002
NOW_REF = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)


def _make_init_data(
    user_id: int,
    *,
    username: str = "",
    first_name: str = "User",
    last_name: str = "",
    language_code: str = "en",
) -> str:
    auth_date = int(datetime.now(timezone.utc).timestamp())
    user_obj: dict[str, Any] = {
        "id": int(user_id),
        "first_name": first_name,
        "language_code": language_code,
    }
    if last_name:
        user_obj["last_name"] = last_name
    if username:
        user_obj["username"] = username
    pairs = {
        "auth_date": str(auth_date),
        "query_id": f"QID-{user_id}",
        "user": json.dumps(user_obj, separators=(",", ":")),
    }
    dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs.keys()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret_key, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(pairs)


async def _make_env() -> tuple[InMemoryDatabase, FakeBot, BotCache, SubscriptionService, WebAppRouter, FakeContext]:
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.add_admin(OWNER_ID, ADMIN_ID, "bme_staff")
    bot = FakeBot()
    cache = BotCache()
    sub_svc = SubscriptionService(
        db=db,
        premium_enabled=True,
        webapp_url="https://bme.example.com/webapp",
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
    ctx = FakeContext(
        bot=bot,
        bot_data={
            "db": db,
            "cache": cache,
            "owner_id": OWNER_ID,
            "subscription_service": sub_svc,
        },
    )
    return db, bot, cache, sub_svc, router, ctx


# =====================================================================
# CHANGE 1 (2.4) — Total Users Card Opens Full User List
# =====================================================================
@pytest.mark.asyncio
async def test_v206_change1_total_users_consistency_search_no_username_and_rbac() -> None:
    db, _, _, _, router, _ = await _make_env()
    owner_hdr = {"x-telegram-init-data": _make_init_data(OWNER_ID, username="owner_bme", first_name="Owner")}
    admin_hdr = {"x-telegram-init-data": _make_init_data(ADMIN_ID, username="bme_staff", first_name="Staff")}
    public_hdr = {"x-telegram-init-data": _make_init_data(810001, username="public_guy", first_name="Public")}

    # 1. With 0 users in users table -> Dashboard total == List total == 0
    st0, _, _, b0, _ = await router.handle("GET", "/api/webapp/admin/overview", "", owner_hdr, b"")
    st_u0, _, _, bu0, _ = await router.handle("GET", "/api/webapp/admin/users", "", owner_hdr, b"")
    assert st0 == 200 and json.loads(b0)["stats"]["total_bot_users"] == 0
    assert st_u0 == 200 and json.loads(bu0)["total"] == 0 and json.loads(bu0)["users"] == []

    # 2. With 1 user (no username!) -> Dashboard total == List total == 1, username is None (never raw ID!)
    await db.upsert_user(810010, None, first_name="Rahim", last_name="Uddin")
    await db.set_user_language(810010, "bn")
    db.store.users[810010]["created_at"] = NOW_REF
    st1, _, _, b1, _ = await router.handle("GET", "/api/webapp/admin/overview", "", owner_hdr, b"")
    st_u1, _, _, bu1, _ = await router.handle("GET", "/api/webapp/admin/users", "", owner_hdr, b"")
    assert json.loads(b1)["stats"]["total_bot_users"] == 1
    d_u1 = json.loads(bu1)
    assert d_u1["total"] == 1
    assert d_u1["users"][0]["username"] is None
    assert d_u1["users"][0]["display_name"] == "Rahim Uddin"
    assert d_u1["users"][0]["language"] == "bn"

    # 3. With 6+ users (including blocked user & active premium user) -> exact match & newest first
    for idx in range(1, 7):
        uid = 810100 + idx
        await db.upsert_user(
            uid,
            f"TraderAlpha_{idx}" if idx != 3 else None,
            first_name=f"Name{idx}",
            last_name="Khan",
        )
        await db.set_user_language(uid, "bn" if idx % 2 == 0 else "en")
        db.store.users[uid]["created_at"] = NOW_REF + timedelta(minutes=idx)
    await db.mark_user_blocked(810102)

    st6, _, _, b6, _ = await router.handle("GET", "/api/webapp/admin/overview", "", admin_hdr, b"")
    st_u6, _, _, bu6, _ = await router.handle("GET", "/api/webapp/admin/users", "", admin_hdr, b"")
    ov6 = json.loads(b6)
    ul6 = json.loads(bu6)
    assert st6 == 200 and st_u6 == 200
    assert ov6["stats"]["total_bot_users"] == ul6["total"] == len(db.store.users) == 7
    # Newest first
    assert ul6["users"][0]["user_id"] == 810106
    # Blocked user stays in list with is_blocked=True
    blocked_row = next(u for u in ul6["users"] if u["user_id"] == 810102)
    assert blocked_row["is_blocked"] is True

    # 4. Partial case-insensitive search across ALL users (even with limit=2 pagination!)
    _, _, _, bu_search, _ = await router.handle(
        "GET", "/api/webapp/admin/users", "search=alpha_1&limit=2&offset=0", owner_hdr, b""
    )
    ds = json.loads(bu_search)
    assert ds["filtered_total"] == 1 and ds["users"][0]["user_id"] == 810101
    # Search by display name
    _, _, _, bu_name, _ = await router.handle(
        "GET", "/api/webapp/admin/users", "search=rahim", owner_hdr, b""
    )
    assert json.loads(bu_name)["filtered_total"] == 1
    # No-match returns empty list cleanly
    _, _, _, bu_none, _ = await router.handle(
        "GET", "/api/webapp/admin/users", "search=doesnotexist_xyz", owner_hdr, b""
    )
    assert json.loads(bu_none)["filtered_total"] == 0 and json.loads(bu_none)["users"] == []

    # 5. Non-admin calling users list directly gets 403 & zero user data
    st_pub, _, _, b_pub, _ = await router.handle("GET", "/api/webapp/admin/users", "", public_hdr, b"")
    assert st_pub == 403 and json.loads(b_pub)["error"] == "admin_required"
    assert "TraderAlpha" not in b_pub.decode("utf-8")

    # 6. HTML verification: tappable Total Users card, No username BN+EN, back button
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert 'id="btn-dash-total-users"' in html
    assert "openUsersFromDashboard()" in html
    assert "ইউজারনেম নেই" in html and "No username" in html
    assert 'id="btn-users-back-dash"' in html


# =====================================================================
# CHANGE 2 (3.6) — Gift Premium Days to a User
# =====================================================================
@pytest.mark.asyncio
async def test_v206_change2_gift_premium_rules_idempotency_notifications_and_zero_income() -> None:
    db, bot, _, sub_svc, router, ctx = await _make_env()
    owner_hdr = {"x-telegram-init-data": _make_init_data(OWNER_ID, username="owner_bme")}
    admin_hdr = {"x-telegram-init-data": _make_init_data(ADMIN_ID, username="bme_staff")}
    public_hdr = {"x-telegram-init-data": _make_init_data(820001, username="free_bn")}

    # Seed users: free BN, active EN (10d left), expired EN, unlimited, blocked-bot
    u_free_bn = 820001
    u_active_en = 820002
    u_expired = 820003
    u_unlim = 820004
    u_blocked = 820005

    await db.upsert_user(u_free_bn, "free_bn", first_name="Karim")
    await db.set_user_language(u_free_bn, "bn")
    # Turn OFF category notifications to prove transactional gift notification still sends!
    await db.set_user_category_subscription(u_free_bn, "binance_internal", False)
    await db.set_user_notifications(u_free_bn, False)

    await db.upsert_user(u_active_en, "active_en", first_name="Alice")
    await db.set_user_language(u_active_en, "en")
    cur_exp = datetime.now(timezone.utc) + timedelta(days=10)
    await db.upsert_subscription(
        u_active_en,
        plan="monthly",
        starts_at=datetime.now(timezone.utc) - timedelta(days=20),
        expires_at=cur_exp,
        unlimited=False,
        source="payment",
        status="active",
    )

    await db.upsert_user(u_expired, "expired_u", first_name="Bob")
    await db.set_user_language(u_expired, "en")
    await db.upsert_subscription(
        u_expired,
        plan="monthly",
        starts_at=datetime.now(timezone.utc) - timedelta(days=40),
        expires_at=datetime.now(timezone.utc) - timedelta(days=10),
        unlimited=False,
        source="payment",
        status="expired",
    )

    await db.upsert_user(u_unlim, "unlim_u", first_name="Boss")
    await db.set_user_language(u_unlim, "en")
    await db.upsert_subscription(
        u_unlim,
        plan="unlimited",
        starts_at=datetime.now(timezone.utc) - timedelta(days=5),
        expires_at=None,
        unlimited=True,
        source="owner",
        status="active",
    )

    await db.upsert_user(u_blocked, "blocked_u", first_name="Ghost")
    await db.set_user_language(u_blocked, "en")
    bot.blocked_user_ids.add(u_blocked)

    # 1. Non-admin API call -> 403, no grant
    st_p, _, _, _, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/gift",
        "",
        public_hdr,
        json.dumps({"user_id": u_free_bn, "days": 7, "request_id": "req-unauth"}).encode(),
    )
    assert st_p == 403
    assert await sub_svc.is_user_premium(u_free_bn, bypass_cache=True) is False

    # 2. Invalid days (0, -5, 1.5, 366, "text") -> rejected BN+EN, no DB write
    for bad_days in (0, -5, 1.5, 366, "abc", "1.5", True, None):
        st_bad, _, _, b_bad, _ = await router.handle(
            "POST",
            "/api/webapp/admin/users/gift",
            "",
            admin_hdr,
            json.dumps({"user_id": u_free_bn, "days": bad_days}).encode(),
        )
        assert st_bad == 400
        dbad = json.loads(b_bad)
        assert dbad["error"] == "invalid_gift_days"
        assert dbad["message_en"] and dbad["message_bn"]
    assert await sub_svc.get_subscription(u_free_bn, bypass_cache=True) is None

    # 3. Unlimited user -> rejected server-side
    st_u, _, _, b_u, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/gift",
        "",
        owner_hdr,
        json.dumps({"user_id": u_unlim, "days": 7}).encode(),
    )
    assert st_u == 400 and json.loads(b_u)["error"] == "user_already_unlimited"

    # Attempting to pass unlimited=True to gift endpoint -> rejected even for owner!
    st_unlim_try, _, _, _, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/gift",
        "",
        owner_hdr,
        json.dumps({"user_id": u_free_bn, "days": 7, "unlimited": True}).encode(),
    )
    assert st_unlim_try == 400

    # 4. Gift 7 days to free BN user (by appointed admin!) -> active, expiry=now+7d, BN protected notification,
    #    buttons immediately unmarked, revenue stays 0.00 USDT!
    bot.sent_messages.clear()
    st_g1, _, _, b_g1, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/gift",
        "",
        admin_hdr,
        json.dumps({"user_id": u_free_bn, "days": 7, "request_id": "gift-req-1"}).encode(),
    )
    dg1 = json.loads(b_g1)
    assert st_g1 == 200 and dg1["ok"] is True
    assert dg1["notification_delivered"] is True
    assert dg1["subscription"]["active"] is True and dg1["subscription"]["source"] == "gift"
    assert dg1["subscription"]["days_left"] == 7

    # Locked BN gift template + protected notification!
    assert len(bot.sent_messages) == 1
    gmsg = bot.sent_messages[0]
    assert gmsg["chat_id"] == u_free_bn
    assert "🎁 <b>Premium Gift পেয়েছো!</b>" in gmsg["text"]
    assert "<b>7 দিনের</b> Premium gift দেওয়া হয়েছে" in gmsg["text"]
    assert "এখন সব Premium feature ব্যবহার করতে পারবে।" in gmsg["text"]
    assert is_protected_notification_message(u_free_bn, gmsg["message_id"]) is True

    # Bot buttons immediately unmarked (full main_menu, zero 🔒!)
    upd_m = FakeUpdate(user_id=u_free_bn, username="free_bn", text="/menu")
    await start_handlers.menu_command(upd_m, ctx)
    sess_m = await db.get_user_session(u_free_bn)
    assert sess_m["screen"] == "main_menu"
    assert not any("🔒" in b for row in sess_m["keyboard_rows"] for b in row)

    # Income completely unchanged (0.00 USDT)!
    _, _, _, b_ov, _ = await router.handle("GET", "/api/webapp/admin/overview", "", owner_hdr, b"")
    assert json.loads(b_ov)["stats"]["total_revenue_usdt"] == "0.00"

    # 5. Double submit with same request_id -> grants ONCE (idempotent replay, expiry unchanged!)
    exp_after_first = dg1["new_expires_at"]
    bot.sent_messages.clear()
    st_g1_dup, _, _, b_g1_dup, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/gift",
        "",
        admin_hdr,
        json.dumps({"user_id": u_free_bn, "days": 7, "request_id": "gift-req-1"}).encode(),
    )
    dg1_dup = json.loads(b_g1_dup)
    assert st_g1_dup == 200 and dg1_dup["idempotent_replay"] is True
    assert dg1_dup["new_expires_at"] == exp_after_first
    assert len(bot.sent_messages) == 0

    # 6. Gift 30 days to active EN user (10d left) -> extends by 30d (~40d left) + EN template!
    bot.sent_messages.clear()
    st_g2, _, _, b_g2, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/gift",
        "",
        owner_hdr,
        json.dumps({"user_id": u_active_en, "days": 30, "request_id": "gift-req-2"}).encode(),
    )
    dg2 = json.loads(b_g2)
    assert st_g2 == 200 and dg2["subscription"]["days_left"] == 40
    assert "🎁 <b>You received a Premium Gift!</b>" in bot.sent_messages[0]["text"]
    assert "<b>30 days</b> of Premium" in bot.sent_messages[0]["text"]
    assert "All Premium features are now unlocked for you." in bot.sent_messages[0]["text"]

    # 7. Gift 15 days to expired user -> restarts from now (15d left, not old past date!)
    st_g3, _, _, b_g3, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/gift",
        "",
        owner_hdr,
        json.dumps({"user_id": u_expired, "days": 15, "request_id": "gift-req-3"}).encode(),
    )
    assert st_g3 == 200 and json.loads(b_g3)["subscription"]["days_left"] == 15

    # 8. Blocked-bot user -> gift SUCCEEDS, notification_delivered=False, user marked blocked
    st_g4, _, _, b_g4, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/gift",
        "",
        owner_hdr,
        json.dumps({"user_id": u_blocked, "days": 7, "request_id": "gift-req-4"}).encode(),
    )
    dg4 = json.loads(b_g4)
    assert st_g4 == 200 and dg4["ok"] is True
    assert dg4["notification_delivered"] is False
    assert await sub_svc.is_user_premium(u_blocked, bypass_cache=True) is True
    assert (await db.get_user(u_blocked))["is_blocked"] is True

    # Audit log + premium_gift_log populated
    assert len(db.store.premium_gift_log) == 4
    assert any(a["action"] == "subscription_gift" and a["details"]["target_user_id"] == u_free_bn for a in db.store.audit_log)


# =====================================================================
# CHANGE 3 (4.5) — One Channel, One Account (Anti-Abuse)
# =====================================================================
@pytest.mark.asyncio
async def test_v206_change3_one_channel_one_account_race_cooldown_release_and_migration() -> None:
    db, bot, _, sub_svc, router, _ = await _make_env()
    owner_hdr = {"x-telegram-init-data": _make_init_data(OWNER_ID, username="owner_bme")}
    admin_hdr = {"x-telegram-init-data": _make_init_data(ADMIN_ID, username="bme_staff")}
    bot.channel_member_counts["cryptosignalsbd"] = 4200

    # 1. Same channel via 6 different formats/cases from 6 different accounts -> 1st succeeds, 5 rejected!
    variants = [
        "https://t.me/CryptoSignalsBD",
        "http://t.me/cryptosignalsbd/",
        "t.me/CRYPTOSIGNALSBD?start=ref1",
        "https://telegram.me/CryptoSignalsBD/123",
        "@CryptoSignalsBD",
        "cryptosignalsbd",
    ]
    app_id_first = ""
    for i, link_variant in enumerate(variants, start=1):
        uid = 830000 + i
        hdr = {"x-telegram-init-data": _make_init_data(uid, username=f"acct_{i}_user")}
        st, _, _, raw_b, _ = await router.handle(
            "POST",
            "/api/webapp/channel-admin/apply",
            "",
            hdr,
            json.dumps({"contact_username": f"@contact_{i}", "channel_link": link_variant}).encode(),
        )
        body = json.loads(raw_b)
        if i == 1:
            assert st == 200 and body["ok"] is True
            assert body["application"]["canonical_channel_key"] == "cryptosignalsbd"
            app_id_first = body["application"]["id"]
        else:
            assert st == 409 and body["error"] == "channel_already_used"
            # Privacy: MUST NOT leak first account's username or user_id!
            assert "acct_1_user" not in raw_b.decode("utf-8")
            assert "contact_1" not in raw_b.decode("utf-8")
            assert str(830001) not in raw_b.decode("utf-8")
            assert "One channel can be used by only one account" in body["message_en"]
            assert "এক channel দিয়ে শুধু একটি account-ই এই সুবিধা পেতে পারে" in body["message_bn"]

    assert len(db.store.channel_admin_applications) == 1

    # Private invite link rejected with clear BN+EN message
    hdr_priv = {"x-telegram-init-data": _make_init_data(830099, username="priv_u")}
    st_priv, _, _, b_priv, _ = await router.handle(
        "POST",
        "/api/webapp/channel-admin/apply",
        "",
        hdr_priv,
        json.dumps({"contact_username": "@priv_contact", "channel_link": "https://t.me/+AbCdEf12345"}).encode(),
    )
    assert st_priv == 400 and json.loads(b_priv)["error"] == "private_channel_link_not_supported"

    # 2. Two simultaneous submits for another channel -> EXACTLY ONE succeeds!
    bot.channel_member_counts["racechannel99"] = 5100
    h_r1 = {"x-telegram-init-data": _make_init_data(830101, username="racer_one")}
    h_r2 = {"x-telegram-init-data": _make_init_data(830102, username="racer_two")}
    r1, r2 = await asyncio.gather(
        router.handle(
            "POST",
            "/api/webapp/channel-admin/apply",
            "",
            h_r1,
            json.dumps({"contact_username": "@racer_one", "channel_link": "https://t.me/RaceChannel99"}).encode(),
        ),
        router.handle(
            "POST",
            "/api/webapp/channel-admin/apply",
            "",
            h_r2,
            json.dumps({"contact_username": "@racer_two", "channel_link": "@racechannel99"}).encode(),
        ),
    )
    codes = sorted([r1[0], r2[0]])
    assert codes == [200, 409]

    # 3. Rejected channel -> same account blocked during 24h cooldown, allowed AFTER 24h!
    await sub_svc.review_channel_admin_application(
        app_id_first, approve=False, actor_id=ADMIN_ID, actor_role="admin", note="Fix bio"
    )
    with pytest.raises(ValueError) as exc_cd:
        await sub_svc.submit_channel_admin_application(
            user_id=830001,
            username="acct_1_user",
            contact_username="@contact_1",
            channel_link="https://t.me/CryptoSignalsBD",
            now_utc=datetime.now(timezone.utc) + timedelta(hours=2),
        )
    assert exc_cd.value.code == "rejected_cooldown"

    # After 25h -> resubmission succeeds!
    resub = await sub_svc.submit_channel_admin_application(
        user_id=830001,
        username="acct_1_user",
        contact_username="@contact_1",
        channel_link="https://t.me/CryptoSignalsBD",
        now_utc=datetime.now(timezone.utc) + timedelta(hours=25),
    )
    assert resub["status"] == "pending"

    # 4. Approve resubmitted app -> standalone release (owner-only) frees channel key even without cancel!
    await sub_svc.review_channel_admin_application(
        resub["id"], approve=True, actor_id=OWNER_ID, actor_role="owner"
    )

    # Another account still blocked while approved & not released
    with pytest.raises(ValueError) as exc_locked:
        await sub_svc.submit_channel_admin_application(
            user_id=830055,
            username="other_u",
            contact_username="@other_u",
            channel_link="@CryptoSignalsBD",
        )
    assert exc_locked.value.code == "channel_already_used"

    # Admin (non-owner) CANNOT release channel -> 403!
    st_adm_rel, _, _, b_adm_rel, _ = await router.handle(
        "POST",
        "/api/webapp/admin/applications/release",
        "",
        admin_hdr,
        json.dumps({"application_id": resub["id"]}).encode(),
    )
    assert st_adm_rel == 403 and json.loads(b_adm_rel)["error"] == "owner_only_release"

    # Owner releases channel -> key is freed, audit logged, new account CAN submit!
    st_own_rel, _, _, _, _ = await router.handle(
        "POST",
        "/api/webapp/admin/applications/release",
        "",
        owner_hdr,
        json.dumps({"application_id": resub["id"], "reason": "Verified channel transfer"}).encode(),
    )
    assert st_own_rel == 200
    assert any(a["action"] == "channel_release" for a in db.store.audit_log)

    new_app = await sub_svc.submit_channel_admin_application(
        user_id=830055,
        username="other_u",
        contact_username="@other_u",
        channel_link="@CryptoSignalsBD",
    )
    assert new_app["status"] == "pending"

    # 5. Approval-time re-check: simulate legacy duplicate row for same key -> approving 2nd fails!
    dup_id = "00000000-0000-4000-8000-000000000999"
    db.store.channel_admin_applications[dup_id] = {
        "id": dup_id,
        "user_id": 830090,
        "username": "legacy_dup",
        "contact_username": "legacy_dup",
        "channel_link": "https://t.me/CryptoSignalsBD",
        "canonical_channel_key": "cryptosignalsbd",
        "subs": 4200,
        "member_count_at_submit": 4200,
        "checked_at": NOW_REF,
        "status": "approved",
        "review_note": None,
        "reviewed_by": OWNER_ID,
        "reviewed_at": NOW_REF,
        "released_by": None,
        "released_at": None,
        "is_legacy_duplicate": True,
        "created_at": NOW_REF,
    }
    dups_found = await db.list_duplicate_channel_applications()
    assert len(dups_found) == 2  # Reported, never silently deleted!
    st_rev_dup, _, _, b_rev_dup, _ = await router.handle(
        "POST",
        "/api/webapp/admin/applications/review",
        "",
        owner_hdr,
        json.dumps({"application_id": new_app["id"], "approve": True}).encode(),
    )
    assert st_rev_dup == 400 and json.loads(b_rev_dup)["error"] == "channel_already_approved_other"


# =====================================================================
# CHANGE 4 (5.4) — Channel Limit 3,000 + Live Verification + Clear Error
# =====================================================================
@pytest.mark.asyncio
async def test_v206_change4_channel_limit_3000_live_count_and_no_5000_left() -> None:
    assert MIN_CHANNEL_ADMIN_SUBS == 3000
    db, bot, _, _, router, _ = await _make_env()

    bot.channel_member_counts["under_limit"] = 2999
    bot.channel_member_counts["exact_3000"] = 3000
    bot.channel_member_counts["mid_4500"] = 4500
    bot.channel_member_counts["api_down_ch"] = NetworkError("Telegram timeout")
    # 'nonexistent_ch' omitted -> FakeBot raises BadRequest("Chat not found")

    # 1. 2,999 members -> rejected with current=2,999, needed=1, exact BN+EN wording, NO row created!
    h1 = {"x-telegram-init-data": _make_init_data(840001, username="u_2999")}
    st1, _, _, b1, _ = await router.handle(
        "POST",
        "/api/webapp/channel-admin/apply",
        "",
        h1,
        json.dumps({"contact_username": "@u_2999", "channel_link": "@under_limit"}).encode(),
    )
    d1 = json.loads(b1)
    assert st1 == 400 and d1["error"] == "insufficient_members"
    assert d1["current"] == 2999 and d1["required"] == 3000 and d1["needed"] == 1
    assert "2,999" in d1["message_en"] and "3,000" in d1["message_en"] and "1 more members" in d1["message_en"]
    assert "2,999" in d1["message_bn"] and "3,000" in d1["message_bn"] and "1 member লাগবে" in d1["message_bn"]
    assert len(db.store.channel_admin_applications) == 0

    # No cooldown punishment for growing channel: crosses 3,000 -> immediately accepted!
    bot.channel_member_counts["under_limit"] = 3000
    st1_ok, _, _, b1_ok, _ = await router.handle(
        "POST",
        "/api/webapp/channel-admin/apply",
        "",
        h1,
        json.dumps({"contact_username": "@u_2999", "channel_link": "@under_limit"}).encode(),
    )
    assert st1_ok == 200 and json.loads(b1_ok)["application"]["member_count_at_submit"] == 3000

    # 2. Exactly 3,000 -> accepted (boundary inclusive)
    h2 = {"x-telegram-init-data": _make_init_data(840002, username="u_3000")}
    st2, _, _, b2, _ = await router.handle(
        "POST",
        "/api/webapp/channel-admin/apply",
        "",
        h2,
        json.dumps({"contact_username": "@u_3000", "channel_link": "https://t.me/exact_3000"}).encode(),
    )
    assert st2 == 200 and json.loads(b2)["application"]["subs"] == 3000

    # 3. 4,500 (below old 5,000, above new 3,000) -> accepted!
    h3 = {"x-telegram-init-data": _make_init_data(840003, username="u_4500")}
    st3, _, _, b3, _ = await router.handle(
        "POST",
        "/api/webapp/channel-admin/apply",
        "",
        h3,
        json.dumps({"contact_username": "@u_4500", "channel_link": "https://t.me/mid_4500"}).encode(),
    )
    assert st3 == 200 and json.loads(b3)["application"]["subs"] == 4500

    # 4. Nonexistent channel -> honest not-found message, no invented count, no row
    h4 = {"x-telegram-init-data": _make_init_data(840004, username="u_ghost")}
    st4, _, _, b4, _ = await router.handle(
        "POST",
        "/api/webapp/channel-admin/apply",
        "",
        h4,
        json.dumps({"contact_username": "@u_ghost", "channel_link": "https://t.me/nonexistent_ch"}).encode(),
    )
    d4 = json.loads(b4)
    assert st4 == 400 and d4["error"] == "channel_not_found"
    assert "channel পাওয়া যায়নি" in d4["message_bn"]

    # 5. Simulated Telegram API failure -> try-again message, no row
    h5 = {"x-telegram-init-data": _make_init_data(840005, username="u_err")}
    st5, _, _, b5, _ = await router.handle(
        "POST",
        "/api/webapp/channel-admin/apply",
        "",
        h5,
        json.dumps({"contact_username": "@u_err", "channel_link": "https://t.me/api_down_ch"}).encode(),
    )
    d5 = json.loads(b5)
    assert st5 == 400 and d5["error"] == "telegram_check_failed"
    assert "try again" in d5["message_en"].lower() and "আবার চেষ্টা" in d5["message_bn"]
    assert len(db.store.channel_admin_applications) == 3

    # 6. Zero "5,000" / "৫,০০০" remains in channel-application UI text (HTML & i18n)
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert "5,000" not in html and "৫,০০০" not in html
    assert "3,000+" in html and "৩,০০০+" in html
    i18n_src = (REPO_ROOT / "bot" / "i18n.py").read_text(encoding="utf-8")
    assert "5,000+ Channel Admin" not in i18n_src
    assert "5,000+ Telegram channel" not in i18n_src
    assert "৫,০০০+ চ্যানেল অ্যাডমিন" not in i18n_src
    assert "3,000+ Channel Admin" in i18n_src
    assert "৩,০০০+ চ্যানেল অ্যাডমিন" in i18n_src


# =====================================================================
# CHANGE 5 (6.3) — Contact Telegram Username Required & Admin-Only
# =====================================================================
@pytest.mark.asyncio
async def test_v206_change5_contact_username_required_validated_normalized_and_admin_only() -> None:
    db, bot, _, _, router, _ = await _make_env()
    bot.channel_member_counts["contacttestch"] = 3500
    owner_hdr = {"x-telegram-init-data": _make_init_data(OWNER_ID, username="owner_bme")}
    applicant_hdr = {"x-telegram-init-data": _make_init_data(850001, username="own_acct_name")}
    other_pub_hdr = {"x-telegram-init-data": _make_init_data(850002, username="stranger_u")}

    # 1. Submit WITHOUT contact username (even though tg_auth has a username!) -> blocked server-side!
    st_miss, _, _, b_miss, _ = await router.handle(
        "POST",
        "/api/webapp/channel-admin/apply",
        "",
        applicant_hdr,
        json.dumps({"channel_link": "https://t.me/ContactTestCh"}).encode(),
    )
    assert st_miss == 400 and json.loads(b_miss)["error"] == "contact_username_required"
    assert len(db.store.channel_admin_applications) == 0

    # 2. Invalid formats (@ab, has space, starts with digit, 40 chars) -> all rejected!
    for idx_b, bad_contact in enumerate(("@ab", "has space", "9starts_digit", "a" * 40, "@12345", "bad-dash"), start=1):
        h_inv = {"x-telegram-init-data": _make_init_data(850100 + idx_b, username=f"inv_u_{idx_b}")}
        st_inv, _, _, b_inv, _ = await router.handle(
            "POST",
            "/api/webapp/channel-admin/apply",
            "",
            h_inv,
            json.dumps({"contact_username": bad_contact, "channel_link": "https://t.me/ContactTestCh"}).encode(),
        )
        assert st_inv == 400 and json.loads(b_inv)["error"] == "invalid_contact_username"

    # 3. "@Name", "name", "NAME" all normalize to lowercase without @
    assert normalize_contact_username("@AdminContact") == "admincontact"
    assert normalize_contact_username("admincontact") == "admincontact"
    assert normalize_contact_username("ADMINCONTACT") == "admincontact"

    # Submit valid application with mixed-case "@ChannelBoss"
    st_ok, _, _, _, _ = await router.handle(
        "POST",
        "/api/webapp/channel-admin/apply",
        "",
        applicant_hdr,
        json.dumps({"contact_username": "@ChannelBoss", "channel_link": "https://t.me/ContactTestCh"}).encode(),
    )
    assert st_ok == 200

    # 4. Admin sees stored lowercase contact_username ('channelboss') + applicant username separately
    st_apps, _, _, b_apps, _ = await router.handle("GET", "/api/webapp/admin/applications", "", owner_hdr, b"")
    apps_data = json.loads(b_apps)["applications"]
    assert st_apps == 200 and len(apps_data) == 1
    assert apps_data[0]["contact_username"] == "channelboss"
    assert apps_data[0]["username"] == "own_acct_name"
    assert apps_data[0]["canonical_channel_key"] == "contacttestch"

    # 5. Normal user NEVER sees another applicant's contact_username anywhere!
    st_auth, _, _, b_auth, _ = await router.handle("POST", "/api/webapp/auth", "", other_pub_hdr, b"{}")
    assert st_auth == 200
    assert "channelboss" not in b_auth.decode("utf-8").lower()
    st_adm_deny, _, _, b_deny, _ = await router.handle("GET", "/api/webapp/admin/applications", "", other_pub_hdr, b"")
    assert st_adm_deny == 403 and "channelboss" not in b_deny.decode("utf-8").lower()

    # 6. HTML helper text & tappable contact link present in BN & EN
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert "Admins will contact you at this username." in html
    assert "Admin-রা এই username-এ যোগাযোগ করবে।" in html
    assert 'class="ch-contact-link" href="https://t.me/' in html
    assert BOT_VERSION == "2.1.4"
    sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 2.1.0" in sql[:400]
    assert "uq_channel_apps_canonical_active" in sql
    assert "public.premium_gift_log" in sql
    assert "'min_channel_subs', '{\"value\": 3000}'" in sql
