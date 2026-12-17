"""v2.0.7 Acceptance Tests: Unlimited Membership Cancel + WebApp Cache Architecture."""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from telegram.error import Forbidden

from bot.cache import BotCache
from bot.config import BOT_VERSION
from bot.health import HealthServer, HealthState
from bot.services.subscription import (
    PaymentVerifyService,
    SubscriptionService,
    build_webapp_inline_markup,
    render_subscription_cancel_notification_message,
    versioned_webapp_url,
)
from bot.webapp import WebAppRouter
from tests.conftest import FakeBot, InMemoryDatabase

REPO_ROOT = Path(__file__).resolve().parent.parent
BOT_TOKEN = "999111222:V207_UNLIMITED_CANCEL_CACHE_TEST"
OWNER_ID = 960001
ADMIN_ID = 960002
USER_BN = 960010
USER_EN = 960011
USER_BLOCKED = 960012
USER_OTHER = 960013


def _make_init(uid: int, username: str = "", first_name: str = "User", lang: str = "en") -> str:
    pairs = {
        "auth_date": str(int(datetime.now(timezone.utc).timestamp())),
        "query_id": f"Q-{uid}",
        "user": json.dumps(
            {
                "id": uid,
                "username": username,
                "first_name": first_name,
                "language_code": lang,
            },
            separators=(",", ":"),
        ),
    }
    dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    sec = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(sec, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(pairs)


async def _setup_env(*, webapp_url: str = "https://bme.example.com/webapp"):
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner_bme", first_name="Owner", last_name="One")
    await db.upsert_user(ADMIN_ID, "admin_bme", first_name="Admin", last_name="Two")
    await db.add_admin(OWNER_ID, ADMIN_ID, "admin_bme")

    await db.upsert_user(USER_BN, "bn_channel_owner", first_name="Rahim", last_name="Islam")
    await db.set_user_language(USER_BN, "bn")
    await db.upsert_user(USER_EN, "en_channel_owner", first_name="Alice", last_name="Smith")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BLOCKED, "blocked_unlim", first_name="Blocked", last_name="User")
    await db.set_user_language(USER_BLOCKED, "en")
    await db.upsert_user(USER_OTHER, "next_applicant", first_name="Next", last_name="Owner")
    await db.set_user_language(USER_OTHER, "en")

    bot = FakeBot()
    bot.channel_member_counts["bd_alpha_club"] = 4500
    bot.channel_member_counts["global_bnb_news"] = 6200
    bot.channel_member_counts["blocked_ch_vip"] = 5100

    cache = BotCache()
    sub_svc = SubscriptionService(
        db=db,
        premium_enabled=True,
        webapp_url=webapp_url,
        bot=bot,
        owner_telegram_id=OWNER_ID,
        cache=cache,
    )
    await sub_svc.update_settings(
        {
            "monthly_fee_usdt": "10",
            "payment_wallet": "0x1111111111111111111111111111111111111111",
        },
        actor_id=OWNER_ID,
        actor_role="owner",
    )
    verifier = PaymentVerifyService(db=db, subscription_service=sub_svc)
    router = WebAppRouter(
        db=db,
        bot_token=BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        subscription_service=sub_svc,
        payment_verifier=verifier,
    )
    return db, bot, cache, sub_svc, router


# =============================================================================
# PART 1: UNLIMITED MEMBERSHIP CANCEL (Owner & Admin)
# =============================================================================


