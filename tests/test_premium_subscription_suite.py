"""Comprehensive acceptance test suite for BME Premium Subscription System (v2.0.0)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest

from bot.cache import BotCache
from bot.config import BOT_VERSION, Settings
from bot.handlers import start as start_handlers
from bot.health import HealthServer, HealthState
from bot.i18n import BTN_LANG_BN, BTN_LANG_EN
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from bot.services.subscription import (
    BSC_USDT_CONTRACT,
    ERC20_TRANSFER_TOPIC,
    PaymentVerifyService,
    SubscriptionService,
    compute_days_left,
)
from bot.webapp import WebAppRouter, validate_telegram_init_data
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase, InMemoryStore, tap_button

REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_BOT_TOKEN = "987654321:TEST_TOKEN_BME_PREMIUM_SECRET"
OWNER_ID = 990001
ADMIN_ID = 990002
USER_A = 990101
USER_B = 990102
OWNER_WALLET = "0x742d35Cc6634C0532925a3b844Bc454e4438f44e"
SENDER_WALLET = "0x1111111111111111111111111111111111111111"
NOW_REF = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)


def _make_init_data(
    user_id: int,
    *,
    username: str = "tester",
    bot_token: str = TEST_BOT_TOKEN,
    auth_date: int | None = None,
    tamper_hash: bool = False,
) -> str:
    ad = int(auth_date if auth_date is not None else time.time())
    user_json = json.dumps(
        {"id": user_id, "first_name": "Test", "username": username, "language_code": "en"},
        separators=(",", ":"),
    )
    fields = {"auth_date": str(ad), "query_id": "AAHdF6IQAAAAAN0XohDhrOrc", "user": user_json}
    dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
    if tamper_hash:
        sig = ("0" if sig[0] != "0" else "1") + sig[1:]
    fields["hash"] = sig
    return urlencode(fields)


def _pad_topic_addr(addr: str) -> str:
    return "0x" + ("0" * 24) + addr.lower().replace("0x", "")


def _encode_usdt_wei_hex(usdt_str: str) -> str:
    wei = int(Decimal(usdt_str) * (Decimal(10) ** 18))
    return hex(wei)


def _make_mock_rpc(
    *,
    tx_status: str = "0x1",
    contract: str = BSC_USDT_CONTRACT,
    sender: str = SENDER_WALLET,
    recipient: str = OWNER_WALLET,
    amount_usdt: str = "5",
    tx_timestamp: datetime = NOW_REF - timedelta(seconds=30),
    missing_receipt: bool = False,
) -> Any:
    async def _rpc(method: str, params: list[Any]) -> Any:
        if method == "eth_getTransactionReceipt":
            if missing_receipt:
                return None
            return {
                "status": tx_status,
                "blockNumber": hex(45_000_001),
                "logs": [
                    {
                        "address": contract,
                        "topics": [
                            ERC20_TRANSFER_TOPIC,
                            _pad_topic_addr(sender),
                            _pad_topic_addr(recipient),
                        ],
                        "data": _encode_usdt_wei_hex(amount_usdt),
                    }
                ],
            }
        if method == "eth_getBlockByNumber":
            return {"timestamp": hex(int(tx_timestamp.timestamp()))}
        return None

    return _rpc


@pytest.mark.asyncio
async def test_v200_start_flow_inline_webapp_strict_gating_notifications_and_free_toggle() -> None:
    """§1 & §5: /start asks BN/EN, presents persuasive pitch + inline WebApp button,
    strictly gates premium browse actions & notifications server-side, and respects owner free toggles."""
    db = InMemoryDatabase()
    bot = FakeBot()
    cache = BotCache()
    await db.ensure_owner(OWNER_ID)

    sub_svc = SubscriptionService(
        db=db,
        premium_enabled=True,
        webapp_url="https://bme.example.com/webapp",
        bot=bot,
        owner_telegram_id=OWNER_ID,
    )
    notifier = NotificationService(
        db=db, bot=bot, cache=cache, owner_telegram_id=OWNER_ID, subscription_service=sub_svc
    )
    ev_svc = EventService(db=db, notifier=notifier, cache=cache)
    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "subscription_service": sub_svc,
            "notifier": notifier,
            "event_service": ev_svc,
        },
    )

    # 1. /start asks language first (reply keyboard)
    u_start = FakeUpdate(USER_A, username="free_user", text="/start")
    await start_handlers.start_command(u_start, ctx)
    assert "language" in u_start.effective_message.replies[-1]["text"].lower()

    # 2. User picks Bangla -> gets persuasive BN pitch + inline WebApp button!
    u_bn = FakeUpdate(USER_A, username="free_user", text=BTN_LANG_BN)
    await start_handlers.dispatch_text_message(u_bn, ctx)
    pitch_reply = u_bn.effective_message.replies[-1]
    assert "প্রিমিয়াম অ্যাক্সেস" in pitch_reply["text"]
    rm = pitch_reply["reply_markup"]
    assert hasattr(rm, "inline_keyboard")
    btn = rm.inline_keyboard[0][0]
    assert btn.web_app is not None and btn.web_app.url == "https://bme.example.com/webapp"

    # 3. Non-premium user taps gated category -> blocked server-side with inline WebApp button!
    r_gate = await tap_button(USER_A, "🏦 বাইন্যান্স ইন্টারনাল", ctx)
    assert "প্রিমিয়াম ফিচার লক" in r_gate["text"]
    assert r_gate["reply_markup"].inline_keyboard[0][0].web_app.url == "https://bme.example.com/webapp"

    # 4. Non-premium user receives ZERO premium notifications; active premium user DOES receive!
    await db.upsert_user(USER_B, "paid_user")
    await db.set_user_language(USER_B, "en")
    await sub_svc.grant_subscription(
        USER_B, days=30, actor_id=OWNER_ID, actor_role="owner", now_utc=NOW_REF
    )
    cand = EventCandidate(
        source="binance_web3_booster",
        source_event_id="gate-notif-1",
        event_type="booster",
        start_at=NOW_REF - timedelta(hours=1),
        end_at=NOW_REF + timedelta(days=5),
        prize_pool_text="20,000 GATE",
        prize_pool_amount=Decimal("20000"),
        prize_token="GATE",
        official_url="https://web3.binance.com/en/booster/gate-1",
        detail_en={
            "title": "Gated Booster Event",
            "short_title": "Gated Booster",
            "how_to_join": "Join",
            "extra_json": {"quests": [{"action": "Check-in", "verification": "Wallet"}]},
        },
    )
    bot.sent_messages.clear()
    await ev_svc.ingest_candidate(cand, now_utc=NOW_REF, notify=True)
    recipients = {m["chat_id"] for m in bot.sent_messages}
    assert USER_B in recipients
    assert USER_A not in recipients

    # 5. Owner flips 'calculators' to FREE -> free user immediately gains calculator access!
    assert await sub_svc.has_feature_access(USER_A, "calculators", now_utc=NOW_REF) is False
    await sub_svc.update_settings({"feature_flags": {"calculators": True}}, actor_id=OWNER_ID, actor_role="owner")
    assert await sub_svc.has_feature_access(USER_A, "calculators", now_utc=NOW_REF) is True
    assert await sub_svc.has_feature_access(USER_A, "binance_internal", now_utc=NOW_REF) is False

    # 6. Rollout flag PREMIUM_ENABLED=false -> grandfathered free access!
    sub_svc_off = SubscriptionService(db=db, premium_enabled=False, owner_telegram_id=OWNER_ID)
    assert await sub_svc_off.has_feature_access(USER_A, "binance_internal", now_utc=NOW_REF) is True


@pytest.mark.asyncio
async def test_v200_bsc_usdt_payment_verify_all_fixtures_and_atomic_uniqueness() -> None:
    """§4 & FINAL AUDIT: valid / reused / old / wrong contract / wrong recipient /
    wrong sender / underpay (exact diff BN+EN) / overpay (accepted) / failed tx / rate limit."""
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(USER_A, "payer_bn")
    await db.set_user_language(USER_A, "bn")

    sub_svc = SubscriptionService(db=db, premium_enabled=True, bot=bot, owner_telegram_id=OWNER_ID)
    await sub_svc.update_settings(
        {"monthly_fee_usdt": "5", "payment_wallet": OWNER_WALLET},
        actor_id=OWNER_ID,
        actor_role="owner",
    )

    tx_base = "0x" + "a" * 64

    # A. Wrong token contract -> rejected
    v_wrong_contract = PaymentVerifyService(
        db,
        sub_svc,
        rpc_call=_make_mock_rpc(contract="0x000000000000000000000000000000000000dead"),
    )
    res_wc = await v_wrong_contract.verify_and_activate(
        user_id=USER_A, sender_wallet=SENDER_WALLET, tx_hash=tx_base, months=1, now_utc=NOW_REF
    )
    assert res_wc.ok is False and res_wc.code == "wrong_contract"

    # B. Wrong recipient -> rejected
    v_wrong_to = PaymentVerifyService(
        db,
        sub_svc,
        rpc_call=_make_mock_rpc(recipient="0x2222222222222222222222222222222222222222"),
    )
    res_wt = await v_wrong_to.verify_and_activate(
        user_id=USER_A, sender_wallet=SENDER_WALLET, tx_hash=tx_base, months=1, now_utc=NOW_REF
    )
    assert res_wt.ok is False and res_wt.code == "wrong_recipient"

    # C. Underpay (3.5 USDT vs 5 USDT) -> rejected with exact 1.5 USDT difference in BN + EN!
    v_under = PaymentVerifyService(db, sub_svc, rpc_call=_make_mock_rpc(amount_usdt="3.5"))
    res_un = await v_under.verify_and_activate(
        user_id=USER_A, sender_wallet=SENDER_WALLET, tx_hash=tx_base, months=1, now_utc=NOW_REF
    )
    assert res_un.ok is False and res_un.code == "underpaid"
    assert res_un.short_by == Decimal("1.50")
    assert "1.5 USDT" in res_un.message_en and "1.5 USDT" in res_un.message_bn

    # D. Tolerance boundary: -0.021 USDT (4.979 vs 5) -> REJECTED with exact 0.021 USDT difference!
    v_tol_fail = PaymentVerifyService(
        db,
        sub_svc,
        rpc_call=_make_mock_rpc(amount_usdt="4.979"),
        receipt_retry_delays=(),
    )
    res_tf = await v_tol_fail.verify_and_activate(
        user_id=USER_A, sender_wallet=SENDER_WALLET, tx_hash=tx_base, months=1, now_utc=NOW_REF
    )
    assert res_tf.ok is False and res_tf.code == "underpaid"
    assert res_tf.short_by == Decimal("0.021000")
    assert "0.021 USDT" in res_tf.message_en and "0.021 USDT" in res_tf.message_bn

    # E. Failed on-chain tx (status 0x0) -> rejected!
    v_rev = PaymentVerifyService(
        db, sub_svc, rpc_call=_make_mock_rpc(tx_status="0x0"), receipt_retry_delays=()
    )
    res_rev = await v_rev.verify_and_activate(
        user_id=USER_A, sender_wallet=SENDER_WALLET, tx_hash=tx_base, months=1, now_utc=NOW_REF
    )
    assert res_rev.ok is False and res_rev.code == "tx_failed_onchain"

    # F. Valid old payment (30 days old! No 2-minute window) with -0.02 USDT tolerance (4.98 vs 5) -> APPROVED!
    v_ok = PaymentVerifyService(
        db,
        sub_svc,
        rpc_call=_make_mock_rpc(amount_usdt="4.98", tx_timestamp=NOW_REF - timedelta(days=30)),
        rate_limit_max=20,
        receipt_retry_delays=(),
    )
    res_ok = await v_ok.verify_and_activate(
        user_id=USER_A, sender_wallet=SENDER_WALLET, tx_hash=tx_base, months=1, now_utc=NOW_REF
    )
    assert res_ok.ok is True and res_ok.code == "activated" and res_ok.days_granted == 30
    assert res_ok.payment["status"] == "verified"
    assert await sub_svc.is_user_premium(USER_A, now_utc=NOW_REF) is True
    assert any(m["chat_id"] == USER_A and "30 দিন" in m["text"] for m in bot.sent_messages)

    # G. Reused tx_hash -> STRICTLY rejected (absolute uniqueness)!
    res_dup = await v_ok.verify_and_activate(
        user_id=USER_A, sender_wallet=SENDER_WALLET, tx_hash=tx_base, months=1, now_utc=NOW_REF
    )
    assert res_dup.ok is False and res_dup.code == "tx_already_used"

    # H. Overpayment (7.5 USDT for 5 USDT) -> accepted, adds +30 days (early renew = 60 days!), notes extra!
    tx_over = "0x" + "b" * 64
    v_over = PaymentVerifyService(
        db, sub_svc, rpc_call=_make_mock_rpc(amount_usdt="7.5"), rate_limit_max=20, receipt_retry_delays=()
    )
    res_over = await v_over.verify_and_activate(
        user_id=USER_A, sender_wallet=SENDER_WALLET, tx_hash=tx_over, months=1, now_utc=NOW_REF
    )
    assert res_over.ok is True and res_over.overpaid_by == Decimal("2.50")
    assert res_over.payment["status"] == "overpaid"
    assert "2.5 USDT" in res_over.message_en and "2.5 USDT" in res_over.message_bn
    sub_after = await sub_svc.get_subscription(USER_A, bypass_cache=True)
    assert compute_days_left(sub_after, now_utc=NOW_REF) == 60

    # I. Rate-limit verify attempts
    v_rl = PaymentVerifyService(
        db, sub_svc, rpc_call=_make_mock_rpc(missing_receipt=True), rate_limit_max=2, receipt_retry_delays=()
    )
    tx_rl = "0x" + "c" * 64
    r1 = await v_rl.verify_and_activate(user_id=USER_B, sender_wallet=SENDER_WALLET, tx_hash=tx_rl, months=1, now_utc=NOW_REF)
    r2 = await v_rl.verify_and_activate(user_id=USER_B, sender_wallet=SENDER_WALLET, tx_hash=tx_rl, months=1, now_utc=NOW_REF)
    r3 = await v_rl.verify_and_activate(user_id=USER_B, sender_wallet=SENDER_WALLET, tx_hash=tx_rl, months=1, now_utc=NOW_REF)
    assert r1.code == "tx_not_found" and r2.code == "tx_not_found" and r3.code == "rate_limited"


@pytest.mark.asyncio
async def test_v200_early_renew_math_2day_reminder_and_restart_safe_expiry() -> None:
    """§3 & §6E: 2 days left + 30 days = 32 days; 2-day renew reminder fires ONCE across restarts;
    expiry turns premium off and notifies ONCE."""
    store = InMemoryStore()
    db = InMemoryDatabase(store)
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(USER_A, "renew_user")
    await db.set_user_language(USER_A, "en")

    sub_svc = SubscriptionService(
        db=db,
        premium_enabled=True,
        webapp_url="https://bme.example.com/webapp",
        bot=bot,
        owner_telegram_id=OWNER_ID,
    )

    # Grant 2 days remaining -> 2-day reminder fires ONCE, even after simulated restart!
    await sub_svc.grant_subscription(USER_A, days=2, actor_id=OWNER_ID, actor_role="owner", now_utc=NOW_REF)
    res1 = await sub_svc.process_daily_expiries_and_reminders(now_utc=NOW_REF + timedelta(hours=1))
    assert res1 == {"reminded": 1, "expired": 0}
    assert len(bot.sent_messages) == 1
    assert "expires in" in bot.sent_messages[0]["text"].lower()
    assert bot.sent_messages[0]["reply_markup"].inline_keyboard[0][0].web_app.url == "https://bme.example.com/webapp"

    # Simulate worker restart (new SubscriptionService over same persisted store) -> 0 duplicate reminders!
    sub_svc_restarted = SubscriptionService(
        db=InMemoryDatabase(store), premium_enabled=True, bot=bot, owner_telegram_id=OWNER_ID
    )
    res2 = await sub_svc_restarted.process_daily_expiries_and_reminders(now_utc=NOW_REF + timedelta(hours=2))
    assert res2 == {"reminded": 0, "expired": 0}

    # Early renew with 2 days left (+30 days -> exactly 32 days left!)
    await sub_svc_restarted.grant_subscription(USER_A, days=30, actor_id=OWNER_ID, actor_role="owner", now_utc=NOW_REF)
    sub_now = await sub_svc_restarted.get_subscription(USER_A, bypass_cache=True)
    assert compute_days_left(sub_now, now_utc=NOW_REF) == 32

    # Fast-forward past expiry -> premium turns OFF & expiry alert sent ONCE!
    after_exp = NOW_REF + timedelta(days=33)
    res_exp = await sub_svc_restarted.process_daily_expiries_and_reminders(now_utc=after_exp)
    assert res_exp["expired"] == 1
    assert await sub_svc_restarted.is_user_premium(USER_A, now_utc=after_exp, bypass_cache=True) is False
    # Re-run -> 0 duplicate expiry notices
    res_exp2 = await sub_svc_restarted.process_daily_expiries_and_reminders(now_utc=after_exp + timedelta(hours=1))
    assert res_exp2 == {"reminded": 0, "expired": 0}


@pytest.mark.asyncio
async def test_v200_permissions_unlimited_owner_only_channel_admin_flow_and_live_webapp_http() -> None:
    """§2, §3, §5: initData HMAC auth, Owner vs Admin unlimited/settings permissions,
    Channel Admin 5,000+ approval -> free unlimited, admin-only payment privacy, live HealthServer /webapp."""
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.add_admin(OWNER_ID, ADMIN_ID, "admin_bme")
    await db.upsert_user(USER_A, "chan_owner")
    await db.set_user_language(USER_A, "bn")

    sub_svc = SubscriptionService(
        db=db,
        premium_enabled=True,
        webapp_url="https://bme.example.com/webapp",
        bot=bot,
        owner_telegram_id=OWNER_ID,
    )
    verifier = PaymentVerifyService(db, sub_svc, rpc_call=_make_mock_rpc())
    router = WebAppRouter(
        db=db,
        bot_token=TEST_BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        subscription_service=sub_svc,
        payment_verifier=verifier,
    )

    # 1. initData HMAC validation (valid / tampered / expired)
    good_owner = _make_init_data(OWNER_ID, username="owner_bme")
    good_admin = _make_init_data(ADMIN_ID, username="admin_bme")
    good_user = _make_init_data(USER_A, username="chan_owner")
    bad_hash = _make_init_data(OWNER_ID, tamper_hash=True)
    old_init = _make_init_data(OWNER_ID, auth_date=int(time.time()) - 90_000)

    assert validate_telegram_init_data(good_owner, TEST_BOT_TOKEN)["user_id"] == OWNER_ID
    with pytest.raises(ValueError, match="bad_hash"):
        validate_telegram_init_data(bad_hash, TEST_BOT_TOKEN)
    with pytest.raises(ValueError, match="expired_auth_date"):
        validate_telegram_init_data(old_init, TEST_BOT_TOKEN)

    # 2. Start real HealthServer with WebAppRouter on ephemeral localhost port & test live HTTP!
    server = HealthServer(HealthState(db=db), host="127.0.0.1", port=0, webapp_router=router)
    port = await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as client:
            # Health endpoint untouched
            r_h = await client.get("/healthz")
            assert r_h.status_code == 200 and r_h.json()["version"] == "2.2.0"

            # Static Web App HTML (ETag + must-revalidate) + version-busted long-cached BME logo PNG
            r_html = await client.get("/webapp")
            assert r_html.status_code == 200 and "Binance Master Event" in r_html.text and "bmeDotWave" in r_html.text
            assert "no-cache" in r_html.headers.get("cache-control", "").lower()
            assert r_html.headers.get("etag")
            r_png = await client.get("/webapp/bme_logo.png?v=2.1.0")
            assert r_png.status_code == 200 and r_png.content[:4] == b"\x89PNG"
            assert "immutable" in r_png.headers.get("cache-control", "").lower()
            assert "max-age=31536000" in r_png.headers.get("cache-control", "").lower()

            # Unauthenticated / tampered API rejected (401)
            r_401 = await client.post("/api/webapp/auth", headers={"X-Telegram-Init-Data": bad_hash})
            assert r_401.status_code == 401

            # Public user CANNOT access admin overview / payment privacy (403!)
            r_403 = await client.get("/api/webapp/admin/overview", headers={"X-Telegram-Init-Data": good_user})
            assert r_403.status_code == 403

            # Admin CAN set monthly_fee_usdt, but CANNOT change wallet / support / feature flags / grant unlimited!
            r_adm_fee = await client.post(
                "/api/webapp/admin/settings",
                headers={"X-Telegram-Init-Data": good_admin},
                json={"monthly_fee_usdt": "6"},
            )
            assert r_adm_fee.status_code == 200 and r_adm_fee.json()["settings"]["monthly_fee_usdt"] == "6"

            r_adm_wal = await client.post(
                "/api/webapp/admin/settings",
                headers={"X-Telegram-Init-Data": good_admin},
                json={"payment_wallet": OWNER_WALLET},
            )
            assert r_adm_wal.status_code == 403 and r_adm_wal.json()["error"] == "owner_only_setting"

            r_adm_unlim = await client.post(
                "/api/webapp/admin/users/grant",
                headers={"X-Telegram-Init-Data": good_admin},
                json={"user_id": USER_B, "unlimited": True},
            )
            assert r_adm_unlim.status_code == 403 and r_adm_unlim.json()["error"] == "owner_only_unlimited"

            # Owner CAN set wallet, multiple support usernames, feature flags, and grant Unlimited!
            r_own_cfg = await client.post(
                "/api/webapp/admin/settings",
                headers={"X-Telegram-Init-Data": good_owner},
                json={
                    "payment_wallet": OWNER_WALLET,
                    "support_usernames": "@bme_help1, @bme_help2",
                    "feature_flags": {"calculators": True},
                },
            )
            assert r_own_cfg.status_code == 200
            assert r_own_cfg.json()["settings"]["support_usernames"] == ["bme_help1", "bme_help2"]

            r_own_unlim = await client.post(
                "/api/webapp/admin/users/grant",
                headers={"X-Telegram-Init-Data": good_owner},
                json={"user_id": USER_B, "unlimited": True},
            )
            assert r_own_unlim.status_code == 200 and r_own_unlim.json()["subscription"]["unlimited"] is True

            # Channel Admin flow (v2.0.6): live Telegram count <3,000 rejected with current+needed; >=3,000 pending -> admin approves -> free unlimited!
            bot.channel_member_counts["small_ch"] = 2999
            bot.channel_member_counts["crypto_bd_pro"] = 8500
            r_ch_low = await client.post(
                "/api/webapp/channel-admin/apply",
                headers={"X-Telegram-Init-Data": good_user},
                json={"contact_username": "@chan_owner", "channel_link": "https://t.me/small_ch"},
            )
            assert r_ch_low.status_code == 400 and r_ch_low.json()["error"] == "insufficient_members"
            assert r_ch_low.json()["current"] == 2999 and r_ch_low.json()["needed"] == 1

            r_ch_ok = await client.post(
                "/api/webapp/channel-admin/apply",
                headers={"X-Telegram-Init-Data": good_user},
                json={"contact_username": "@chan_owner", "channel_link": "https://t.me/crypto_bd_pro"},
            )
            assert r_ch_ok.status_code == 200
            app_id = r_ch_ok.json()["application"]["id"]

            r_rev = await client.post(
                "/api/webapp/admin/applications/review",
                headers={"X-Telegram-Init-Data": good_admin},
                json={"application_id": app_id, "approve": True, "note": "Verified 8.5k channel"},
            )
            assert r_rev.status_code == 200 and r_rev.json()["subscription"]["unlimited"] is True
            assert await sub_svc.is_user_premium(USER_A, bypass_cache=True) is True
    finally:
        await server.stop()


def test_v200_schema_sql_contains_all_premium_tables_and_version() -> None:
    """Confirm single idempotent db/schema.sql includes all 5 premium tables + tx_hash UNIQUE + v2.0.1."""
    assert BOT_VERSION == "2.2.0"
    assert HealthState().build_payload()["version"] == "2.2.0"
    sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 2.1.0" in sql[:400]
    for tbl in (
        "public.subscriptions",
        "public.payments",
        "public.channel_admin_applications",
        "public.premium_settings",
        "public.feature_flags",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {tbl}" in sql
    assert "tx_hash         TEXT NOT NULL UNIQUE" in sql
    assert "'monthly_fee_usdt', '{\"value\": \"\"}'" in sql
    # Config rollout defaults
    s = Settings(
        bot_token=TEST_BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        database_url="postgresql://postgres.ref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
    )
    assert s.premium_enabled is False
    assert s.webapp_url == ""


@pytest.mark.asyncio
async def test_v201_real_initdata_large_headers_api_me_roles_and_unset_fee_placeholder() -> None:
    """v2.0.1:
    1. Real Telegram Bot API 8.0+ initData (with signature + photo_url + >5KB proxy headers) succeeds (no 431!).
    2. Single-encoded initData (from #tgWebAppData= hash) validates cleanly.
    3. /api/webapp/me & /api/me return exact server-side role (owner / admin / public).
    4. Fee is settings-only (empty placeholder until owner sets it; never hardcoded 5 USDT!).
    """
    from urllib.parse import quote

    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.add_admin(OWNER_ID, ADMIN_ID, "admin_bme")

    sub_svc = SubscriptionService(db=db, premium_enabled=True, owner_telegram_id=OWNER_ID)
    verifier = PaymentVerifyService(db, sub_svc, rpc_call=_make_mock_rpc())
    router = WebAppRouter(
        db=db,
        bot_token=TEST_BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        subscription_service=sub_svc,
        payment_verifier=verifier,
    )

    ad = int(time.time())
    user_json = json.dumps(
        {
            "id": OWNER_ID,
            "first_name": "BME Owner",
            "username": "bme_owner",
            "language_code": "en",
            "allows_write_to_pm": True,
            "photo_url": "https://t.me/i/userpic/320/example_photo_url_long_token.svg",
        },
        separators=(",", ":"),
    )
    fields = {
        "auth_date": str(ad),
        "chat_instance": "-1234567890123456789",
        "chat_type": "private",
        "signature": "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-SignatureEd25519Payload",
        "user": user_json,
    }
    dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", TEST_BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, dcs.encode("utf-8"), hashlib.sha256).hexdigest()
    real_owner_init = urlencode(fields)

    assert validate_telegram_init_data(quote(real_owner_init, safe=""), TEST_BOT_TOKEN)["user_id"] == OWNER_ID

    server = HealthServer(HealthState(db=db), host="127.0.0.1", port=0, webapp_router=router)
    port = await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as client:
            proxy_headers = {
                "X-Telegram-Init-Data": real_owner_init,
                "X-Forwarded-For": "203.0.113.10",
                "X-Proxy-Trace-Pad-1": "a" * 2000,
                "X-Proxy-Trace-Pad-2": "b" * 2000,
            }
            r_me = await client.post("/api/webapp/auth", headers=proxy_headers, json={})
            assert r_me.status_code == 200
            me_data = r_me.json()
            assert me_data["ok"] is True
            assert me_data["version"] == "2.2.0"
            assert me_data["build_date"] == "2026-12-17"
            assert me_data["user"]["role"] == "owner"
            assert me_data["public_config"]["monthly_fee_usdt"] == ""
            assert me_data["public_config"]["payment_wallet"] == ""
            assert all(p["amount_usdt"] is None for p in me_data["plans"])

            # All structured auth reason codes (section 3.5)
            def _sign_fields(fmap: dict[str, str]) -> str:
                d = "\n".join(f"{k}={fmap[k]}" for k in sorted(fmap))
                s = hmac.new(b"WebAppData", TEST_BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
                out = dict(fmap)
                out["hash"] = hmac.new(s, d.encode("utf-8"), hashlib.sha256).hexdigest()
                return urlencode(out)

            r_empty = await client.post("/api/webapp/auth", json={})
            assert r_empty.status_code == 401 and r_empty.json()["reason"] == "no_init_data"

            r_bad_h = await client.post(
                "/api/webapp/auth", headers={"X-Telegram-Init-Data": _make_init_data(OWNER_ID, tamper_hash=True)}
            )
            assert r_bad_h.status_code == 401 and r_bad_h.json()["reason"] == "bad_hash"

            r_exp = await client.post(
                "/api/webapp/auth",
                headers={"X-Telegram-Init-Data": _make_init_data(OWNER_ID, auth_date=ad - 90_000)},
            )
            assert r_exp.status_code == 401 and r_exp.json()["reason"] == "expired_auth_date"

            r_no_user = await client.post(
                "/api/webapp/auth",
                headers={"X-Telegram-Init-Data": _sign_fields({"auth_date": str(ad)})},
            )
            assert r_no_user.status_code == 401 and r_no_user.json()["reason"] == "bad_user_json"

            r_no_uid = await client.post(
                "/api/webapp/auth",
                headers={"X-Telegram-Init-Data": _sign_fields({"auth_date": str(ad), "user": '{"username":"x"}'})},
            )
            assert r_no_uid.status_code == 401 and r_no_uid.json()["reason"] == "missing_user_id"

            r_adm = await client.get("/api/me", headers={"X-Telegram-Init-Data": _make_init_data(ADMIN_ID)})
            assert r_adm.status_code == 200 and r_adm.json()["user"]["role"] == "admin"

            r_pub = await client.get("/api/me", headers={"X-Telegram-Init-Data": _make_init_data(USER_A)})
            assert r_pub.status_code == 200 and r_pub.json()["user"]["role"] == "public"

            # Fee unset -> payment rejected with fee_not_configured
            r_pay_unset = await client.post(
                "/api/webapp/payment/verify",
                headers={"X-Telegram-Init-Data": _make_init_data(USER_A)},
                json={"sender_wallet": SENDER_WALLET, "tx_hash": "0x" + "f" * 64, "months": 1},
            )
            assert r_pay_unset.status_code == 400 and r_pay_unset.json()["code"] == "fee_not_configured"

            # Set fee (8.5 USDT), wallet STILL unset -> exact quotes for 1/3/6/12/custom, payment blocked (wallet_not_configured)!
            r_set_fee = await client.post(
                "/api/webapp/admin/settings",
                headers={"X-Telegram-Init-Data": _make_init_data(ADMIN_ID)},
                json={"monthly_fee_usdt": "8.5"},
            )
            assert r_set_fee.status_code == 200
            for months_in, expected_amt in ((1, "8.5"), (3, "25.5"), (6, "51"), (12, "102"), (4, "34")):
                rq = await client.post(
                    "/api/webapp/quote",
                    headers={"X-Telegram-Init-Data": _make_init_data(USER_A)},
                    json={"months": months_in},
                )
                assert rq.status_code == 200 and rq.json()["required_amount_usdt"] == expected_amt

            r_pay_no_wal = await client.post(
                "/api/webapp/payment/verify",
                headers={"X-Telegram-Init-Data": _make_init_data(USER_A)},
                json={"sender_wallet": SENDER_WALLET, "tx_hash": "0x" + "f" * 64, "months": 1},
            )
            assert r_pay_no_wal.status_code == 400 and r_pay_no_wal.json()["code"] == "wallet_not_configured"
    finally:
        await server.stop()


def test_v201_no_preview_mock_or_fake_wallet_in_shipped_code() -> None:
    """Section 2 & Acceptance #4: grep proof that zero fake wallet, fake support names,
    preview mocks, or hardcoded 5 USDT defaults exist anywhere in shipped code."""
    shipped_files = [
        REPO_ROOT / "bot" / "webapp_static" / "index.html",
        REPO_ROOT / "bot" / "webapp.py",
        REPO_ROOT / "bot" / "services" / "subscription.py",
    ]
    forbidden = (
        "0x742d",
        "bme_support",
        "bme_owner",
        "loadPreviewMock",
        "previewMode",
        "DEFAULT_MONTHLY_FEE_USDT",
    )
    for fp in shipped_files:
        text = fp.read_text(encoding="utf-8")
        for needle in forbidden:
            assert needle not in text, f"Forbidden token {needle!r} found in {fp.name}"


def test_v201_schema_sql_fk_column_integrity_existing_and_fresh_db_and_db_py_joins() -> None:
    """Guard against PostgreSQL 42703 (FK column does not exist) on both fresh & existing live DBs."""
    import re

    sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")

    # 1. Zero destructive SQL statements
    sql_no_comments = "\n".join(
        line for line in sql.splitlines() if not line.lstrip().startswith("--")
    )
    for bad_kw in ("DROP TABLE", "TRUNCATE ", "DELETE FROM"):
        assert bad_kw not in sql_no_comments.upper()

    # 2. Extract every CREATE TABLE public.<name> and its declared columns (in order)
    table_cols: dict[str, set[str]] = {}
    table_order: list[str] = []
    create_re = re.compile(
        r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+public\.([a-z_]+)\s*\((.*?)\);",
        re.IGNORECASE | re.DOTALL,
    )
    for m in create_re.finditer(sql_no_comments):
        tname = m.group(1).lower()
        body = m.group(2)
        cols: set[str] = set()
        for raw_line in body.splitlines():
            ln = raw_line.strip()
            if not ln or ln.upper().startswith(("PRIMARY ", "UNIQUE ", "CHECK ", "CONSTRAINT ", "FOREIGN ")):
                continue
            cm = re.match(r"^([a-z_][a-z0-9_]*)\s+", ln, re.IGNORECASE)
            if cm:
                cols.add(cm.group(1).lower())
        table_cols[tname] = cols
        table_order.append(tname)

    # Verify existing-schema fixture: public.users PK is `id`, NOT `user_id`
    assert "id" in table_cols["users"]
    assert "user_id" not in table_cols["users"]

    # 3. Every inline REFERENCES public.<tbl>(<col>) must point to an ALREADY-CREATED table & existing column!
    ref_re = re.compile(r"REFERENCES\s+public\.([a-z_]+)\s*\(\s*([a-z_]+)\s*\)", re.IGNORECASE)
    for m in create_re.finditer(sql_no_comments):
        src_tbl = m.group(1).lower()
        for rm in ref_re.finditer(m.group(2)):
            ref_tbl = rm.group(1).lower()
            ref_col = rm.group(2).lower()
            assert ref_tbl in table_cols, f"{src_tbl} references unknown table {ref_tbl}"
            assert table_order.index(ref_tbl) <= table_order.index(src_tbl), (
                f"{src_tbl} references {ref_tbl} before it is created"
            )
            assert ref_col in table_cols[ref_tbl], (
                f"PostgreSQL 42703 bug: {src_tbl} references {ref_tbl}({ref_col}) which does not exist!"
            )

    # 4. Guarded DO $$ / information_schema / pg_constraint FK attachment for premium tables
    assert "REFERENCES public.users(user_id)" not in sql
    assert "information_schema.columns" in sql
    assert "pg_constraint" in sql
    for tbl in ("public.subscriptions", "public.payments", "public.channel_admin_applications"):
        assert f"'{tbl}'::regclass" in sql

    # 5. Also verify bot/db.py never queries nonexistent users.user_id column!
    db_py = (REPO_ROOT / "bot" / "db.py").read_text(encoding="utf-8")
    assert "u.user_id" not in db_py
    assert "INSERT INTO users (user_id" not in db_py
    assert "ON CONFLICT (user_id)" not in db_py.split("INSERT INTO users")[1].split("RETURNING")[0] if "INSERT INTO users" in db_py else True


@pytest.mark.asyncio
async def test_v201_pending_tx_retry_mempool_distinction_and_overlay_markup() -> None:
    """Verify pending receipt retry succeeds, mempool pending != tx_not_found & never burns tx,
    RPC outage != tx_not_found, 2-min limit removed everywhere, and full-screen overlay animation exists."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(USER_A, "retry_user")
    sub_svc = SubscriptionService(db=db, premium_enabled=True, owner_telegram_id=OWNER_ID)
    await sub_svc.update_settings(
        {"monthly_fee_usdt": "10", "payment_wallet": OWNER_WALLET},
        actor_id=OWNER_ID,
        actor_role="owner",
    )

    # 1. Pending receipt: attempt 1 returns None, attempt 2 returns mined receipt -> APPROVED!
    valid_rpc = _make_mock_rpc(amount_usdt="9.98", tx_timestamp=NOW_REF - timedelta(days=14))
    receipt_calls = {"n": 0}

    async def _flaky_pending_rpc(method: str, params: list[Any]) -> Any:
        if method == "eth_getTransactionReceipt":
            receipt_calls["n"] += 1
            if receipt_calls["n"] == 1:
                return None
        return await valid_rpc(method, params)

    tx_retry = "0x" + "d" * 64
    v_retry = PaymentVerifyService(
        db,
        sub_svc,
        rpc_call=_flaky_pending_rpc,
        receipt_retry_attempts=3,
        receipt_retry_delays=(),
    )
    res_retry = await v_retry.verify_and_activate(
        user_id=USER_A, sender_wallet=SENDER_WALLET, tx_hash=tx_retry, months=1, now_utc=NOW_REF
    )
    assert res_retry.ok is True and res_retry.code == "activated"
    assert receipt_calls["n"] == 2

    # 2. Still in mempool after retries -> returns tx_pending (NOT tx_not_found) and does NOT burn tx!
    tx_mempool = "0x" + "e" * 64

    async def _mempool_rpc(method: str, params: list[Any]) -> Any:
        if method == "eth_getTransactionReceipt":
            return None
        if method == "eth_getTransactionByHash":
            return {"hash": tx_mempool, "blockNumber": None}
        return None

    v_mempool = PaymentVerifyService(
        db,
        sub_svc,
        rpc_call=_mempool_rpc,
        receipt_retry_attempts=2,
        receipt_retry_delays=(),
        rate_limit_max=10,
    )
    res_pend = await v_mempool.verify_and_activate(
        user_id=USER_A, sender_wallet=SENDER_WALLET, tx_hash=tx_mempool, months=1, now_utc=NOW_REF
    )
    assert res_pend.ok is False and res_pend.code == "tx_pending"
    assert await db.get_payment_by_tx_hash(tx_mempool) is None

    # 3. RPC outage -> returns rpc_error (NOT tx_not_found)
    async def _down_rpc(method: str, params: list[Any]) -> Any:
        raise RuntimeError("rpc_timeout")

    v_down = PaymentVerifyService(
        db, sub_svc, rpc_call=_down_rpc, receipt_retry_attempts=2, receipt_retry_delays=(), rate_limit_max=10
    )
    res_down = await v_down.verify_and_activate(
        user_id=USER_A, sender_wallet=SENDER_WALLET, tx_hash=tx_mempool, months=1, now_utc=NOW_REF
    )
    assert res_down.ok is False and res_down.code == "rpc_error"

    # 4. Static proof: 2-minute rule removed & full-screen verifying/success/fail animation overlay present (BN + EN)
    sub_src = (REPO_ROOT / "bot" / "services" / "subscription.py").read_text(encoding="utf-8")
    html_src = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    for forbidden_2m in ("DEFAULT_MAX_TX_AGE_SECONDS", "tx_too_old", "2-minute", "~2 minutes", "২ মিনিট"):
        assert forbidden_2m not in sub_src
        assert forbidden_2m not in html_src
    for required_ui in (
        'id="pv-overlay"',
        "@keyframes pvSpin",
        "@keyframes pvShake",
        "prefers-reduced-motion",
        "Verifying your payment",
        "Confirming on BSC network",
        "This usually takes a few seconds",
        "Payment verified",
        "Your premium is now active",
        "Payment not verified",
        "Please check details or contact support",
        "পেমেন্ট যাচাই হচ্ছে",
        "BSC নেটওয়ার্কে নিশ্চিত করা হচ্ছে",
        "কয়েক সেকেন্ড লাগতে পারে",
        "পেমেন্ট যাচাই হয়েছে",
        "প্রিমিয়াম চালু হয়েছে",
        "পেমেন্ট যাচাই হয়নি",
        "তথ্য দেখুন বা সাপোর্টে যোগাযোগ করুন",
    ):
        assert required_ui in html_src, f"Missing required payment overlay asset: {required_ui!r}"


@pytest.mark.asyncio
async def test_v201_telegram_only_restriction_screen_cache_no_store_and_zero_leak() -> None:
    """Locked Telegram-only restriction screen:
    - Browser without initData, tampered, and expired initData all get 401 + no-store + zero data leak.
    - Valid owner / admin / public initData get 200 with exact server-side roles.
    - Shipped HTML keeps #app-shell & #bottom-nav hidden by default and renders locked restriction screen."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.add_admin(OWNER_ID, ADMIN_ID, "admin_bme")
    await db.upsert_user(USER_A, "public_user")

    sub_svc = SubscriptionService(db=db, premium_enabled=True, owner_telegram_id=OWNER_ID)
    verifier = PaymentVerifyService(db=db, subscription_service=sub_svc, receipt_retry_delays=())
    router = WebAppRouter(
        db=db,
        bot_token=TEST_BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        subscription_service=sub_svc,
        payment_verifier=verifier,
    )

    server = HealthServer(HealthState(db=db), host="127.0.0.1", port=0, webapp_router=router)
    port = await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as client:
            r_page = await client.get("/webapp")
            assert r_page.status_code == 200
            cc = r_page.headers.get("cache-control", "").lower()
            assert "no-cache" in cc and "must-revalidate" in cc and r_page.headers.get("etag")
            html = r_page.text

            # App shell & nav MUST start hidden so unauthenticated browsers see ONLY restriction screen
            assert '<div id="app-shell" class="app-shell hidden">' in html
            assert '<nav id="bottom-nav" class="bottom-nav hidden"' in html
            for req in (
                'id="tg-restriction"',
                "https://t.me/BinanceMasterEventbot",
                "Open from the Telegram bot",
                "টেলিগ্রাম বট থেকে খুলুন",
                "For security, this page opens only with your Telegram account",
                "নিরাপত্তার জন্য এই পেজ শুধু টেলিগ্রাম আইডি দিয়ে খোলে",
                "Open Bot",
                "বট খুলুন",
                "showRestrictionScreen(",
                "showAuthenticatedApp(",
            ):
                assert req in html, f"Missing required restriction screen element: {req!r}"

            # Direct API calls without header, with tampered hash, or expired auth_date -> 401 + no-store + zero data
            for hdrs, expected_reason in (
                ({}, "no_init_data"),
                ({"X-Telegram-Init-Data": _make_init_data(OWNER_ID, tamper_hash=True)}, "bad_hash"),
                ({"X-Telegram-Init-Data": _make_init_data(OWNER_ID, auth_date=int(time.time()) - 90_000)}, "expired_auth_date"),
            ):
                r_auth = await client.post("/api/webapp/auth", headers=hdrs, json={})
                assert r_auth.status_code == 401
                assert "no-store" in r_auth.headers.get("cache-control", "").lower()
                body = r_auth.json()
                assert body["ok"] is False and body["reason"] == expected_reason
                assert "public_config" not in body and "plans" not in body and "user" not in body

                r_adm = await client.get("/api/webapp/admin/overview", headers=hdrs)
                assert r_adm.status_code == 401

            # Valid signed initData -> 200 with exact server-side roles
            for uid_val, expected_role in ((OWNER_ID, "owner"), (ADMIN_ID, "admin"), (USER_A, "public")):
                r_ok = await client.post(
                    "/api/webapp/auth",
                    headers={"X-Telegram-Init-Data": _make_init_data(uid_val)},
                    json={},
                )
                assert r_ok.status_code == 200 and r_ok.json()["user"]["role"] == expected_role
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_v201_nonpremium_two_buttons_profile_states_typed_block_and_expiry_transition() -> None:
    """Non-subscriber sees ONLY 2 reply buttons (View Premium Benefits + Profile) in BN & EN;
    typed/stale premium labels are blocked server-side with zero event leak; Profile shows all states
    (none / active+expiring renew / unlimited / expired); premium user & owner/admin menus unchanged;
    expiry transitions seamlessly back to the 2-button menu."""
    db = InMemoryDatabase()
    bot = FakeBot()
    cache = BotCache()
    await db.ensure_owner(OWNER_ID)
    await db.add_admin(OWNER_ID, ADMIN_ID, "admin_bme")

    sub_svc = SubscriptionService(
        db=db,
        premium_enabled=True,
        webapp_url="https://bme.example.com/webapp",
        bot=bot,
        owner_telegram_id=OWNER_ID,
    )
    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "subscription_service": sub_svc,
        },
    )

    # 1. Non-premium EN user: /start -> English -> ALL buttons visible, Premium features marked 🔒!
    u_en = FakeUpdate(USER_A, username="free_en", text="/start")
    await start_handlers.start_command(u_en, ctx)
    u_pick_en = FakeUpdate(USER_A, username="free_en", text=BTN_LANG_EN)
    await start_handlers.dispatch_text_message(u_pick_en, ctx)
    sess_en = await db.get_user_session(USER_A)
    assert sess_en is not None and sess_en["screen"] == "nonpremium_menu"
    flat_en = [b for row in sess_en["keyboard_rows"] for b in row]
    assert "🏦 Binance Internal 🔒" in flat_en
    assert "🌐 Binance Web3 🔒" in flat_en
    assert "⚡ Binance Alpha 🔒" in flat_en
    assert "🧮 Reward Calculator 🔒" in flat_en
    assert "View Premium Benefits" in flat_en and "Profile" in flat_en

    # Tapping "View Premium Benefits" keeps visible-locked menu + sends benefits pitch + inline WebApp button
    u_ben = FakeUpdate(USER_A, username="free_en", text="View Premium Benefits")
    await start_handlers.dispatch_text_message(u_ben, ctx)
    assert "🏦 Binance Internal 🔒" in [b for row in (await db.get_user_session(USER_A))["keyboard_rows"] for b in row]
    assert any(
        getattr(r.get("reply_markup"), "inline_keyboard", None)
        and r["reply_markup"].inline_keyboard[0][0].web_app.url == "https://bme.example.com/webapp"
        for r in u_ben.effective_message.replies
    )

    # Tapping "Profile" with NO subscription -> clearly "No active subscription", Unlimited: No!
    u_prof = FakeUpdate(USER_A, username="free_en", text="Profile")
    await start_handlers.dispatch_text_message(u_prof, ctx)
    prof_screen = u_prof.effective_message.replies[0]["text"]
    assert "No active subscription" in prof_screen
    assert "Unlimited: <b>No</b>" in prof_screen
    assert "🏦 Binance Internal 🔒" in [b for row in (await db.get_user_session(USER_A))["keyboard_rows"] for b in row]

    # Tapping locked button OR typing unlocked premium button label -> blocked server-side, zero leak!
    for typed_lbl in ("🏦 Binance Internal 🔒", "🏦 Binance Internal", "🧮 Reward Calculator", "🧮 Reward Calculator 🔒"):
        u_typed = FakeUpdate(USER_A, username="free_en", text=typed_lbl)
        await start_handlers.dispatch_text_message(u_typed, ctx)
        assert (await db.get_user_session(USER_A))["screen"] == "nonpremium_menu"
        assert any("Premium Feature Locked" in r["text"] for r in u_typed.effective_message.replies)

    # 2. Non-premium BN user: ALL Bangla buttons visible, Premium features marked 🔒!
    await db.upsert_user(USER_B, "free_bn")
    await db.set_user_language(USER_B, "bn")
    u_bn_menu = FakeUpdate(USER_B, username="free_bn", text="/menu")
    await start_handlers.menu_command(u_bn_menu, ctx)
    sess_bn = await db.get_user_session(USER_B)
    flat_bn = [b for row in sess_bn["keyboard_rows"] for b in row]
    assert sess_bn is not None
    assert "প্রিমিয়াম সুবিধা দেখুন" in flat_bn and "প্রোফাইল" in flat_bn
    assert any("🏦" in b and "🔒" in b for b in flat_bn)
    assert any("🧮" in b and "🔒" in b for b in flat_bn)

    u_bn_prof = FakeUpdate(USER_B, username="free_bn", text="প্রোফাইল")
    await start_handlers.dispatch_text_message(u_bn_prof, ctx)
    assert "কোনো সক্রিয় সাবস্ক্রিপশন নেই" in u_bn_prof.effective_message.replies[0]["text"]
    assert "আনলিমিটেড: <b>না</b>" in u_bn_prof.effective_message.replies[0]["text"]
    assert "প্রিমিয়াম সুবিধা দেখুন" in [b for row in (await db.get_user_session(USER_B))["keyboard_rows"] for b in row]

    # 3. Profile rendering for active+expiring (3d left -> Renew button!), unlimited (Yes, no renew), expired
    now_dt = datetime.now(timezone.utc)
    sub_expiring = {
        "status": "active",
        "plan": "monthly",
        "starts_at": now_dt - timedelta(days=27),
        "expires_at": now_dt + timedelta(days=3),
        "unlimited": False,
    }
    txt_exp_en, show_btn_en, is_renew_en = start_handlers.render_user_profile_card(sub_expiring, "en", now_utc=now_dt)
    assert "Active" in txt_exp_en and "1 Month (30 days)" in txt_exp_en and "3 days" in txt_exp_en
    assert "Dhaka" in txt_exp_en and "Unlimited: <b>No</b>" in txt_exp_en
    assert show_btn_en is True and is_renew_en is True

    txt_exp_bn, show_btn_bn, is_renew_bn = start_handlers.render_user_profile_card(sub_expiring, "bn", now_utc=now_dt)
    assert "সক্রিয়" in txt_exp_bn and "১ মাস (৩০ দিন)" in txt_exp_bn and "৩ দিন" in txt_exp_bn
    assert "আনলিমিটেড: <b>না</b>" in txt_exp_bn and show_btn_bn is True and is_renew_bn is True

    sub_unlim = {
        "status": "active",
        "plan": "channel_admin",
        "starts_at": now_dt - timedelta(days=10),
        "expires_at": None,
        "unlimited": True,
    }
    txt_unlim, show_btn_u, is_renew_u = start_handlers.render_user_profile_card(sub_unlim, "en", now_utc=now_dt)
    assert "Unlimited (Active)" in txt_unlim and "Unlimited: <b>Yes</b>" in txt_unlim
    assert show_btn_u is False and is_renew_u is False

    sub_expired = {
        "status": "expired",
        "plan": "monthly",
        "starts_at": now_dt - timedelta(days=35),
        "expires_at": now_dt - timedelta(days=5),
        "unlimited": False,
    }
    txt_dead, show_btn_d, is_renew_d = start_handlers.render_user_profile_card(sub_expired, "en", now_utc=now_dt)
    assert "Expired" in txt_dead and "No active subscription" in txt_dead and "0 days" in txt_dead
    assert show_btn_d is True and is_renew_d is False

    # 4. Active premium user gets FULL existing menu; then expires -> stale button tap returns 2-button menu!
    await sub_svc.grant_subscription(USER_A, days=3, actor_id=OWNER_ID, actor_role="owner", now_utc=now_dt)
    u_prem = FakeUpdate(USER_A, username="free_en", text="/menu")
    await start_handlers.menu_command(u_prem, ctx)
    sess_prem = await db.get_user_session(USER_A)
    assert sess_prem is not None and sess_prem["screen"] == "main_menu"
    flat_prem_btns = [lbl for row in sess_prem["keyboard_rows"] for lbl in row]
    assert "🏦 Binance Internal" in flat_prem_btns and "🧮 Reward Calculator" in flat_prem_btns

    # Now expire USER_A's subscription (stale full-menu session still in DB!) and tap "🏦 Binance Internal"
    await db.mark_subscription_status(USER_A, "expired", unlimited=False)
    sub_svc.invalidate_user(USER_A)
    u_stale = FakeUpdate(USER_A, username="free_en", text="🏦 Binance Internal")
    await start_handlers.dispatch_text_message(u_stale, ctx)
    sess_after_exp = await db.get_user_session(USER_A)
    assert sess_after_exp is not None and sess_after_exp["screen"] == "nonpremium_menu"
    assert "🏦 Binance Internal 🔒" in [b for row in sess_after_exp["keyboard_rows"] for b in row]
    assert any("Premium Feature Locked" in r["text"] for r in u_stale.effective_message.replies)

    # 5. Owner and Admin menus remain completely unchanged!
    await db.upsert_user(OWNER_ID, "owner_bme")
    await db.set_user_language(OWNER_ID, "en")
    u_own = FakeUpdate(OWNER_ID, username="owner_bme", text="/start")
    await start_handlers.start_command(u_own, ctx)
    assert (await db.get_user_session(OWNER_ID))["screen"] == "owner_menu"

    await db.upsert_user(ADMIN_ID, "admin_bme")
    await db.set_user_language(ADMIN_ID, "en")
    u_adm = FakeUpdate(ADMIN_ID, username="admin_bme", text="/start")
    await start_handlers.start_command(u_adm, ctx)
    assert (await db.get_user_session(ADMIN_ID))["screen"] == "admin_menu"


@pytest.mark.asyncio
async def test_v202_pdf_webapp_unlimited_plans_revenue_toggles_and_locked_design() -> None:
    """v2.0.2 PDF WebApp Design Implementation:
    1. Unlimited custom plan creation (6+ plans, zero cap), quoting by plan_id, & BSC verify against custom plan price.
    2. Real DB revenue totals + 7-day Asia/Dhaka bar chart series on /api/webapp/admin/overview (0.00 when empty).
    3. Owner-only Free access toggles (free_for_everyone, channel_admins_free_enabled, free_trial_enabled).
    4. 2-field PDF Admin Priority Plan submission (subs omitted -> pending for admin review; explicit <5000 still rejected).
    5. Static proof: locked #bme-splash untouched, transparent /webapp/bme_logo.png everywhere (no placeholder logo),
       Binance dark #181A20/#1E2329/#F0B90B theme, 3-tab public nav (payment after Subscribe only), 4-tab admin nav,
       all 19 PDF screens & BN+EN labels present, zero hardcoded fake wallet/username/fee.
    """
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.add_admin(OWNER_ID, ADMIN_ID, "admin_bme")
    await db.upsert_user(USER_A, "trader_a")
    await db.set_user_language(USER_A, "en")

    sub_svc = SubscriptionService(db=db, premium_enabled=True, bot=bot, owner_telegram_id=OWNER_ID)
    verifier = PaymentVerifyService(
        db,
        sub_svc,
        rpc_call=_make_mock_rpc(amount_usdt="18.00", tx_timestamp=NOW_REF - timedelta(minutes=2)),
        receipt_retry_delays=(),
    )
    router = WebAppRouter(
        db=db,
        bot_token=TEST_BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        subscription_service=sub_svc,
        payment_verifier=verifier,
    )

    good_owner = _make_init_data(OWNER_ID, username="owner_bme")
    good_admin = _make_init_data(ADMIN_ID, username="admin_bme")
    good_user = _make_init_data(USER_A, username="trader_a")

    server = HealthServer(HealthState(db=db), host="127.0.0.1", port=0, webapp_router=router)
    port = await server.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as client:
            # 0. Empty DB revenue stats must be exact "0.00" + 7 days (never invented)
            r_ov0 = await client.get("/api/webapp/admin/overview", headers={"X-Telegram-Init-Data": good_owner})
            assert r_ov0.status_code == 200
            st0 = r_ov0.json()["stats"]
            assert st0["total_revenue_usdt"] == "0.00"
            assert len(st0["revenue_last_7_days"]) == 7

            # Configure fee + wallet
            r_cfg = await client.post(
                "/api/webapp/admin/settings",
                headers={"X-Telegram-Init-Data": good_owner},
                json={"monthly_fee_usdt": "10", "payment_wallet": OWNER_WALLET, "support_usernames": ["@bme_ops"]},
            )
            assert r_cfg.status_code == 200

            # 1. Unlimited plan creation: create 6 custom plans -> ZERO cap!
            created_ids: list[str] = []
            for idx in range(1, 7):
                rc = await client.post(
                    "/api/webapp/admin/plans/create",
                    headers={"X-Telegram-Init-Data": good_owner},
                    json={"name": f"Promo {idx}M", "months": idx + 1, "price_usdt": str(18 + idx)},
                )
                assert rc.status_code == 200 and rc.json()["ok"] is True
                created_ids.append(rc.json()["plan"]["id"])
            assert len(created_ids) == 6

            # Create specific 2M $18.00 plan, quote by plan_id, verify payment on-chain!
            r_cp = await client.post(
                "/api/webapp/admin/plans/create",
                headers={"X-Telegram-Init-Data": good_admin},
                json={"name": "2 Months Deal", "months": 2, "price_usdt": "18.00"},
            )
            assert r_cp.status_code == 200
            deal_id = r_cp.json()["plan"]["id"]

            rq = await client.post(
                "/api/webapp/quote",
                headers={"X-Telegram-Init-Data": good_user},
                json={"plan_id": deal_id},
            )
            assert rq.status_code == 200 and rq.json()["required_amount_usdt"] == "18" and rq.json()["days"] == 60

            rv = await client.post(
                "/api/webapp/payment/verify",
                headers={"X-Telegram-Init-Data": good_user},
                json={
                    "sender_wallet": SENDER_WALLET,
                    "tx_hash": "0x" + "9" * 64,
                    "months": 2,
                    "plan_id": deal_id,
                },
            )
            assert rv.status_code == 200 and rv.json()["ok"] is True and rv.json()["days_granted"] == 60
            assert rv.json()["subscription"]["starts_dhaka_en"] is not None
            assert rv.json()["subscription"]["total_days"] == 60

            # Revenue stats now reflect exact 18.00 USDT!
            r_ov1 = await client.get("/api/webapp/admin/overview", headers={"X-Telegram-Init-Data": good_owner})
            assert r_ov1.status_code == 200
            assert r_ov1.json()["stats"]["total_revenue_usdt"] == "18.00"
            assert sum(Decimal(d["amount_usdt"]) for d in r_ov1.json()["stats"]["revenue_last_7_days"]) == Decimal("18.00")

            # Delete a custom plan cleanly
            rd = await client.post(
                "/api/webapp/admin/plans/delete",
                headers={"X-Telegram-Init-Data": good_owner},
                json={"plan_id": created_ids[0]},
            )
            assert rd.status_code == 200 and len(rd.json()["custom_plans"]) == 6

            # 2. Owner-only free access toggles
            r_adm_tog = await client.post(
                "/api/webapp/admin/settings",
                headers={"X-Telegram-Init-Data": good_admin},
                json={"free_for_everyone": True},
            )
            assert r_adm_tog.status_code == 403 and r_adm_tog.json()["error"] == "owner_only_setting"

            r_own_tog = await client.post(
                "/api/webapp/admin/settings",
                headers={"X-Telegram-Init-Data": good_owner},
                json={"free_for_everyone": True, "free_trial_enabled": True, "channel_admins_free_enabled": True},
            )
            assert r_own_tog.status_code == 200
            assert r_own_tog.json()["settings"]["free_for_everyone"] is True
            assert await sub_svc.has_feature_access(USER_B, "binance_internal", now_utc=NOW_REF) is True

            # 3. 2-field PDF Channel Admin submission (live Telegram member count >= 3,000 verified)
            bot.channel_member_counts["my_signals_bd"] = 4500
            r_ch2 = await client.post(
                "/api/webapp/channel-admin/apply",
                headers={"X-Telegram-Init-Data": good_user},
                json={"contact_username": "@trader_a", "channel_link": "https://t.me/my_signals_bd"},
            )
            assert r_ch2.status_code == 200
            assert r_ch2.json()["application"]["status"] == "pending"
            assert r_ch2.json()["application"]["subs"] == 4500

            # 4. Static HTML fidelity & security checks
            html = (await client.get("/webapp")).text
            for must_have in (
                'id="bme-splash"',
                "@keyframes bmeDotWave",
                f'src="/webapp/bme_logo.png?v={BOT_VERSION}"',
                "--bg: #181A20;",
                "--card: #1E2329;",
                "--yellow: #F0B90B;",
                "BROWSER RESTRICTED",
                "Admin Priority Plan",
                "অ্যাডমিন প্রায়োরিটি প্ল্যান",
                "Free vs Premium",
                "ফ্রি বনাম প্রিমিয়াম",
                "Pay with USDT",
                "USDT দিয়ে পেমেন্ট",
                "Verifying payment",
                "Payment verified",
                "Verification failed",
                "Go to Profile",
                'id="page-profile"',
                'id="page-channels"',
                "Revenue · last 7 days",
                "Pending channel applications",
                "Create as many plans as you need. There is no limit.",
                '["plans", "advisor", "support", "profile"]',
                '["admin", "users", "channels", "advisor", "settings"]',
            ):
                assert must_have in html, f"Missing PDF WebApp element: {must_have!r}"
            # Never hardcode fake support admins from PDF mockup!
            for fake_pdf_token in ("@bme_admin", "@bme_payments", "@bme_help", "0xA11CE", "8,940.00"):
                assert fake_pdf_token not in html, f"Hardcoded PDF mockup token {fake_pdf_token!r} leaked into HTML!"
    finally:
        await server.stop()