@pytest.mark.asyncio
async def test_unlimited_cancel_requires_confirmation_and_enforces_rbac():
    db, bot, _, sub_svc, router = await _setup_env()
    await sub_svc.grant_subscription(
        USER_BN, unlimited=True, actor_id=OWNER_ID, actor_role="owner", source="owner"
    )
    await sub_svc.grant_subscription(
        OWNER_ID, unlimited=True, actor_id=OWNER_ID, actor_role="owner", source="owner"
    )

    owner_hdr = {"x-telegram-init-data": _make_init(OWNER_ID, "owner_bme")}
    admin_hdr = {"x-telegram-init-data": _make_init(ADMIN_ID, "admin_bme")}
    public_hdr = {"x-telegram-init-data": _make_init(USER_OTHER, "next_applicant")}

    # 1. Public user -> 403 Forbidden
    st_pub, _, _, b_pub, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/cancel",
        "",
        public_hdr,
        json.dumps({"user_id": USER_BN, "confirmed": True}).encode(),
    )
    assert st_pub == 403 and json.loads(b_pub)["error"] == "admin_required"

    # 2. Appointed admin CANNOT cancel owner's subscription -> 403
    st_own_prot, _, _, b_own_prot, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/cancel",
        "",
        admin_hdr,
        json.dumps({"user_id": OWNER_ID, "confirmed": True}).encode(),
    )
    assert st_own_prot == 403 and json.loads(b_own_prot)["error"] == "cannot_cancel_owner"

    # 3. Unconfirmed cancel on unlimited user -> 400 confirmation_required (membership untouched!)
    st_unconf, _, _, b_unconf, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/cancel",
        "",
        owner_hdr,
        json.dumps({"user_id": USER_BN}).encode(),
    )
    d_unconf = json.loads(b_unconf)
    assert st_unconf == 400
    assert d_unconf["error"] == "confirmation_required"
    assert d_unconf["message_en"] and d_unconf["message_bn"]
    assert await sub_svc.is_user_premium(USER_BN, bypass_cache=True) is True
    assert len(bot.sent_messages) == 0


@pytest.mark.asyncio
async def test_unlimited_cancel_full_flow_bn_en_channel_freed_zero_access_and_audit():
    db, bot, cache, sub_svc, router = await _setup_env()
    owner_hdr = {"x-telegram-init-data": _make_init(OWNER_ID, "owner_bme")}
    admin_hdr = {"x-telegram-init-data": _make_init(ADMIN_ID, "admin_bme")}
    bn_user_hdr = {"x-telegram-init-data": _make_init(USER_BN, "bn_channel_owner", lang="bn")}

    # Apply + approve channel for BN user -> active Unlimited!
    app_bn = await sub_svc.submit_channel_admin_application(
        user_id=USER_BN,
        username="bn_channel_owner",
        contact_username="@bn_channel_owner",
        channel_link="https://t.me/BD_Alpha_Club",
    )
    await sub_svc.review_channel_admin_application(
        app_bn["id"], approve=True, actor_id=OWNER_ID, actor_role="owner"
    )
    assert await sub_svc.is_user_premium(USER_BN) is True
    assert await sub_svc.has_feature_access(USER_BN, "spot_tournament") is True
    assert await sub_svc.has_notification_access(
        USER_BN, "binance_internal", kind="new_event", event_type="spot_tournament"
    ) is True

    # Apply + approve channel for EN user -> active Unlimited!
    app_en = await sub_svc.submit_channel_admin_application(
        user_id=USER_EN,
        username="en_channel_owner",
        contact_username="@en_channel_owner",
        channel_link="@Global_BNB_News",
    )
    await sub_svc.review_channel_admin_application(
        app_en["id"], approve=True, actor_id=OWNER_ID, actor_role="owner"
    )
    bot.sent_messages.clear()

    # Confirm same channel is currently blocked for another account
    with pytest.raises(ValueError) as exc_before:
        await sub_svc.submit_channel_admin_application(
            user_id=USER_OTHER,
            username="next_applicant",
            contact_username="@next_applicant",
            channel_link="https://t.me/bd_alpha_club",
        )
    assert exc_before.value.code == "channel_already_used"

    # 1. Owner cancels BN user's Unlimited with confirmation + reason
    st_c1, _, _, b_c1, hdr_c1 = await router.handle(
        "POST",
        "/api/webapp/admin/users/cancel",
        "",
        owner_hdr,
        json.dumps({"user_id": USER_BN, "confirmed": True, "reason": "Channel dropped below requirements"}).encode(),
    )
    assert st_c1 == 200
    assert "no-store" in hdr_c1["Cache-Control"].lower()
    d_c1 = json.loads(b_c1)
    assert d_c1["ok"] is True
    assert d_c1["was_unlimited"] is True
    assert d_c1["already_inactive"] is False
    assert d_c1["released_channels"] == ["bd_alpha_club"]
    assert d_c1["notification_delivered"] is True
    assert d_c1["subscription"]["active"] is False
    assert d_c1["subscription"]["unlimited"] is False
    assert d_c1["subscription"]["status"] == "cancelled"

    # Verify Bengali transactional notification was sent with reason, released channel, and versioned WebApp button
    bn_msgs = [m for m in bot.sent_messages if m["chat_id"] == USER_BN]
    assert len(bn_msgs) == 1
    assert "আনলিমিটেড প্রিমিয়াম মেম্বারশিপ বাতিল করা হয়েছে" in bn_msgs[0]["text"]
    assert "Channel dropped below requirements" in bn_msgs[0]["text"]
    assert "@bd_alpha_club" in bn_msgs[0]["text"]
    markup_bn = bn_msgs[0]["reply_markup"]
    assert markup_bn is not None
    btn_url_bn = markup_bn.inline_keyboard[0][0].web_app.url
    assert btn_url_bn == "https://bme.example.com/webapp"

    # Verify audit log recorded complete details
    cancel_audits = [a for a in db.store.audit_log if a["action"] == "subscription_cancel_unlimited"]
    assert len(cancel_audits) == 1
    det = cancel_audits[0]["details"]
    assert det["target_user_id"] == USER_BN
    assert det["was_unlimited"] is True
    assert det["previous_source"] == "channel"
    assert det["released_channels"] == ["bd_alpha_club"]
    assert det["reason"] == "Channel dropped below requirements"
    assert det["notification_delivered"] is True

    # Verify ZERO access remains everywhere (even without bypass_cache — instant invalidation!)
    assert await sub_svc.is_user_premium(USER_BN) is False
    for fkey in ("spot_tournament", "web3_defi", "web3_booster", "alpha_points", "calculators"):
        assert await sub_svc.has_feature_access(USER_BN, fkey) is False
    assert await sub_svc.has_notification_access(
        USER_BN, "binance_internal", kind="new_event", event_type="spot_tournament"
    ) is False
    assert await sub_svc.has_notification_access(
        USER_BN, "binance_internal", kind="leaderboard", event_type="spot_tournament"
    ) is False
    non_prem_ids = {int(u["id"]) for u in await db.list_non_premium_broadcast_targets()}
    assert USER_BN in non_prem_ids

    # Verify WebApp /api/webapp/auth for cancelled user shows cancelled + NO stale approved channel banner
    st_auth, _, _, b_auth, _ = await router.handle("POST", "/api/webapp/auth", "", bn_user_hdr, b"{}")
    assert st_auth == 200
    d_auth = json.loads(b_auth)
    assert d_auth["subscription"]["active"] is False
    assert d_auth["subscription"]["unlimited"] is False
    assert d_auth["subscription"]["status"] == "cancelled"
    assert d_auth["channel_application"] is None

    # Verify Admin Dashboard & Users list reflect updated counts & row immediately
    st_ov, _, _, b_ov, _ = await router.handle("GET", "/api/webapp/admin/overview", "", owner_hdr, b"")
    d_ov = json.loads(b_ov)
    assert d_ov["stats"]["unlimited_count"] == 1  # only USER_EN remains unlimited
    assert d_ov["stats"]["active_count"] == 1

    st_u, _, _, b_u, _ = await router.handle("GET", "/api/webapp/admin/users", "", owner_hdr, b"")
    d_u = json.loads(b_u)
    bn_row = next(x for x in d_u["users"] if x["user_id"] == USER_BN)
    assert bn_row["active"] is False and bn_row["unlimited"] is False and bn_row["status"] == "cancelled"

    # Cancelled user can now be gifted timed Premium days again (no longer rejected as unlimited!)
    gift_res = await sub_svc.gift_premium_days(
        USER_BN, 7, actor_id=OWNER_ID, actor_role="owner", request_id="gift-after-cancel-1"
    )
    assert gift_res["ok"] is True and gift_res["days"] == 7

    # Channel is FREED -> same channel can apply again later (both same or different account)!
    reapplied = await sub_svc.submit_channel_admin_application(
        user_id=USER_OTHER,
        username="next_applicant",
        contact_username="@next_applicant",
        channel_link="https://t.me/BD_Alpha_Club",
    )
    assert reapplied["status"] == "pending"
    assert reapplied["canonical_channel_key"] == "bd_alpha_club"

    # 2. Appointed ADMIN (non-owner) cancels EN user's Unlimited with confirmation
    st_c2, _, _, b_c2, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/cancel",
        "",
        admin_hdr,
        json.dumps({"user_id": USER_EN, "confirmed": True}).encode(),
    )
    assert st_c2 == 200
    d_c2 = json.loads(b_c2)
    assert d_c2["ok"] is True and d_c2["was_unlimited"] is True
    assert d_c2["released_channels"] == ["global_bnb_news"]
    assert d_c2["notification_delivered"] is True

    # Verify English transactional DM sent to USER_EN
    en_msgs = [m for m in bot.sent_messages if m["chat_id"] == USER_EN]
    assert len(en_msgs) == 1
    assert "Unlimited Premium Membership Cancelled" in en_msgs[0]["text"]
    assert "@global_bnb_news" in en_msgs[0]["text"]

    # Same user (USER_EN) can re-apply with their own freed channel immediately!
    reapplied_self = await sub_svc.submit_channel_admin_application(
        user_id=USER_EN,
        username="en_channel_owner",
        contact_username="@en_channel_owner",
        channel_link="@Global_BNB_News",
    )
    assert reapplied_self["status"] == "pending"

    # 3. Repeat cancel on already-cancelled USER_EN -> idempotent, zero duplicate DM!
    msg_cnt_before = len(bot.sent_messages)
    st_dup, _, _, b_dup, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/cancel",
        "",
        owner_hdr,
        json.dumps({"user_id": USER_EN, "confirmed": True}).encode(),
    )
    assert st_dup == 200
    d_dup = json.loads(b_dup)
    assert d_dup["ok"] is True and d_dup["already_inactive"] is True
    assert len(bot.sent_messages) == msg_cnt_before


@pytest.mark.asyncio
async def test_unlimited_cancel_blocked_user_never_rolls_back():
    db, bot, _, sub_svc, router = await _setup_env()
    app_blk = await sub_svc.submit_channel_admin_application(
        user_id=USER_BLOCKED,
        username="blocked_unlim",
        contact_username="@blocked_unlim",
        channel_link="https://t.me/blocked_ch_vip",
    )
    await sub_svc.review_channel_admin_application(
        app_blk["id"], approve=True, actor_id=OWNER_ID, actor_role="owner"
    )
    bot.blocked_user_ids.add(USER_BLOCKED)

    owner_hdr = {"x-telegram-init-data": _make_init(OWNER_ID, "owner_bme")}
    st, _, _, body, _ = await router.handle(
        "POST",
        "/api/webapp/admin/users/cancel",
        "",
        owner_hdr,
        json.dumps({"user_id": USER_BLOCKED, "confirmed": True}).encode(),
    )
    assert st == 200
    data = json.loads(body)
    assert data["ok"] is True
    assert data["was_unlimited"] is True
    assert data["notification_delivered"] is False
    assert data["released_channels"] == ["blocked_ch_vip"]
    # Cancellation & channel release persisted despite 403 Forbidden
    assert await sub_svc.is_user_premium(USER_BLOCKED, bypass_cache=True) is False
    assert (await db.get_user(USER_BLOCKED))["is_blocked"] is True
    assert await db.get_active_channel_application_by_key("blocked_ch_vip") is None


# =============================================================================
# PART 2: WEBAPP CACHE ARCHITECTURE (Static Long Cache, Safe API Cache,
#         Strict No-Cache Auth/Payment/Admin, Instant Invalidation, Gzip)
# =============================================================================


@pytest.mark.asyncio
async def test_webapp_static_long_cache_version_busting_etag_304_and_gzip():
    db, bot, _, sub_svc, router = await _setup_env()
    srv = HealthServer(HealthState(db=db), host="127.0.0.1", port=0, webapp_router=router)
    port = await srv.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as client:
            # 1. Version-busted static asset -> 1-year immutable cache + ETag + 304 Not Modified
            r_v = await client.get(f"/webapp/bme_logo.png?v={BOT_VERSION}")
            assert r_v.status_code == 200
            assert r_v.content[:4] == b"\x89PNG"
            cc_v = r_v.headers.get("cache-control", "").lower()
            assert "public" in cc_v and "max-age=31536000" in cc_v and "immutable" in cc_v
            etag_logo = r_v.headers.get("etag")
            assert etag_logo

            r_v_304 = await client.get(
                f"/webapp/bme_logo.png?v={BOT_VERSION}",
                headers={"If-None-Match": etag_logo},
            )
            assert r_v_304.status_code == 304
            assert r_v_304.content == b""

            # 2. Unversioned static asset -> moderate public cache (24h) + ETag + 304
            r_u = await client.get("/webapp/bme_logo.png")
            assert r_u.status_code == 200
            cc_u = r_u.headers.get("cache-control", "").lower()
            assert "public" in cc_u and "max-age=86400" in cc_u and "immutable" not in cc_u

            # 3. HTML shell -> version-busted logo links + preload + no-cache/must-revalidate + ETag + 304 + gzip
            r_html = await client.get("/webapp", headers={"Accept-Encoding": "gzip"})
            assert r_html.status_code == 200
            assert r_html.headers.get("content-encoding") == "gzip"
            assert "accept-encoding" in r_html.headers.get("vary", "").lower()
            cc_h = r_html.headers.get("cache-control", "").lower()
            assert "no-cache" in cc_h and "must-revalidate" in cc_h
            etag_html = r_html.headers.get("etag")
            assert etag_html and BOT_VERSION in etag_html
            html_txt = r_html.text
            assert f'href="/webapp/bme_logo.png?v={BOT_VERSION}"' in html_txt
            assert f'src="/webapp/bme_logo.png?v={BOT_VERSION}"' in html_txt
            assert 'src="/webapp/bme_logo.png"' not in html_txt

            # Confirm gzip compression actually shrinks HTML drastically on the wire (>3x)
            _, _, _, raw_b, _ = await router.handle("GET", "/webapp", "", {}, b"")
            _, _, _, gz_b, gz_hdrs = await router.handle("GET", "/webapp", "", {"accept-encoding": "gzip"}, b"")
            assert gz_hdrs.get("Content-Encoding") == "gzip"
            assert len(gz_b) < len(raw_b) / 3
            assert gzip.decompress(gz_b) == raw_b

            # 304 Not Modified on matching ETag
            r_h_304 = await client.get("/webapp", headers={"If-None-Match": etag_html})
            assert r_h_304.status_code == 304
            assert r_h_304.content == b""

            # 4. Version-busting URL helper + inline WebApp button markup
            ver_url = versioned_webapp_url("https://bme.example.com/webapp")
            assert ver_url == f"https://bme.example.com/webapp?v={BOT_VERSION}"
            ver_url_qs = versioned_webapp_url("https://bme.example.com/webapp?tab=plans")
            assert f"v={BOT_VERSION}" in ver_url_qs and "tab=plans" in ver_url_qs
            mk = build_webapp_inline_markup("Open", ver_url)
            assert mk is not None and f"v={BOT_VERSION}" in mk.inline_keyboard[0][0].web_app.url
    finally:
        await srv.stop()


@pytest.mark.asyncio
async def test_webapp_safe_api_short_cache_and_instant_invalidation_on_toggle_and_settings():
    db, bot, _, sub_svc, router = await _setup_env()
    owner_hdr = {"x-telegram-init-data": _make_init(OWNER_ID, "owner_bme")}
    user_hdr = {"x-telegram-init-data": _make_init(USER_EN, "en_channel_owner")}

    # Spy on DB feature-flag queries to confirm server-side short cache avoids redundant reads
    flag_calls = 0
    orig_get_flags = db.get_all_feature_flags

    async def _counted_flags():
        nonlocal flag_calls
        flag_calls += 1
        return await orig_get_flags()

    db.get_all_feature_flags = _counted_flags  # type: ignore[method-assign]

    # 1. First GET /api/webapp/checkout-features -> 200 OK with private short cache + ETag
    st1, _, _, b1, h1 = await router.handle("GET", "/api/webapp/checkout-features", "", user_hdr, b"")
    assert st1 == 200
    cc1 = h1["Cache-Control"].lower()
    assert "private" in cc1 and "max-age=15" in cc1 and "must-revalidate" in cc1
    assert "x-telegram-init-data" in h1.get("Vary", "").lower()
    etag1 = h1["ETag"]
    d1 = json.loads(b1)
    assert any(f["key"] == "spot_tournament" for f in d1["checkout_features"])
    calls_after_first = flag_calls

    # 2. Second call hits server cache (0 extra DB queries) AND returns 304 when ETag matches!
    st_hit, _, _, _, h_hit = await router.handle("GET", "/api/webapp/checkout-features", "", user_hdr, b"")
    assert st_hit == 200 and h_hit["ETag"] == etag1
    assert flag_calls == calls_after_first

    st_304, _, _, b_304, _ = await router.handle(
        "GET", "/api/webapp/checkout-features", "", {**user_hdr, "if-none-match": etag1}, b""
    )
    assert st_304 == 304 and b_304 == b""
    assert flag_calls == calls_after_first

    # 3. Admin toggles spot_tournament -> Free => INSTANT invalidation!
    #    Old ETag MUST return 200 (NOT 304) with a NEW ETag and spot_tournament removed!
    st_tog, _, _, b_tog, _ = await router.handle(
        "POST",
        "/api/webapp/admin/features/toggle",
        "",
        owner_hdr,
        json.dumps({"feature": "spot_tournament", "is_free": True, "confirmed": True}).encode(),
    )
    assert st_tog == 200
    assert json.loads(b_tog)["changed"] is True

    st2, _, _, b2, h2 = await router.handle(
        "GET", "/api/webapp/checkout-features", "", {**user_hdr, "if-none-match": etag1}, b""
    )
    assert st2 == 200
    assert h2["ETag"] != etag1
    d2 = json.loads(b2)
    assert not any(f["key"] == "spot_tournament" for f in d2["checkout_features"])
    assert d2["cache_epoch"] > d1["cache_epoch"]

    # 4. Safe /api/webapp/public-catalog short cache + instant invalidation on Settings & Custom Plan changes!
    st_cat1, _, _, b_cat1, h_cat1 = await router.handle("GET", "/api/webapp/public-catalog", "", user_hdr, b"")
    assert st_cat1 == 200
    d_cat1 = json.loads(b_cat1)
    assert d_cat1["public_config"]["monthly_fee_usdt"] == "10"
    etag_cat1 = h_cat1["ETag"]

    # Repeat catalog with ETag -> 304
    st_cat_304, _, _, _, _ = await router.handle(
        "GET", "/api/webapp/public-catalog", "", {**user_hdr, "if-none-match": etag_cat1}, b""
    )
    assert st_cat_304 == 304

    # Owner updates monthly fee -> 15 USDT => instant catalog invalidation!
    st_set, _, _, _, _ = await router.handle(
        "POST",
        "/api/webapp/admin/settings",
        "",
        owner_hdr,
        json.dumps({"monthly_fee_usdt": "15"}).encode(),
    )
    assert st_set == 200

    st_cat2, _, _, b_cat2, h_cat2 = await router.handle(
        "GET", "/api/webapp/public-catalog", "", {**user_hdr, "if-none-match": etag_cat1}, b""
    )
    assert st_cat2 == 200
    assert h_cat2["ETag"] != etag_cat1
    assert json.loads(b_cat2)["public_config"]["monthly_fee_usdt"] == "15"

    # Owner creates custom plan => instant catalog invalidation!
    st_cp, _, _, b_cp, _ = await router.handle(
        "POST",
        "/api/webapp/admin/plans/create",
        "",
        owner_hdr,
        json.dumps({"name": "2 Months VIP", "months": 2, "price_usdt": "25"}).encode(),
    )
    assert st_cp == 200
    st_cat3, _, _, b_cat3, h_cat3 = await router.handle(
        "GET", "/api/webapp/public-catalog", "", {**user_hdr, "if-none-match": h_cat2["ETag"]}, b""
    )
    assert st_cat3 == 200 and h_cat3["ETag"] != h_cat2["ETag"]
    assert any(p["name"] == "2 Months VIP" for p in json.loads(b_cat3)["custom_plans"])


@pytest.mark.asyncio
async def test_webapp_strict_no_cache_on_auth_payment_and_admin_endpoints():
    db, bot, _, sub_svc, router = await _setup_env()
    owner_hdr = {"x-telegram-init-data": _make_init(OWNER_ID, "owner_bme")}
    user_hdr = {"x-telegram-init-data": _make_init(USER_EN, "en_channel_owner")}

    sensitive_calls = [
        ("POST", "/api/webapp/auth", user_hdr, b"{}"),
        ("GET", "/api/me", user_hdr, b""),
        ("GET", "/api/webapp/status", user_hdr, b""),
        ("POST", "/api/webapp/quote", user_hdr, json.dumps({"months": 1}).encode()),
        ("POST", "/api/webapp/payment/verify", user_hdr, json.dumps({"sender_wallet": "bad", "tx_hash": "bad"}).encode()),
        ("GET", "/api/webapp/admin/overview", owner_hdr, b""),
        ("GET", "/api/webapp/admin/users", owner_hdr, b""),
        ("GET", "/api/webapp/admin/applications", owner_hdr, b""),
        ("GET", "/api/webapp/admin/features", owner_hdr, b""),
    ]
    for method, path, hdrs, body in sensitive_calls:
        _, _, _, _, resp_hdrs = await router.handle(method, path, "", hdrs, body)
        cc = resp_hdrs.get("Cache-Control", "").lower()
        assert "no-store" in cc and "no-cache" in cc, f"Expected no-store on {method} {path}, got {cc!r}"
        assert resp_hdrs.get("Pragma", "").lower() == "no-cache", f"Missing Pragma on {method} {path}"
        assert resp_hdrs.get("Expires") == "0", f"Missing Expires=0 on {method} {path}"
        assert "ETag" not in resp_hdrs, f"Unexpected ETag on sensitive endpoint {method} {path}"


def test_v207_version_schema_and_ui_artifacts():
    assert BOT_VERSION == "2.1.7"
    sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 2.1.0" in sql[:400]
    assert "cancelled_by" in sql and "cancelled_at" in sql and "cancel_reason" in sql
    assert "idx_channel_apps_user_active" in sql

    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert "BME WebApp v2.1.7" in html
    assert 'id="cancel-sub-sheet"' in html
    assert "openCancelSubSheet(" in html
    assert "confirmCancelSubSheet()" in html
    assert 'rel="preload" as="image"' in html
    assert "invalidateClientSafeCache()" in html

    # Verify BN & EN templates contain clear messaging
    bn_t = render_subscription_cancel_notification_message(
        was_unlimited=True, language="bn", reason="Test", released_channels=["my_chan"]
    )
    en_t = render_subscription_cancel_notification_message(
        was_unlimited=True, language="en", reason="Test", released_channels=["my_chan"]
    )
    assert "আনলিমিটেড" in bn_t and "@my_chan" in bn_t
    assert "Unlimited" in en_t and "@my_chan" in en_t


@pytest.mark.asyncio
async def test_v215_t15_webapp_cache_headers_auth_nonstale_wallet_privacy():
    """T15: WebApp static assets versioned/cacheable, API non-stale auth & zero owner wallet leak, browser restriction intact."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner_bme")
    await db.upsert_user(USER_EN, "u_en")
    await db.set_premium_setting("receiving_wallet_bsc", "0x1111222233334444555566667777888899990000")
    bot = FakeBot()
    cache = BotCache()
    sub = SubscriptionService(db=db, premium_enabled=True, bot=bot, owner_telegram_id=OWNER_ID, cache=cache)
    await sub.grant_subscription(USER_EN, days=15, actor_id=OWNER_ID, actor_role="owner")
    pv = PaymentVerifyService(db=db, subscription_service=sub, bsc_rpc_url="")
    router = WebAppRouter(
        db=db,
        bot_token=BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        subscription_service=sub,
        payment_verifier=pv,
    )

    # Static assets cacheable & v2.1.5 versioned
    st, reason, content_type, body_html, h_html = await router.handle("GET", "/webapp", "", {}, b"")
    assert st == 200 and reason == "OK" and "text/html" in content_type
    assert f"bme_logo.png?v={BOT_VERSION}".encode() in body_html
    assert "2.1.7" in (h_html.get("ETag") or "")

    # Browser restriction unchanged for non-Telegram requests
    user_hdr = {"x-telegram-init-data": _make_init(USER_EN, "u_en")}
    st_me, _, _, body_me, hdr_me = await router.handle("GET", "/api/me", "", user_hdr, b"")
    assert st_me == 200 and "no-store" in (hdr_me.get("Cache-Control") or "").lower()
    me_json = json.loads(body_me.decode())
    assert me_json["subscription"]["active"] is True
    assert "0x1111222233334444555566667777888899990000" not in body_me.decode()

    # Immediate non-stale auth revocation on /api/me after cancel
    await sub.cancel_subscription(USER_EN, actor_id=OWNER_ID, actor_role="owner", reason="t15_revoke")
    st_me2, _, _, body_me2, _ = await router.handle("GET", "/api/me", "", user_hdr, b"")
    assert st_me2 == 200
    assert json.loads(body_me2.decode())["subscription"]["active"] is False
    # Non-owner blocked from owner admin summary
    st_adm, _, _, _, _ = await router.handle("GET", "/api/webapp/admin/overview", "", user_hdr, b"")
    assert st_adm == 403
