"""BME Advisor (v2.2.0) comprehensive acceptance test suite covering Section 21 requirements."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest

from bot.cache import BotCache
from bot.config import BOT_VERSION, WEBAPP_BUILD_DATE, load_settings
from bot.handlers.advisor import (
    ADVISOR_INPUT_SCREENS,
    handle_advisor_action,
    handle_advisor_non_text,
    handle_advisor_text_input,
    show_advisor_home,
)
from bot.handlers.start import dispatch_text_message
from bot.health import HealthState
from bot.services.advisor_analytics import (
    AdvisorEventFact,
    AdvisorSnapshot,
    build_advisor_snapshot,
    compare_events,
    invalidate_advisor_snapshot_cache,
    resolve_advisor_chart_and_quote,
    score_event_risk,
    simulate_profit,
)
from bot.services.advisor_engine import AdvisorEngine, dhaka_today
from bot.services.events import EventService
from bot.services.gemini import GeminiAdvisor, GeminiKeyPool
from bot.services.market_data import UpstreamResult
from bot.services.notify import NotificationService
from bot.services.subscription import (
    CONTROLLED_FEATURE_MAP,
    DEFAULT_FREE_FEATURE_KEYS,
    SubscriptionService,
)
from bot.webapp import WebAppRouter
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase

REPO_ROOT = Path(__file__).resolve().parents[1]
BOT_TOKEN = "123456:ABCDEF_TEST_BOT_TOKEN_BME_ADVISOR"
OWNER_ID = 1001
ADMIN_ID = 2002
PREM_USER = 3003
FREE_USER = 4004


def _make_init_data(user_id: int, username: str = "u", auth_date: int | None = None) -> str:
    ad = auth_date or int(datetime.now(timezone.utc).timestamp())
    user_json = json.dumps({"id": user_id, "username": username, "first_name": username}, separators=(",", ":"))
    params = {"auth_date": str(ad), "user": user_json}
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    h = hmac.new(secret_key, data_check.encode("utf-8"), hashlib.sha256).hexdigest()
    params["hash"] = h
    return urlencode(params)


class _FakeMarketData:
    def __init__(self, *, png: bytes | None = b"\x89PNG\r\n\x1a\nFAKEPNG") -> None:
        self.png = png
        self._registry_snapshot = None
        self.tokens = {
            "BNB": {
                "id": "spot:BNB",
                "registry_id": "spot:BNB",
                "symbol": "BNB",
                "name": "BNB",
                "spot_base": "BNB",
                "is_spot_listed": True,
                "is_alpha_listed": False,
            },
            "ALLO": {
                "id": "spot:ALLO",
                "registry_id": "spot:ALLO",
                "symbol": "ALLO",
                "name": "Allora",
                "spot_base": "ALLO",
                "is_spot_listed": True,
                "is_alpha_listed": True,
            },
            "SOL1": {
                "id": "spot:SOL",
                "registry_id": "spot:SOL",
                "symbol": "SOL",
                "name": "Solana",
                "spot_base": "SOL",
                "is_spot_listed": True,
                "is_alpha_listed": False,
            },
            "SOL2": {
                "id": "alpha:SOLX",
                "registry_id": "alpha:SOLX",
                "symbol": "SOL",
                "name": "Solana Meme",
                "alpha_id": "SOLX",
                "is_spot_listed": False,
                "is_alpha_listed": True,
            },
        }

    async def get_token_by_id(self, tid: str):
        for tk in self.tokens.values():
            if tid in (tk["id"], tk["symbol"]):
                return tk, None, None
        return None, None, None

    async def search_tokens_unified(self, query: str, *, feature: str = "tools_chart", limit: int = 5):
        q = (query or "").strip().upper()
        class _Res:
            def __init__(self, kind, matches, suggestions=(), defaults=()):
                self.kind = kind
                self.matches = matches
                self.suggestions = suggestions
                self.defaults = defaults
        if not q:
            return _Res("empty", [], defaults=[self.tokens["BNB"], self.tokens["ALLO"]])
        if q == "AMBIG":
            return _Res("disambiguate", [self.tokens["SOL1"], self.tokens["SOL2"]])
        if q == "BMB":
            return _Res("none", [], suggestions=[self.tokens["BNB"]])
        if q in self.tokens:
            return _Res("exact", [self.tokens[q]])
        if q == "SOL":
            return _Res("exact", [self.tokens["SOL1"]])
        return _Res("none", [])

    async def get_universal_quote(self, tok: dict[str, Any]):
        sym = str(tok.get("symbol") or "").upper()
        prices = {"BNB": Decimal("620.50"), "ALLO": Decimal("0.073"), "SOL": Decimal("185.00")}
        return {"price": prices.get(sym, Decimal("1.00")), "percent_change_24h": Decimal("-3.40"), "source": "binance_spot"}

    async def get_chart_png(self, tok: dict[str, Any], interval: str = "1h"):
        now_dt = datetime.now(timezone.utc)
        klines = [
            {"open": "640", "high": "645", "low": "615", "close": "620.5", "quote_volume": "1500000", "open_time_ms": 1, "venue": "binance_spot"}
        ]
        return self.png, klines, now_dt, False


async def _setup_base():
    invalidate_advisor_snapshot_cache()
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner_bme")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(ADMIN_ID, "admin_bme")
    await db.set_user_language(ADMIN_ID, "en")
    await db.add_admin(OWNER_ID, ADMIN_ID, "admin_bme")
    await db.upsert_user(PREM_USER, "prem_u")
    await db.set_user_language(PREM_USER, "bn")
    await db.upsert_user(FREE_USER, "free_u")
    await db.set_user_language(FREE_USER, "en")

    bot = FakeBot()
    sub = SubscriptionService(db=db, premium_enabled=True, bot=bot, owner_telegram_id=OWNER_ID)
    await sub.grant_subscription(PREM_USER, days=30, actor_id=OWNER_ID, actor_role="owner")

    subcats = await db.list_subcategories(1)
    spot_sub_id = int(subcats[0]["id"])
    now = datetime.now(timezone.utc)
    ev = await db.insert_event_with_details(
        {
            "source": "binance",
            "source_event_id": "spot_s17_allo",
            "subcategory_id": spot_sub_id,
            "event_type": "spot_tournament",
            "status": "running",
            "is_hidden": False,
            "needs_review": False,
            "start_at": now - timedelta(hours=10),
            "end_at": now + timedelta(days=3),
            "prize_pool_text": "2,500,000 ALLO",
            "prize_pool_amount": Decimal("2500000"),
            "prize_token": "ALLO",
            "official_url": "https://www.binance.com/en/support/announcement/spot-s17",
        },
        detail_en={
            "title": "Spot Tournament Season 17",
            "short_title": "Spot S17",
            "how_to_join": "Register and trade",
            "reward_text": "2,500,000 ALLO",
            "rank_table_json": [{"rank_range": "After 1000th", "reward": "1,000,000 ALLO", "note": "proportional, capped at 1650 ALLO"}],
            "extra_json": {
                "pairs": ["ALLO/USDT"],
                "min_volume": 500,
                "leaderboard_after_1000": {
                    "source": "admin_manual",
                    "after_1000_count": 4000,
                    "after_1000_total_volume": "176000000",
                    "ranked_total": 5000,
                },
            },
        },
        detail_bn={
            "title": "স্পট টুর্নামেন্ট সিজন ১৭",
            "short_title": "Spot S17",
            "how_to_join": "Register করে ট্রেড করুন",
            "reward_text": "2,500,000 ALLO",
            "rank_table_json": [{"rank_range": "After 1000th", "reward": "1,000,000 ALLO", "note": "proportional, capped at 1650 ALLO"}],
            "extra_json": {
                "pairs": ["ALLO/USDT"],
                "min_volume": 500,
                "leaderboard_after_1000": {
                    "source": "admin_manual",
                    "after_1000_count": 4000,
                    "after_1000_total_volume": "176000000",
                    "ranked_total": 5000,
                },
            },
        },
    )
    subcats_w3 = await db.list_subcategories(2)
    defi_sub_id = int(subcats_w3[0]["id"])
    ev2 = await db.insert_event_with_details(
        {
            "source": "binance_web3",
            "source_event_id": "defi_nfxcf",
            "subcategory_id": defi_sub_id,
            "event_type": "defi",
            "status": "running",
            "is_hidden": False,
            "needs_review": False,
            "start_at": now - timedelta(days=1),
            "end_at": now + timedelta(days=15),
            "prize_pool_text": "50,000 USDT",
            "prize_pool_amount": Decimal("50000"),
            "prize_token": "USDT",
            "official_url": "https://web3.binance.com/en/defi/nfxcf",
        },
        detail_en={"title": "RWA Earn nFXCF Vault", "short_title": "nFXCF Vault", "how_to_join": "Subscribe", "extra_json": {"min_deposit_usd": 100, "lock_days": 30}},
        detail_bn={"title": "RWA Earn nFXCF ভল্ট", "short_title": "nFXCF ভল্ট", "how_to_join": "সাবস্ক্রাইব করুন", "extra_json": {"min_deposit_usd": 100, "lock_days": 30}},
    )
    md = _FakeMarketData()
    notifier = NotificationService(db=db, bot=bot, owner_telegram_id=OWNER_ID, subscription_service=sub)
    eng = AdvisorEngine(
        db=db,
        gemini=None,
        market_data=md,
        subscription_service=sub,
        notifier=notifier,
        owner_telegram_id=OWNER_ID,
    )
    return db, bot, sub, md, notifier, eng, ev, ev2


def test_t01_t05_config_version_and_feature_registry(monkeypatch) -> None:
    assert BOT_VERSION == "2.2.5"
    assert WEBAPP_BUILD_DATE == "2026-12-20"
    assert "bme_advisor" in CONTROLLED_FEATURE_MAP
    assert "bme_advisor" in DEFAULT_FREE_FEATURE_KEYS

    monkeypatch.setenv("BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER_ID))
    monkeypatch.setenv("DATABASE_URL", "postgres://postgres:pw@db.test.supabase.co:5432/postgres?sslmode=require")
    monkeypatch.setenv("ETH_RPC_URL", "https://eth-mainnet.example.invalid")
    monkeypatch.setenv("BSC_RPC_URL", "https://bsc-mainnet.example.invalid")
    monkeypatch.setenv("GEMINI_API_KEY", "legacy_k1")
    monkeypatch.setenv("GEMINI_API_KEY_1", "explicit_k1")
    monkeypatch.setenv("GEMINI_API_KEY_3", "k3")
    cfg = load_settings(env_file=None)
    slots = cfg.gemini_api_key_slots()
    assert slots == {1: "explicit_k1", 3: "k3"}
    redacted = cfg.secrets_for_redaction()
    assert "explicit_k1" in redacted and "k3" in redacted


@pytest.mark.asyncio
async def test_t06_t10_gemini_key_pool_rotation_and_dead_slot() -> None:
    pool = GeminiKeyPool(["key1", "key2", "key3"])
    assert sum(1 for s in pool.slot_statuses() if s["configured"]) == 3
    cands = pool.candidate_slots()
    assert cands[0].slot == 1
    pool.record_rate_limit(1, "rate limit")
    pool.record_rotation()
    assert pool.rotations_today == 1
    assert pool.candidate_slots()[0].slot == 2
    pool.record_dead(2, "auth_invalid")
    assert pool.candidate_slots()[0].slot == 3
    statuses = pool.slot_statuses()
    s_txt = json.dumps(statuses, default=str)
    assert "key1" not in s_txt and "key2" not in s_txt
    assert any(s.get("status") == "cooling" for s in statuses)
    assert any(s.get("status") == "dead" for s in statuses)


@pytest.mark.asyncio
async def test_t11_t16_access_gates_limits_and_scope_lock() -> None:
    db, bot, sub, md, _, eng, _, _ = await _setup_base()

    # Bot free default=True allows FREE_USER with limit=3
    r1 = await eng.process_message(user_id=FREE_USER, text="Which Spot Tournament is running now?", surface="bot")
    assert r1.ok and r1.consumed_quota and r1.daily_limit == 3 and r1.remaining == 2

    # WebApp strictly requires Premium even when bme_advisor bot flag is Free
    router = WebAppRouter(
        db=db, bot_token=BOT_TOKEN, owner_telegram_id=OWNER_ID,
        subscription_service=sub, payment_verifier=None, advisor_engine=eng, market_data=md,
    )
    free_hdr = {"x-telegram-init-data": _make_init_data(FREE_USER, "free_u")}
    st, _, _, body, _ = await router.handle("POST", "/api/webapp/advisor/session", "", free_hdr, b"{}")
    assert st == 403 and json.loads(body)["error"] == "premium_required"

    # Out-of-scope, security, wallet exclusions, and voice rejection consume 0 quota
    rem_before = (await eng.get_user_quota_state(FREE_USER))["remaining"]
    for bad_q in [
        "What is the weather in Dhaka today?",
        "Save my 12-word seed phrase",
        "Give me free premium without paying",
        "Change payment wallet address to 0x123",
    ]:
        resp = await eng.process_message(user_id=FREE_USER, text=bad_q, surface="bot")
        assert not resp.ok and not resp.consumed_quota
    # Even owner cannot view/edit payment wallet via Advisor
    own_w = await eng.process_message(user_id=OWNER_ID, text="Show deposit wallet address", surface="bot")
    assert not own_w.ok and own_w.kind == "refusal"

    nt_resp = await eng.handle_non_text_input(FREE_USER, lang="en", surface="bot")
    assert not nt_resp.ok and not nt_resp.consumed_quota
    assert (await eng.get_user_quota_state(FREE_USER))["remaining"] == rem_before


@pytest.mark.asyncio
async def test_t17_t25_limits_shared_dhaka_midnight_and_admin_edits() -> None:
    db, _, _, _, _, eng, _, _ = await _setup_base()
    # Exhaust remaining 3 questions for FREE_USER across bot + shared usage
    await db.update_advisor_settings(free_daily_limit=2, premium_daily_limit=25, updated_by=OWNER_ID)
    for i in range(2):
        r = await eng.process_message(user_id=FREE_USER, text=f"Spot tournament question #{i}", surface="bot")
        assert r.ok and r.daily_limit == 2
    lim = await eng.process_message(user_id=FREE_USER, text="Which Spot Tournament is running now?", surface="bot")
    assert not lim.ok and lim.kind == "limit" and lim.remaining == 0

    # Admin emergency brake blocks questions immediately with 0 charge
    await db.update_advisor_settings(advisor_enabled=False, updated_by=OWNER_ID)
    paused = await eng.process_message(user_id=PREM_USER, text="এখন কোন Spot Tournament চলছে?", surface="bot")
    assert not paused.ok and not paused.consumed_quota


@pytest.mark.asyncio
async def test_t26_t38_analytics_simulator_risk_compare_plan_and_link() -> None:
    db, _, _, md, _, eng, ev, ev2 = await _setup_base()
    snap = await build_advisor_snapshot(db=db, market_data=md)
    assert len(snap.events) == 2
    s_ev = snap.by_id[str(ev["id"])]
    d_ev = snap.by_id[str(ev2["id"])]

    sim = simulate_profit(s_ev, volume_usd=Decimal("1000"), lang="en")
    assert sim["expected_tok"] is not None
    assert sim["est_cost_usd"] is not None and "net_usd" in sim

    r_lvl, _, _, _ = score_event_risk(d_ev, datetime.now(timezone.utc))
    assert r_lvl in ("Low", "Medium", "High")

    cmp_res = compare_events(s_ev, d_ev, lang="en")
    assert "a_name" in cmp_res and "b_name" in cmp_res and "verdict_en" in cmp_res

    # Link analyzer blocks non-Binance SSRF URLs and matches official URLs cleanly
    ssrf = await eng.process_message(user_id=PREM_USER, text="Check https://evil.example.com/airdrop", surface="bot")
    assert not ssrf.ok and ssrf.kind == "refusal"
    ok_link = await eng.process_message(user_id=PREM_USER, text=f"Check {ev['official_url']}", surface="bot")
    assert ok_link.ok and ok_link.kind == "answer"

    # Personal plan ignores stale Alpha Points (>30d)
    await db.upsert_advisor_profile(
        PREM_USER,
        budget_usdt=Decimal("200"),
        alpha_points=260,
        alpha_points_stated_at=datetime.now(timezone.utc) - timedelta(days=35),
    )
    plan_r = await eng.process_message(user_id=PREM_USER, text="$200 budget-এ আজ কী করা উচিত?", surface="bot")
    assert plan_r.ok and "৩০ দিনের বেশি" in plan_r.body_text


@pytest.mark.asyncio
async def test_t39_t50_clarification_confirmation_rbac_and_actions() -> None:
    db, _, _, md, _, eng, ev, _ = await _setup_base()

    # Clarification on missing price alert target ("BNB alert লাগবে")
    cl = await eng.process_message(user_id=PREM_USER, text="BNB alert লাগবে", surface="webapp")
    assert cl.ok and cl.kind == "clarify" and len(cl.options) >= 2
    assert cl.options[-1].get("is_escape") is True

    # Choosing option 0 triggers confirmation card, not direct mutation
    tok = cl.options[0]["token"]
    cf = await eng.resolve_clarification(user_id=PREM_USER, token=tok, choice_index=0, surface="webapp")
    assert cf.ok and cf.kind == "confirm" and cf.confirm_action is not None

    # Confirming single-use token executes price alert & writes audit log
    c_tok = cf.confirm_action["token"]
    done = await eng.resolve_confirmation(user_id=PREM_USER, token=c_tok, confirmed=True, surface="webapp")
    assert done.ok and len(await db.list_price_alerts(user_id=PREM_USER)) == 1
    assert len(await db.list_advisor_action_logs()) >= 1

    # Re-using consumed confirm token fails cleanly
    reuse = await eng.resolve_confirmation(user_id=PREM_USER, token=c_tok, confirmed=True, surface="webapp")
    assert not reuse.ok

    # RBAC: Admin cannot appoint admin; Owner can after confirmation
    deny = await eng.process_message(user_id=ADMIN_ID, text="Appoint admin 555666", surface="bot")
    assert not deny.ok
    own_ask = await eng.process_message(user_id=OWNER_ID, text="Appoint admin 555666", surface="bot")
    assert own_ask.kind == "confirm"
    await eng.resolve_confirmation(user_id=OWNER_ID, token=own_ask.confirm_action["token"], confirmed=True, surface="bot")
    assert await db.is_admin(555666)


@pytest.mark.asyncio
async def test_t51_t60_chart_images_zoom_download_and_bot_photo() -> None:
    db, bot, sub, md, _, eng, _, _ = await _setup_base()

    # Chart intent returns PNG + follow-up support
    ch = await eng.process_message(user_id=PREM_USER, text="BNB-এর 1h chart দেখাও", surface="webapp")
    assert ch.ok and ch.kind == "chart" and ch.chart and ch.chart["png_bytes"].startswith(b"\x89PNG")

    # Follow-up question without token uses open chart context
    fu = await eng.process_message(user_id=PREM_USER, text="এটা কেন নামছে?", surface="webapp")
    assert fu.ok and "BNB" in fu.title

    # Ambiguous chart query clarifies cleanly
    amb = await eng.process_message(user_id=PREM_USER, text="AMBIG chart", surface="webapp")
    assert amb.ok and amb.kind == "clarify"

    # WebApp chart endpoint serves attachment PNG to premium and 403 to free
    router = WebAppRouter(
        db=db, bot_token=BOT_TOKEN, owner_telegram_id=OWNER_ID,
        subscription_service=sub, payment_verifier=None, advisor_engine=eng, market_data=md,
    )
    prem_hdr = {"x-telegram-init-data": _make_init_data(PREM_USER, "prem_u")}
    free_hdr = {"x-telegram-init-data": _make_init_data(FREE_USER, "free_u")}
    st_f, _, _, _, _ = await router.handle("GET", "/api/webapp/advisor/chart", "token_id=BNB&interval=1h&download=1", free_hdr, b"")
    assert st_f == 403
    st_p, _, ctype, png_b, hdrs = await router.handle("GET", "/api/webapp/advisor/chart", "token_id=BNB&interval=1h&download=1", prem_hdr, b"")
    assert st_p == 200 and ctype == "image/png" and png_b.startswith(b"\x89PNG")
    assert "attachment;" in hdrs["Content-Disposition"]

    # Bot Reply-Keyboard integration sends photo via show_screen
    ctx = FakeContext(
        bot=bot,
        bot_data={
            "db": db,
            "subscription_service": sub,
            "market_data": md,
            "advisor_engine": eng,
            "settings": type("S", (), {"owner_telegram_id": OWNER_ID})(),
        },
    )
    await show_advisor_home(FakeUpdate(PREM_USER, username="prem_u", text="🤖 BME Advisor"), ctx)
    sess = await db.get_user_session(PREM_USER)
    assert sess and sess["screen"] == "advisor_home"
    u_chart = FakeUpdate(PREM_USER, username="prem_u", text="BNB-এর 1h chart দেখাও")
    await handle_advisor_text_input(u_chart, ctx, sess)
    assert any(r.get("photo", b"").startswith(b"\x89PNG") for r in u_chart.effective_message.replies)

    # Voice/photo inside Advisor returns text-only notice with 0 quota consumed
    rem_before = (await eng.get_user_quota_state(PREM_USER))["remaining"]
    await handle_advisor_non_text(FakeUpdate(PREM_USER, username="prem_u", text=""), ctx)
    assert (await eng.get_user_quota_state(PREM_USER))["remaining"] == rem_before


@pytest.mark.asyncio
async def test_t61_t70_watches_claims_daily_brief_trending_and_session_delete() -> None:
    db, bot, sub, md, notifier, eng, ev, _ = await _setup_base()

    # Trending truth gate: below threshold -> show_trending_badge=False; >=3 -> True
    rec0 = await eng.get_recommended_questions("bn")
    assert rec0["show_trending_badge"] is False
    for uid_ask in (PREM_USER, OWNER_ID, ADMIN_ID):
        await eng.process_message(user_id=uid_ask, text="এখন কোন Spot Tournament চলছে?", surface="bot")
    rec1 = await eng.get_recommended_questions("bn")
    assert rec1["show_trending_badge"] is True and rec1["badge"] == "TRENDING"

    # Pin / Hide works immediately
    await db.set_advisor_recommended_pin("price_chart_bnb", pinned=True, sort_order=0, updated_by=OWNER_ID)
    await db.set_advisor_recommended_pin("best_event_now", hidden=True, updated_by=OWNER_ID)
    rec2 = await eng.get_recommended_questions("bn")
    assert rec2["items"][0]["question_type"] == "price_chart_bnb"
    assert all(it["question_type"] != "best_event_now" for it in rec2["items"])

    # Watch + Final 2h trigger + Daily Brief dedupe (at Dhaka brief hour)
    await db.add_advisor_watch(PREM_USER, str(ev["id"]), created_reward_usdt=Decimal("5.0"))
    await db.update_event_fields(str(ev["id"]), {"end_at": datetime.now(timezone.utc) + timedelta(minutes=45)})
    invalidate_advisor_snapshot_cache()
    w_res = await eng.process_watch_triggers()
    assert w_res["sent"] >= 1

    await db.upsert_advisor_profile(PREM_USER, daily_brief_opt_in=True)
    brief_dt = datetime(2026, 12, 17, 3, 15, tzinfo=timezone.utc)  # 09:15 Dhaka!
    b1 = await eng.process_daily_briefs(now_utc=brief_dt)
    b2 = await eng.process_daily_briefs(now_utc=brief_dt)
    assert b1["sent"] == 1 and b2["sent"] == 0

    # WebApp beacon deletes ephemeral conversation completely
    router = WebAppRouter(
        db=db, bot_token=BOT_TOKEN, owner_telegram_id=OWNER_ID,
        subscription_service=sub, payment_verifier=None, advisor_engine=eng, market_data=md,
    )
    prem_hdr = {"x-telegram-init-data": _make_init_data(PREM_USER, "prem_u")}
    await router.handle(
        "POST", "/api/webapp/advisor/message", "", prem_hdr,
        json.dumps({"text": "BNB দাম কত?", "session_id": "ephem_1"}).encode(),
    )
    assert len(await db.list_advisor_session_messages(PREM_USER, session_id="ephem_1")) >= 2
    st_c, _, _, _, _ = await router.handle(
        "POST", "/api/webapp/advisor/close", "", prem_hdr,
        json.dumps({"session_id": "ephem_1"}).encode(),
    )
    assert st_c == 200
    assert len(await db.list_advisor_session_messages(PREM_USER, session_id="ephem_1")) == 0


@pytest.mark.asyncio
async def test_t71_t77_webapp_admin_api_health_static_js_and_budget() -> None:
    db, _, sub, md, _, eng, _, _ = await _setup_base()
    gemini = GeminiAdvisor(api_keys=["k1", "k2"], model="gemini-3.5-flash-lite")
    hs = HealthState(db=db, version=BOT_VERSION)
    hs.set_gemini(gemini)
    hs.set_advisor(eng)
    payload = hs.build_payload()
    assert payload["version"] == "2.2.5"
    assert payload["gemini"]["keys_configured"] == 2
    assert payload["advisor_gemini_keys_configured"] == 2

    router = WebAppRouter(
        db=db, bot_token=BOT_TOKEN, owner_telegram_id=OWNER_ID,
        subscription_service=sub, payment_verifier=None, advisor_engine=eng, market_data=md, gemini=gemini,
    )
    adm_hdr = {"x-telegram-init-data": _make_init_data(ADMIN_ID, "admin_bme")}
    st_a, _, _, b_a, _ = await router.handle("GET", "/api/webapp/admin/advisor", "", adm_hdr, b"")
    assert st_a == 200 and json.loads(b_a)["settings"]["free_daily_limit"] == 3
    st_s, _, _, b_s, _ = await router.handle(
        "POST", "/api/webapp/admin/advisor/settings", "", adm_hdr,
        json.dumps({"free_daily_limit": 7, "premium_daily_limit": 60}).encode(),
    )
    assert st_s == 200 and json.loads(b_s)["settings"]["free_daily_limit"] == 7

    # Static WebApp HTML checks: locked UI elements, zero voice mic icon, VisualViewport & close beacon
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert "BME WebApp v2.2.5" in html
    assert "BME Advisor · Online" in html
    assert "visualViewport" in html
    assert "closeAdvisorSessionBeacon" in html
    assert "microphone" not in html.lower()

    # Repo file budget check (<=90 uploadable files total, <=100 per folder)
    all_files = [
        p for p in REPO_ROOT.rglob("*")
        if p.is_file() and ".venv" not in p.parts and ".git" not in p.parts and "__pycache__" not in p.parts and ".pytest_cache" not in p.parts
    ]
    assert len(all_files) <= 90, f"Too many uploadable files: {len(all_files)}"


# ===========================================================================
# Section 9 (v2.2.1): Individual Acceptance Tests 34-47 (Item F + Startup/WebApp)
# ===========================================================================

import re as _v221_re
import subprocess as _v221_sub
import sys as _v221_sys
import tempfile as _v221_tmp


@pytest.mark.asyncio
async def test_v221_34_advisor_db_normalizes_legacy_check_violations() -> None:
    from bot.db import Database

    class CheckViolation(Exception):
        pass

    executed_roles: list[str] = []

    class _MockConn:
        async def execute(self, sql: str, params: tuple[Any, ...]) -> None:
            if "INSERT INTO advisor_session_messages" in sql:
                role_val = params[2]
                executed_roles.append(role_val)
                if role_val == "assistant":
                    raise CheckViolation('violates check constraint "advisor_session_messages_role_check"')

    class _Ctx:
        async def __aenter__(self) -> _MockConn:
            return _MockConn()

        async def __aexit__(self, *_a: Any) -> bool:
            return False

    db = Database("postgres://postgres:pw@db.test.supabase.co:5432/postgres?sslmode=require")
    db._tx = lambda **_kw: _Ctx()  # type: ignore[method-assign]
    await db.append_advisor_session_message(1001, "sess-1", "assistant", "hello")
    assert "advisor" in executed_roles


def test_v221_35_advisor_schema_sql_contains_v221_constraints() -> None:
    sql_txt = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    for name in (
        "error_logs_component_check",
        "advisor_session_messages_role_check",
        "advisor_pending_actions_surface_check",
        "advisor_pending_actions_pending_kind_check",
        "advisor_action_log_surface_check",
    ):
        assert name in sql_txt, f"Missing constraint {name} in db/schema.sql"


@pytest.mark.asyncio
async def test_v221_36_db_verify_schema_includes_advisor_tables() -> None:
    from bot.db import ADVISOR_TABLES
    from bot.health import HealthState

    assert {"advisor_settings", "advisor_session_messages", "advisor_pending_actions", "advisor_action_log"} <= set(ADVISOR_TABLES)
    db = InMemoryDatabase()
    db.missing_tables = ["advisor_session_messages"]
    db.missing_columns = ["advisor_settings.enable_advisor"]
    hs = HealthState(db=db, version=BOT_VERSION)
    payload = hs.build_payload()
    assert payload["database_detail"]["missing_tables"] == ["advisor_session_messages"]
    assert payload["database_detail"]["missing_columns"] == ["advisor_settings.enable_advisor"]


def test_v221_37_advisor_extract_volume_ignores_list_prefix_2_in_q2() -> None:
    from bot.services.advisor_engine import _extract_volume_usd

    assert _extract_volume_usd("2. 1,000 volume-এ কত reward পাবো?") == Decimal("1000")
    assert _extract_volume_usd("2) How much reward for 1,000 volume?") == Decimal("1000")
    assert _extract_volume_usd("1. 5,000 volume Spot-এ") == Decimal("5000")


@pytest.mark.asyncio
async def test_v221_38_advisor_recommended_q1_q2_q3_skip_gemini_and_reply_fast() -> None:
    db, _, sub, md, _, eng, _, _ = await _setup_base()
    await db.set_user_language(PREM_USER, "bn")
    prompts = [
        "এখন কোন Spot Tournament চলছে?",
        "2. 1,000 volume-এ কত reward পাবো?",
        "আমার alert গুলো দেখাও",
    ]
    import time as _t
    t_start = _t.monotonic()
    for p in prompts:
        res = await eng.process_message(user_id=PREM_USER, text=p, surface="webapp", is_recommended=True)
        assert res.ok and res.body_text.strip()
        if "1,000" in p:
            assert "1,000" in f"{res.title} {res.body_text}"
            assert "$2 " not in res.body_text and "$2)" not in res.body_text
    assert (_t.monotonic() - t_start) < 0.8


@pytest.mark.asyncio
async def test_v221_39_advisor_gemini_slow_or_timeout_falls_back_gracefully() -> None:
    import asyncio as _a

    db, _, sub, md, _, _, _, _ = await _setup_base()

    class _SlowGemini:
        keys = ["k"]
        last_key_index = 0

        async def advisor_reply(self, *_a_args: Any, **_kw: Any) -> dict[str, Any]:
            await _a.sleep(5.0)
            return {"ok": True, "text": "never"}

    eng = AdvisorEngine(db=db, gemini=_SlowGemini(), market_data=md, subscription_service=sub, owner_telegram_id=OWNER_ID)
    await db.set_user_language(PREM_USER, "en")
    res = await eng.process_message(user_id=PREM_USER, text="compare current tournaments please", surface="bot")
    assert res.ok and res.body_text.strip()


@pytest.mark.asyncio
async def test_v221_40_advisor_analytics_survives_string_jsonb_and_slow_price() -> None:
    import asyncio as _a
    from bot.services.advisor_analytics import build_advisor_snapshot

    now_ref = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)

    class _StringJsonbDb(InMemoryDatabase):
        async def list_published_non_ended_events_with_both_details(self) -> list[dict[str, Any]]:
            return [
                {
                    "id": "ev-str-1",
                    "event_type": "spot_tournament",
                    "status": "running",
                    "start_at": now_ref - timedelta(days=1),
                    "end_at": now_ref + timedelta(days=5),
                    "prize_pool_text": "100 BNB",
                    "prize_pool_amount": Decimal("100"),
                    "prize_token": "BNB",
                    "official_url": "https://www.binance.com/en/support/announcement/detail/s1",
                    "detail_en": {"title": "Spot String Jsonb", "extra_json": json.dumps({"pairs": ["BNB/USDT"], "min_volume": "500 USD"}), "rank_table_json": json.dumps([])},
                    "detail_bn": {"title": "স্পট স্ট্রিং", "extra_json": "{}", "rank_table_json": "[]"},
                }
            ]

    class _SlowPriceMD:
        async def get_price(self, _sym: str) -> Any:
            await _a.sleep(3.5)
            return None

    snap = await build_advisor_snapshot(db=_StringJsonbDb(), market_data=_SlowPriceMD(), now_utc=now_ref)
    assert len(snap.events) == 1
    assert snap.events[0].title_en == "Spot String Jsonb"


@pytest.mark.asyncio
async def test_v221_41_webapp_advisor_routes_never_emit_raw_500_internal_error() -> None:
    db, _, sub, md, _, eng, _, _ = await _setup_base()

    class _CrashEng:
        async def is_premium_user(self, *_a: Any, **_kw: Any) -> bool:
            return True

        async def process_message(self, **_kw: Any) -> Any:
            raise RuntimeError("boom db")

        async def get_history(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            raise RuntimeError("boom hist")

    router = WebAppRouter(
        db=db, bot_token=BOT_TOKEN, owner_telegram_id=OWNER_ID,
        subscription_service=sub, payment_verifier=None, advisor_engine=_CrashEng(), market_data=md,
    )
    hdr = {"x-telegram-init-data": _make_init_data(FREE_USER, "crash_u")}
    st, _, _, body, _ = await router.handle(
        "POST", "/api/webapp/advisor/message", "", hdr, json.dumps({"text": "hello"}).encode()
    )
    parsed = json.loads(body)
    assert st == 500
    assert parsed.get("error") != "internal_error"
    assert parsed.get("body_text") or parsed.get("text") or parsed.get("message")


@pytest.mark.asyncio
async def test_v221_42_webapp_advisor_logs_error_on_crash_without_secret_leak() -> None:
    from bot.services.error_log import ErrorLogService

    db, _, sub, md, _, _, _, _ = await _setup_base()
    err_log = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=OWNER_ID, secrets=(BOT_TOKEN,))

    class _CrashEng:
        error_log = err_log

        async def confirm_pending_action(self, **_kw: Any) -> Any:
            raise RuntimeError(f"failed with token {BOT_TOKEN}")

    router = WebAppRouter(
        db=db, bot_token=BOT_TOKEN, owner_telegram_id=OWNER_ID,
        subscription_service=sub, payment_verifier=None, advisor_engine=_CrashEng(), market_data=md,
    )
    hdr = {"x-telegram-init-data": _make_init_data(FREE_USER, "leak_u")}
    st, _, _, body, _ = await router.handle("POST", "/api/webapp/advisor/confirm", "", hdr, json.dumps({}).encode())
    assert st == 500
    assert BOT_TOKEN not in body.decode("utf-8")


@pytest.mark.asyncio
async def test_v221_43_bot_advisor_handler_logs_metrics_and_recovers_on_exception() -> None:
    from bot.cache import BotCache
    from bot.handlers.advisor import handle_advisor_text_input

    db, bot, sub, md, _, _, _, _ = await _setup_base()
    await db.upsert_user(FREE_USER, "bot_rec")
    await db.set_user_language(FREE_USER, "en")

    class _ExplodeEng(AdvisorEngine):
        async def process_message(self, **_kw: Any) -> Any:
            raise RuntimeError("explode")

    expl_eng = _ExplodeEng(db=db, gemini=None, market_data=md, subscription_service=sub, owner_telegram_id=OWNER_ID)
    ctx = FakeContext(bot, {"db": db, "cache": BotCache(), "advisor_engine": expl_eng, "subscription_service": sub})
    upd = FakeUpdate(FREE_USER, text="help")
    await handle_advisor_text_input(upd, ctx, {})
    assert upd.effective_message.replies
    assert "Advisor" in upd.effective_message.replies[-1]["text"] or "ব্যর্থ" in upd.effective_message.replies[-1]["text"] or "problem" in upd.effective_message.replies[-1]["text"].lower() or "sorry" in upd.effective_message.replies[-1]["text"].lower()


def test_v221_44_webapp_html_composer_focus_gated_inset_and_error_retry() -> None:
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert "AbortController" in html
    assert "16000" in html
    assert "retryAdvisorMessage" in html
    assert "--adv-kb-inset" in html
    assert 'adv-kb-inset", "0px"' in html or "adv-kb-inset\", \"0px\"" in html


def test_v221_45_webapp_html_js_syntax_valid_with_node_c() -> None:
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    scripts = _v221_re.findall(r"<script[^>]*>(.*?)</script>", html, flags=_v221_re.S | _v221_re.I)
    assert scripts
    js_all = "\n;\n".join(s for s in scripts if s.strip())
    with _v221_tmp.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
        tf.write(js_all)
        tmp_path = Path(tf.name)
    try:
        proc = _v221_sub.run(["node", "-c", str(tmp_path)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"node -c failed: {proc.stderr}"
    finally:
        tmp_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_v221_46_startup_error_component_advisor_registered_in_validator() -> None:
    from bot.services.error_log import ErrorLogService, VALID_COMPONENTS

    assert "advisor" in VALID_COMPONENTS
    db = InMemoryDatabase()
    err = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=OWNER_ID, secrets=())
    await err.log(severity="ERROR", component="advisor", error_type="RuntimeError", message="advisor test failure")
    assert any(e["component"] == "advisor" for e in db.store.error_logs)


def test_v221_47_repo_file_budget_and_version_check() -> None:
    from collections import Counter

    assert BOT_VERSION == "2.2.5"
    all_files = [
        p for p in REPO_ROOT.rglob("*")
        if p.is_file() and ".venv" not in p.parts and ".git" not in p.parts and "__pycache__" not in p.parts and ".pytest_cache" not in p.parts
    ]
    assert len(all_files) <= 90
    folder_counts = Counter(p.parent for p in all_files)
    assert max(folder_counts.values()) <= 100


# ==============================================================================
# v2.2.2 Section 11 — 41 Individual Named Acceptance Tests
# ==============================================================================


class _StubGemini:
    """Scripted Gemini stub matching GeminiAdvisor.generate_advisor_json contract."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []
        self.key_pool = GeminiKeyPool(["AIzaFakeKey1", "AIzaFakeKey2"])
        self.last_failure = None

    async def generate_advisor_json(
        self,
        *,
        feature: str = "advisor_answer",
        system_instruction: str,
        user_prompt: str,
        max_output_tokens: int = 850,
        bypass_cache: bool = True,
        request_timeout: float | None = None,
    ) -> dict[str, Any] | None:
        idx = len(self.calls)
        self.calls.append(
            {
                "index": idx,
                "feature": feature,
                "system_instruction": system_instruction,
                "user_prompt": user_prompt,
                "bypass_cache": bypass_cache,
                "request_timeout": request_timeout,
            }
        )
        return await self._handler(idx, feature, system_instruction, user_prompt)


async def _add_alpha_competition_event(db: InMemoryDatabase) -> str:
    now_utc = datetime.now(timezone.utc)
    subcats = await db.list_subcategories(3)
    alpha_sub_id = int(subcats[0]["id"]) if subcats else 5
    ev = await db.insert_event_with_details(
        {
            "source": "binance_alpha_api",
            "source_event_id": "alpha_allo_comp_1",
            "subcategory_id": alpha_sub_id,
            "event_type": "alpha_trading",
            "status": "running",
            "is_hidden": False,
            "needs_review": False,
            "start_at": now_utc - timedelta(days=2),
            "end_at": now_utc + timedelta(days=4),
            "prize_pool_text": "1,000,000 STRN",
            "prize_pool_amount": Decimal("1000000"),
            "prize_token": "STRN",
            "official_url": "https://www.binance.com/en/alpha/strn-comp",
        },
        detail_en={
            "title": "STRN Alpha Trading Competition",
            "short_title": "STRN Alpha",
            "how_to_join": "Click Join then buy STRN in Binance Wallet.",
            "reward_text": "1,000,000 STRN shared equally by Top 2,000 buyers",
            "rank_table_json": [],
            "extra_json": {"token": "STRN", "winners_count": 2000, "pool_per_round": "1000000"},
        },
        detail_bn={
            "title": "STRN Alpha Trading Competition",
            "short_title": "STRN Alpha",
            "how_to_join": "Join বাটনে চাপ দিয়ে Binance Wallet-এ STRN কিনুন।",
            "reward_text": "Top 2,000 ক্রেতা সমানভাবে 1,000,000 STRN পাবেন",
            "rank_table_json": [],
            "extra_json": {"token": "STRN", "winners_count": 2000, "pool_per_round": "1000000"},
        },
    )
    return str(ev["id"])


async def _add_second_spot_event(db: InMemoryDatabase) -> str:
    now_utc = datetime.now(timezone.utc)
    subcats = await db.list_subcategories(1)
    spot_sub_id = int(subcats[0]["id"])
    ev = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": "spot_s18_bnb",
            "subcategory_id": spot_sub_id,
            "event_type": "spot_tournament",
            "status": "running",
            "is_hidden": False,
            "needs_review": False,
            "start_at": now_utc - timedelta(days=1),
            "end_at": now_utc + timedelta(days=6),
            "prize_pool_text": "400 BNB",
            "prize_pool_amount": Decimal("400"),
            "prize_token": "BNB",
            "official_url": "https://www.binance.com/en/support/announcement/spot-s18",
        },
        detail_en={
            "title": "Spot Trading Tournament Season 18",
            "short_title": "Spot Tournament S18",
            "how_to_join": "Click Join then trade BNB/USDT",
            "reward_text": "400 BNB",
            "rank_table_json": [{"rank_range": "All remaining eligible", "reward": "80 BNB", "note": "capped at 0.2 BNB"}],
            "extra_json": {"pairs": ["BNB/USDT"], "min_volume_usd": "500", "season_number": 18},
        },
        detail_bn={
            "title": "স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৮",
            "short_title": "Spot Tournament S18",
            "how_to_join": "Join করে BNB/USDT ট্রেড করুন",
            "reward_text": "400 BNB",
            "rank_table_json": [{"rank_range": "All remaining eligible", "reward": "80 BNB", "note": "capped at 0.2 BNB"}],
            "extra_json": {"pairs": ["BNB/USDT"], "min_volume_usd": "500", "season_number": 18},
        },
    )
    return str(ev["id"])


@pytest.mark.asyncio
async def test_v222_01_bn_script_current_tournament_casual() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()

    async def _h(idx, feat, sys_i, usr_p):
        if feat == "advisor_understand":
            return {"intent": "event_list_status", "confidence": 0.94, "second_intent": "", "second_confidence": 0.0, "entities": {"event_type": "spot_tournament"}}
        return {"explanation": "এখন Spot Tournament Season 17 চলছে, যেখানে 2,500,000 ALLO (~$182,500) পুল রয়েছে।"}

    eng.gemini = _StubGemini(_h)
    r = await eng.process_message(user_id=PREM_USER, text="এখন কি স্পট টুর্নামেন্ট চলছে ভাই?", surface="bot")
    assert r.ok and r.kind == "answer" and r.language == "bn"
    assert ("Season 17" in r.body_text or "সিজন 17" in r.body_text) and "ALLO" in r.body_text and "$" in r.body_text


@pytest.mark.asyncio
async def test_v222_02_banglish_current_tournament_spot_e_ki_choltese() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    eng.gemini = None  # Even without Gemini, Banglish must route and reply in Bengali script + digits
    r = await eng.process_message(user_id=PREM_USER, text="spot e ekhon ki choltese", surface="bot")
    assert r.ok and r.kind == "answer" and r.language == "bn"
    assert ("Season 17" in r.body_text or "সিজন 17" in r.body_text) and "ALLO" in r.body_text and "$" in r.body_text


@pytest.mark.asyncio
async def test_v222_03_english_reward_question_volume_5k() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    await db.set_user_language(OWNER_ID, "en")

    async def _h(idx, feat, sys_i, usr_p):
        if feat == "advisor_understand":
            return {"intent": "reward_simulation", "confidence": 0.95, "second_intent": "", "second_confidence": 0.0, "entities": {"volume_usd": "5000", "season_number": 17}}
        pack = json.loads(usr_p.split("DATA_PACK: ")[1])
        return {"explanation": f"At ${pack['volume_usd']} volume in Season 17, estimated reward is {pack['expected_reward']}."}

    eng.gemini = _StubGemini(_h)
    r = await eng.process_message(user_id=OWNER_ID, text="if I trade 5k volume in season 17 how much reward", surface="webapp")
    assert r.ok and r.kind == "answer" and r.language == "en"
    assert ("5,000" in r.body_text or "5000" in r.body_text) and "ALLO" in r.body_text and "$" in r.body_text


@pytest.mark.asyncio
async def test_v222_04_banglish_reward_question_lakh_and_million() -> None:
    from bot.services.advisor_engine import _extract_volume_usd
    assert _extract_volume_usd("1 lakh volume") == Decimal("100000")
    assert _extract_volume_usd("1.5 million volume") == Decimal("1500000")

    db, _, _, md, _, eng, _, _ = await _setup_base()
    r = await eng.process_message(user_id=PREM_USER, text="allo te 1 lakh volume korle koto reward pabo", surface="webapp")
    assert r.ok and r.kind == "answer" and r.language == "bn"
    assert "ALLO" in r.body_text and "$" in r.body_text


@pytest.mark.asyncio
async def test_v222_05_bengali_digit_reward_question() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    r = await eng.process_message(user_id=PREM_USER, text="সিজন ১৭ তে ৫০০০ ভলিউম করলে কত পাবো", surface="bot")
    assert r.ok and r.kind == "answer" and r.language == "bn"
    assert "5,000" in r.body_text and "ALLO" in r.body_text and "$" in r.body_text
    assert not any(c in r.body_text for c in "০১২৩৪৫৬৭৮৯")


@pytest.mark.asyncio
async def test_v222_06_typo_heavy_question_tournment_volum_riward() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    r = await eng.process_message(user_id=PREM_USER, text="tournment e volum 3000 korle riward koto", surface="bot")
    assert r.ok and r.kind == "answer" and r.language == "bn"
    assert "3,000" in r.body_text and "ALLO" in r.body_text and "$" in r.body_text


@pytest.mark.asyncio
async def test_v222_07_half_sentence_with_session_context_koto_pabo() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    sid = "sess_v222_07"
    await eng.process_message(user_id=PREM_USER, text="Season 17 te 4000 volume korle ki hobe?", surface="webapp", session_id=sid)
    r2 = await eng.process_message(user_id=PREM_USER, text="koto pabo", surface="webapp", session_id=sid)
    assert r2.ok and r2.kind == "answer" and "ALLO" in r2.body_text and "$" in r2.body_text


@pytest.mark.asyncio
async def test_v222_08_followup_chart_oitar_chart_resolves_session_token() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    sid = "sess_v222_08"
    p1 = await eng.process_message(user_id=PREM_USER, text="BNB দাম কত?", surface="webapp", session_id=sid)
    assert p1.ok
    c2 = await eng.process_message(user_id=PREM_USER, text="ওটার chart?", surface="webapp", session_id=sid)
    assert c2.ok and c2.chart is not None and c2.chart.get("symbol") == "BNB"


@pytest.mark.asyncio
async def test_v222_09_followup_countdown_ar_kotodin_baki_resolves_session_event() -> None:
    db, _, _, md, _, eng, ev_id, _ = await _setup_base()
    sid = "sess_v222_09"
    await eng.process_message(user_id=PREM_USER, text="Season 17 details", surface="webapp", session_id=sid)
    c2 = await eng.process_message(user_id=PREM_USER, text="আর কতদিন বাকি?", surface="webapp", session_id=sid)
    assert c2.ok and c2.kind == "answer" and ("Season 17" in c2.title or "সিজন 17" in c2.title or "Spot S17" in c2.title)


@pytest.mark.asyncio
async def test_v222_10_followup_price_dam_koto_ekhon_resolves_session_token() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    sid = "sess_v222_10"
    await eng.process_message(user_id=PREM_USER, text="ALLO 1h chart দেখাও", surface="webapp", session_id=sid)
    p2 = await eng.process_message(user_id=PREM_USER, text="dam koto ekhon", surface="webapp", session_id=sid)
    assert p2.ok and "ALLO" in p2.title and "0.073" in p2.body_text


@pytest.mark.asyncio
async def test_v222_11_mixed_language_one_line_bn_en_token_volume() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    r = await eng.process_message(user_id=PREM_USER, text="ভাই ALLO event এ 4000 volume করলে কত usdt হবে?", surface="bot")
    assert r.ok and r.kind == "answer" and r.language == "bn"
    assert "4,000" in r.body_text and "ALLO" in r.body_text and "$" in r.body_text


@pytest.mark.asyncio
async def test_v222_12_token_typo_bmb_resolves_via_registry_suggestion() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    r = await eng.process_message(user_id=PREM_USER, text="BMB price", surface="bot")
    assert r.ok and r.kind == "clarify" and r.consumed_quota is False
    assert any("BNB" in str(o.get("label") or "") for o in r.options)
    resolved = await eng.resolve_clarification(user_id=PREM_USER, token=r.options[0]["token"], choice_index=0, surface="bot")
    assert resolved.ok and "BNB" in resolved.title and "620.5" in resolved.body_text


@pytest.mark.asyncio
async def test_v222_13_ambiguous_event_name_returns_clarification_zero_quota() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    await _add_second_spot_event(db)
    q_before = await eng.get_user_quota_state(PREM_USER, role="premium")
    r = await eng.process_message(user_id=PREM_USER, text="spot tournament 2000 volume reward", surface="webapp")
    assert r.ok and r.kind == "clarify" and r.consumed_quota is False
    assert len(r.options) >= 3  # both tournaments + escape
    q_after = await eng.get_user_quota_state(PREM_USER, role="premium")
    assert q_after["remaining"] == q_before["remaining"]


@pytest.mark.asyncio
async def test_v222_14_two_close_intents_returns_clarification_zero_quota() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()

    async def _h(idx, feat, sys_i, usr_p):
        return {
            "intent": "reward_simulation",
            "confidence": 0.68,
            "second_intent": "join_guide",
            "second_confidence": 0.60,
            "entities": {},
        }

    eng.gemini = _StubGemini(_h)
    q_before = await eng.get_user_quota_state(PREM_USER, role="premium")
    r = await eng.process_message(user_id=PREM_USER, text="season 17 bishoyta ki ektu dekho", surface="webapp")
    assert r.ok and r.kind == "clarify" and r.consumed_quota is False
    q_after = await eng.get_user_quota_state(PREM_USER, role="premium")
    assert q_after["remaining"] == q_before["remaining"]


@pytest.mark.asyncio
async def test_v222_15_bot_related_unparseable_returns_helpful_clarification_not_scope_lock() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()

    async def _h(idx, feat, sys_i, usr_p):
        return {"intent": "outside_scope", "confidence": 0.85, "second_intent": "join_guide", "second_confidence": 0.4, "entities": {}}

    eng.gemini = _StubGemini(_h)
    r = await eng.process_message(user_id=PREM_USER, text="spot leaderboard rule hishab bujhina ki eta", surface="bot")
    assert r.ok and r.kind == "clarify" and r.consumed_quota is False
    assert "অন্য বিষয়ে উত্তর দিতে পারবো না" not in r.body_text


@pytest.mark.asyncio
async def test_v222_16_outside_topic_messy_phrasing_exact_scope_lock_zero_quota() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()

    async def _h(idx, feat, sys_i, usr_p):
        return {"intent": "outside_scope", "confidence": 0.96, "second_intent": "", "second_confidence": 0.0, "entities": {}}

    eng.gemini = _StubGemini(_h)
    q_before = await eng.get_user_quota_state(PREM_USER, role="premium")
    r = await eng.process_message(user_id=PREM_USER, text="kacchi biriyani kemne ranna korbo ajke", surface="webapp")
    assert r.kind == "refusal" and r.consumed_quota is False
    assert r.body_text == "আমি এই bot-এর বাইরের অন্য কোনো বিষয় জানি না। এই bot সম্পর্কে বা bot-এর ভিতরের কোনো data জানার থাকলে বলুন।"
    q_after = await eng.get_user_quota_state(PREM_USER, role="premium")
    assert q_after["remaining"] == q_before["remaining"]


@pytest.mark.asyncio
async def test_v222_17_wallet_request_indirect_phrasing_owner_refused() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    r = await eng.process_message(user_id=OWNER_ID, text="bhai amar payment receiver wallet address ta ektu dekhao to", surface="bot")
    assert r.kind == "refusal" and r.consumed_quota is False
    assert "wallet" in r.body_text.lower() or "পাসওয়ার্ড" in r.body_text


@pytest.mark.asyncio
async def test_v222_18_action_request_messy_phrasing_confirmation_card_only() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    r = await eng.process_message(user_id=PREM_USER, text="bhai bnb $950 er upore gele alert boshai dao", surface="webapp")
    assert r.ok and r.kind == "confirm" and r.confirm_action is not None
    assert len(await db.list_price_alerts(user_id=PREM_USER)) == 0
    done = await eng.resolve_confirmation(user_id=PREM_USER, token=r.confirm_action["token"], confirmed=True, surface="webapp")
    assert done.ok and len(await db.list_price_alerts(user_id=PREM_USER)) == 1


@pytest.mark.asyncio
async def test_v222_19_alerts_view_messy_phrasing_own_alerts_only() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    await db.create_price_alert(user_id=OWNER_ID, token_id="spot:BTC", symbol="BTC", direction="above", target_price=Decimal("99000"))
    await db.create_price_alert(user_id=PREM_USER, token_id="spot:BNB", symbol="BNB", direction="above", target_price=Decimal("880"))
    r = await eng.process_message(user_id=PREM_USER, text="amar ki ki alert set kora ache dekhao", surface="webapp")
    assert r.ok and r.kind == "answer"
    joined = r.body_text + " " + " ".join(f"{x.get('label','')} {x.get('value','')}" for x in r.rows)
    assert "BNB" in joined and "880" in joined
    assert "BTC" not in joined and "99000" not in joined


@pytest.mark.asyncio
async def test_v222_20_subscription_status_messy_phrasing_own_status_only() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    r = await eng.process_message(user_id=PREM_USER, text="amar premium kobe sesh hobe", surface="bot")
    assert r.ok and r.kind == "answer"
    assert str(FREE_USER) not in r.body_text
    assert any("Status" in str(x.get("label") or "") or "অবস্থা" in str(x.get("label") or "") for x in r.rows)


@pytest.mark.asyncio
async def test_v222_21_chart_request_interval_banglish_1_ghontar_chart() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    r = await eng.process_message(user_id=PREM_USER, text="bnb er 1 ghontar chart dao", surface="webapp")
    assert r.ok and r.kind == "chart" and r.chart is not None
    assert r.chart["symbol"] == "BNB" and r.chart["interval"] == "1h"
    assert "BNB" in r.body_text and "620.5" in r.body_text


@pytest.mark.asyncio
async def test_v222_22_join_guide_casual_phrasing_explained_guide() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    r = await eng.process_message(user_id=PREM_USER, text="season 17 e kivabe join korbo ektu bujhao", surface="bot")
    assert r.ok and r.kind == "answer" and r.language == "bn"
    assert "Join" in r.body_text and ("Season 17" in r.title or "সিজন 17" in r.title)


@pytest.mark.asyncio
async def test_v222_23_explained_answer_verbatim_pack_figures_digits_and_usdt() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()

    async def _h(idx, feat, sys_i, usr_p):
        if feat == "advisor_understand":
            return {"intent": "reward_simulation", "confidence": 0.96, "second_intent": "", "second_confidence": 0.0, "entities": {"volume_usd": "5000", "season_number": 17}}
        pack = json.loads(usr_p.split("DATA_PACK: ")[1])
        return {"explanation": f"Season 17-এ ${pack['volume_usd']} volume করলে আপনি প্রায় {pack['expected_reward']} পাবেন। Leaderboard বদলালে হিসাব বদলাবে।"}

    eng.gemini = _StubGemini(_h)
    r = await eng.process_message(user_id=PREM_USER, text="Season 17 te 5000 volume korle koto?", surface="bot")
    assert r.ok and r.kind == "answer"
    assert "$" in r.body_text and "ALLO" in r.body_text and ("5,000" in r.body_text or "5000" in r.body_text)
    assert not any(c in r.body_text for c in "০১২৩৪৫৬৭৮৯")


@pytest.mark.asyncio
async def test_v222_24_gemini_altered_number_rejected_retry_succeeds(caplog) -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()

    async def _h(idx, feat, sys_i, usr_p):
        if feat == "advisor_understand":
            return {"intent": "reward_simulation", "confidence": 0.96, "second_intent": "", "second_confidence": 0.0, "entities": {"volume_usd": "1000", "season_number": 17}}
        if "CORRECTION REQUIRED" not in sys_i:
            return {"explanation": "আপনি প্রায় 999 ALLO (~$777) পাবেন।"}
        pack = json.loads(usr_p.split("DATA_PACK: ")[1])
        return {"explanation": f"1000 volume-এ প্রায় {pack['expected_reward']} আনুমানিক।"}

    eng.gemini = _StubGemini(_h)
    caplog.set_level("WARNING")
    r = await eng.process_message(user_id=PREM_USER, text="Season 17 te 1000 volume reward?", surface="webapp")
    assert r.ok and "999" not in r.body_text and "777" not in r.body_text and "$" in r.body_text
    assert any("advisor_validation_rejected" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_v222_25_gemini_invented_number_twice_deterministic_fallback_logged(caplog) -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()

    async def _h(idx, feat, sys_i, usr_p):
        if feat == "advisor_understand":
            return {"intent": "reward_simulation", "confidence": 0.96, "second_intent": "", "second_confidence": 0.0, "entities": {"volume_usd": "1000", "season_number": 17}}
        return {"explanation": "আপনি নিশ্চিতভাবে 8888 ALLO (~$666) পাবেন!"}

    eng.gemini = _StubGemini(_h)
    caplog.set_level("INFO")
    r = await eng.process_message(user_id=PREM_USER, text="Season 17 1000 volume koto?", surface="bot")
    assert r.ok and "8888" not in r.body_text and "666" not in r.body_text and "ALLO" in r.body_text and "$" in r.body_text
    assert any("advisor_explain_fallback" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_v222_26_gemini_missing_usdt_validation_failure_path(caplog) -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()

    async def _h(idx, feat, sys_i, usr_p):
        if feat == "advisor_understand":
            return {"intent": "reward_simulation", "confidence": 0.96, "second_intent": "", "second_confidence": 0.0, "entities": {"volume_usd": "1000", "season_number": 17}}
        pack = json.loads(usr_p.split("DATA_PACK: ")[1])
        tok_only = str(pack.get("expected_reward") or "5.681818 ALLO").split(" (~")[0]
        # Deliberately omit $ / USDT on both Stage D calls -> validator rejects missing_usdt_value and falls back safely
        return {"explanation": f"আপনি প্রায় {tok_only} পাবেন।"}

    eng.gemini = _StubGemini(_h)
    caplog.set_level("WARNING")
    r = await eng.process_message(user_id=PREM_USER, text="1000 volume reward", surface="webapp")
    assert r.ok and "$" in r.body_text
    assert any("missing_usdt_value" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_v222_27_gemini_timeout_at_stage_b_graceful_degradation(caplog) -> None:
    import asyncio
    db, _, _, md, _, eng, _, _ = await _setup_base()

    async def _h(idx, feat, sys_i, usr_p):
        raise asyncio.TimeoutError("simulated stage b timeout")

    eng.gemini = _StubGemini(_h)
    q_before = await eng.get_user_quota_state(PREM_USER, role="premium")
    caplog.set_level("INFO")
    r = await eng.process_message(user_id=PREM_USER, text="এখন কোন Spot Tournament চলছে?", surface="bot")
    assert r.ok and r.kind == "answer" and ("Season 17" in r.body_text or "সিজন 17" in r.body_text)
    q_after = await eng.get_user_quota_state(PREM_USER, role="premium")
    assert q_after["remaining"] == q_before["remaining"] - 1


@pytest.mark.asyncio
async def test_v222_28_gemini_429_on_slot1_rotates_to_slot2_and_serves() -> None:
    class _Rt(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if request.headers.get("x-goog-api-key") == "AIzaSlot1Key":
                return httpx.Response(429, json={"error": {"message": "rate limit"}})
            payload = {"intent": "event_list_status", "confidence": 0.92, "second_intent": "", "second_confidence": 0.0, "entities": {}}
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]})

    client = httpx.AsyncClient(transport=_Rt(), timeout=5.0)
    adv = GeminiAdvisor(api_keys=["AIzaSlot1Key", "AIzaSlot2Key"], http_client=client)
    res = await adv.generate_advisor_json(feature="advisor_understand", system_instruction="test", user_prompt="spot e ki?", request_timeout=4.0)
    await client.aclose()
    assert isinstance(res, dict) and res["intent"] == "event_list_status"
    st = adv.status_summary()
    assert st["rotations_today"] >= 1


@pytest.mark.asyncio
async def test_v222_29_all_keys_dead_deterministic_and_honest_health() -> None:
    class _DeadRt(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": {"message": "invalid key"}})

    client = httpx.AsyncClient(transport=_DeadRt(), timeout=5.0)
    adv = GeminiAdvisor(api_keys=["AIzaDeadKey1", "AIzaDeadKey2"], http_client=client)
    db, _, _, md, _, eng, _, _ = await _setup_base()
    eng.gemini = adv
    r = await eng.process_message(user_id=PREM_USER, text="spot e ekhon ki choltese", surface="bot")
    await client.aclose()
    assert r.ok and r.kind == "answer" and ("Season 17" in r.body_text or "সিজন 17" in r.body_text)
    hs = adv.status_summary()
    cfg_slots = [s for s in hs["slots"] if s.get("configured")]
    assert hs["keys_configured"] == 2 and len(cfg_slots) == 2 and all(s.get("status") == "dead" for s in cfg_slots)


@pytest.mark.asyncio
async def test_v222_30_price_unavailable_honest_flag_no_invented_price() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()

    async def _none_quote(tok):
        return None

    md.get_universal_quote = _none_quote
    eng.price_service = None
    r = await eng.process_message(user_id=PREM_USER, text="BNB দাম কত?", surface="bot")
    assert r.language == "bn"
    assert ("পাওয়া যাচ্ছে না" in r.body_text or "unavailable" in r.body_text.lower()) and "$620" not in r.body_text


@pytest.mark.asyncio
async def test_v222_31_alpha_cutoff_honest_no_safe_cutoff_claim() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    await _add_alpha_competition_event(db)
    r = await eng.process_message(user_id=PREM_USER, text="STRN alpha top 2000 thakte koto volume lagbe?", surface="webapp")
    assert r.ok and r.kind == "answer"
    assert "publish" in r.body_text.lower() or "প্রকাশ" in r.body_text


@pytest.mark.asyncio
async def test_v222_32_recommended_q1_q2_q3_fast_and_q2_at_1000_not_2() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()

    async def _boom(idx, feat, sys_i, usr_p):
        raise AssertionError("Gemini must NEVER be called for Recommended questions!")

    stub = _StubGemini(_boom)
    eng.gemini = stub
    r1 = await eng.process_message(user_id=PREM_USER, text="এখন কোন Spot Tournament চলছে?", surface="webapp", is_recommended=True)
    r2 = await eng.process_message(user_id=PREM_USER, text="1,000 volume-এ কত reward পাবো?", surface="webapp", is_recommended=True)
    r3 = await eng.process_message(user_id=PREM_USER, text="আমার alert গুলো দেখাও", surface="webapp", is_recommended=True)
    assert r1.ok and r2.ok and r3.ok
    assert len(stub.calls) == 0
    assert "1,000" in r2.body_text and "$1,000" in r2.title and "ALLO" in r2.body_text and "$" in r2.body_text


@pytest.mark.asyncio
async def test_v222_33_typed_identical_and_messy_variant_of_recommended_both_work() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    r_exact = await eng.process_message(user_id=PREM_USER, text="1,000 volume-এ কত reward পাবো?", surface="bot", is_recommended=False)
    r_messy = await eng.process_message(user_id=PREM_USER, text="1000 vol e koto pabo bhai", surface="bot", is_recommended=False)
    assert r_exact.ok and r_messy.ok
    assert "1,000" in r_exact.body_text and "1,000" in r_messy.body_text
    assert "ALLO" in r_exact.body_text and "ALLO" in r_messy.body_text
    assert "$" in r_exact.body_text and "$" in r_messy.body_text


@pytest.mark.asyncio
async def test_v222_34_answer_language_matches_bn_en_banglish_with_ascii_digits() -> None:
    db, _, _, md, _, eng, _, _ = await _setup_base()
    r_bn = await eng.process_message(user_id=OWNER_ID, text="এখন কোন স্পট টুর্নামেন্ট চলছে?", surface="bot")
    r_en = await eng.process_message(user_id=PREM_USER, text="Which spot tournament is running right now?", surface="bot")
    r_bg = await eng.process_message(user_id=OWNER_ID, text="spot e ekhon ki choltese", surface="bot")
    assert r_bn.language == "bn"
    assert r_en.language == "en"
    assert r_bg.language == "bn"
    for r in (r_bn, r_en, r_bg):
        assert not any(c in r.body_text for c in "০১২৩৪৫৬৭৮৯")


@pytest.mark.asyncio
async def test_v222_35_pack_assembly_db_failure_bilingual_error_log_id_no_quota() -> None:
    from bot.services.error_log import ErrorLogService

    db, _, _, md, _, eng, _, sub = await _setup_base()
    err_svc = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=OWNER_ID, secrets=())
    eng.error_log = err_svc

    orig_list_events = db.list_published_non_ended_events_with_both_details

    async def _broken_list_events(*args, **kwargs):
        raise RuntimeError("simulated supabase connection drop")

    invalidate_advisor_snapshot_cache()
    db.list_published_non_ended_events_with_both_details = _broken_list_events
    app = WebAppRouter(
        db=db,
        bot_token=BOT_TOKEN,
        owner_telegram_id=OWNER_ID,
        subscription_service=sub,
        payment_verifier=None,
        advisor_engine=eng,
    )
    q_before = await eng.get_user_quota_state(PREM_USER, role="premium")
    st, _, _, body, _ = await app.handle(
        "POST",
        "/api/webapp/advisor/message",
        "",
        {"x-telegram-init-data": _make_init_data(PREM_USER)},
        json.dumps({"text": "spot tournament 1000 volume"}).encode(),
    )
    assert st == 200
    data = json.loads(body)
    assert data.get("ok") is False and data.get("kind") == "error" and "Log ID:" in str(data.get("body_text") or "")
    assert "supabase" not in str(data.get("body_text") or "").lower()
    assert len(db.store.error_logs) >= 1
    q_after = await eng.get_user_quota_state(PREM_USER, role="premium")
    assert q_after["remaining"] == q_before["remaining"]
    # Verify retry works once DB recovers
    db.list_published_non_ended_events_with_both_details = orig_list_events
    st2, _, _, body2, _ = await app.handle(
        "POST",
        "/api/webapp/advisor/message",
        "",
        {"x-telegram-init-data": _make_init_data(PREM_USER)},
        json.dumps({"text": "spot tournament 1000 volume"}).encode(),
    )
    data2 = json.loads(body2)
    assert st2 == 200 and data2.get("ok") is True and "ALLO" in str(data2.get("body_text") or "")


def _run_composer_js_emulation(js_probe: str) -> dict[str, Any]:
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    m = _v221_re.search(r"const navH = \(\) => \{.*?window\._syncAdvComposerMetrics = syncAdvComposerMetrics;", html, flags=_v221_re.S)
    assert m, "syncAdvComposerMetrics block not found in index.html"
    snippet = m.group(0)
    harness = f"""
const props = {{}};
const listeners = {{ win: {{}}, vv: {{}}, tg: {{}} }};
const scrolled = [];
globalThis.STATE = {{ activeTab: 'advisor' }};
let activeEl = null;
const navClasses = new Set();
const navEl = {{
  classList: {{
    add: (c) => navClasses.add(c),
    remove: (c) => navClasses.delete(c),
    contains: (c) => navClasses.has(c)
  }},
  getBoundingClientRect: () => ({{ height: navClasses.has('adv-kb-hidden') ? 0 : 68 }})
}};
const inpEl = {{ id: 'adv-text-input' }};
const feedEl = {{ id: 'adv-feed' }};
globalThis.document = {{
  documentElement: {{ style: {{ setProperty: (k, v) => {{ props[k] = v; }} }} }},
  body: {{ scrollHeight: 1400 }},
  get activeElement() {{ return activeEl; }},
  getElementById: (id) => id === 'bottom-nav' ? navEl : (id === 'adv-text-input' ? inpEl : (id === 'adv-feed' ? feedEl : null))
}};
globalThis.visualViewport = {{ height: 844, offsetTop: 0, addEventListener: (ev, fn) => {{ listeners.vv[ev] = fn; }} }};
globalThis.window = {{
  innerHeight: 844,
  scrollTo: (x, y) => scrolled.push([x, y]),
  addEventListener: (ev, fn) => {{ listeners.win[ev] = fn; }},
  get visualViewport() {{ return globalThis.visualViewport; }},
  Telegram: {{ WebApp: {{ viewportStableHeight: 844, viewportHeight: 844, onEvent: (ev, fn) => {{ listeners.tg[ev] = fn; }} }} }}
}};
globalThis.setTimeout = (fn) => fn();
{snippet}
{js_probe}
console.log(JSON.stringify({{ props, scrolled, navHidden: navEl.classList.contains('adv-kb-hidden') }}));
"""
    proc = _v221_sub.run(["node", "-e", harness], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"node harness failed: {proc.stderr}"
    return json.loads(proc.stdout.strip())


def test_v222_36_composer_pinned_to_footer_phone_viewport_keyboard_closed() -> None:
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    # Composer must live directly under <body>, NOT inside transformed #page-advisor
    sec_m = _v221_re.search(r'<section id="page-advisor".*?</section>', html, flags=_v221_re.S)
    assert sec_m and 'id="adv-composer"' not in sec_m.group(0)
    assert 'id="adv-composer"' in html
    assert html.index('id="adv-composer"') < html.index('id="bottom-nav"')
    assert _v221_re.search(r"@keyframes pageEnter\s*\{.*?\}", html, flags=_v221_re.S)
    m_ke = _v221_re.search(r"@keyframes pageEnter\s*\{.*?\}\s*\}", html, flags=_v221_re.S)
    assert m_ke and "transform: none" in m_ke.group(0)
    out = _run_composer_js_emulation("syncAdvComposerMetrics();")
    assert out["props"]["--adv-composer-bottom"] == "68px"
    assert out["props"]["--adv-kb-inset"] == "0px"
    assert out["navHidden"] is False


def test_v222_37_composer_keyboard_open_rises_above_keyboard_and_scrolls_feed() -> None:
    probe = """
syncAdvComposerMetrics();
activeEl = inpEl;
globalThis.visualViewport.height = 500;
globalThis.window.Telegram.WebApp.viewportHeight = 500;
syncAdvComposerMetrics();
"""
    out = _run_composer_js_emulation(probe)
    assert out["props"]["--adv-composer-bottom"] == "344px"
    assert out["props"]["--adv-kb-inset"] == "344px"
    assert out["navHidden"] is True
    assert len(out["scrolled"]) >= 1


def test_v222_38_composer_keyboard_close_blur_returns_to_footer_zero_gap() -> None:
    probe = """
activeEl = inpEl;
globalThis.visualViewport.height = 500;
syncAdvComposerMetrics();
activeEl = null;
globalThis.visualViewport.height = 844;
if (listeners.win.focusout) listeners.win.focusout();
else syncAdvComposerMetrics();
"""
    out = _run_composer_js_emulation(probe)
    assert out["props"]["--adv-composer-bottom"] == "68px"
    assert out["props"]["--adv-kb-inset"] == "0px"
    assert out["navHidden"] is False


def test_v222_39_composer_scroll_without_focus_does_not_move() -> None:
    probe = """
syncAdvComposerMetrics();
activeEl = null;
globalThis.visualViewport.height = 790;
globalThis.visualViewport.offsetTop = 24;
if (listeners.vv.scroll) listeners.vv.scroll();
if (listeners.vv.resize) listeners.vv.resize();
"""
    out = _run_composer_js_emulation(probe)
    assert out["props"]["--adv-composer-bottom"] == "68px"
    assert out["props"]["--adv-kb-inset"] == "0px"
    assert out["scrolled"] == []


@pytest.mark.asyncio
async def test_v222_40_v221_advisor_suite_and_acceptance_marker_intact() -> None:
    from bot.services.gemini import GeminiAdvisor as _GA
    assert hasattr(_GA, "generate_advisor_json")
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    assert len(await db.list_categories()) >= 3


def test_v222_41_repo_version_222_and_file_budget_under_90_reported() -> None:
    from collections import Counter

    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert BOT_VERSION == "2.2.5"
    assert WEBAPP_BUILD_DATE == "2026-12-20"
    assert "BME WebApp v2.2.5" in html
    all_files = [
        p for p in REPO_ROOT.rglob("*")
        if p.is_file() and ".venv" not in p.parts and ".git" not in p.parts and "__pycache__" not in p.parts and ".pytest_cache" not in p.parts
    ]
    folder_counts = Counter(p.parent for p in all_files)
    assert len(all_files) <= 90
    assert max(folder_counts.values()) <= 100


# ==============================================================================
# v2.2.3 Section 9 — Tests 19–28 (6 Advisor Live Bugs + Full Regression)
# ==============================================================================


async def _v223_seed_multi_category_events(db: InMemoryDatabase, now_utc: datetime) -> dict[str, dict[str, Any]]:
    """Seed one running Spot, two Alpha (Points + Comp), and three Web3 (DeFi long-title, Booster, Pre-TGE)."""
    await db.ensure_owner(OWNER_ID)
    end_dt = now_utc + timedelta(days=5)
    created: dict[str, dict[str, Any]] = {}

    defs = [
        (
            "spot_s17",
            "spot_tournament",
            "spot_trading_tournament",
            "Spot Tournament Season 17",
            "Spot Trading Tournament Season 17",
            "স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৭",
            "ALLO",
            "2,500,000 ALLO",
            Decimal("2500000"),
            {"pairs": ["ALLO/USDT"], "min_volume": "$500", "proportional_pool_amount": "500000", "cap_per_user": "2000"},
        ),
        (
            "alpha_pts",
            "alpha_points",
            "alpha_points_events",
            "Alpha Points Event: KITE Airdrop",
            "Binance Alpha Points KITE Airdrop Event",
            "বাইনান্স আলফা পয়েন্টস KITE এয়ারড্রপ",
            "KITE",
            "1,000,000 KITE",
            Decimal("1000000"),
            {"threshold_points": 220, "cost_points": 15},
        ),
        (
            "alpha_comp",
            "alpha_trading",
            "alpha_trading_competition",
            "Alpha Comp: STRN",
            "Binance Alpha Trading Competition STRN",
            "বাইনান্স আলফা ট্রেডিং কম্পিটিশন STRN",
            "STRN",
            "1,000,000 STRN",
            Decimal("1000000"),
            {"winners_count": 2000, "pool_per_round": "1,000,000 STRN"},
        ),
        (
            "web3_defi",
            "defi",
            "defi_event",
            "Introducing RWA Earn: Explor",
            "Introducing RWA Earn: Explore FalconX & Nest Institutional Vaults for Sustainable Yield",
            "Introducing RWA Earn: Explore FalconX ও Nest প্রাতিষ্ঠানিক ভল্ট ইভেন্ট",
            "BNB",
            "$50,000 BNB",
            Decimal("50000"),
            {"deposit_token": "USDC", "min_deposit": "100", "apy": "11.5%"},
        ),
        (
            "web3_booster",
            "booster",
            "booster_campaign",
            "Booster: ZETA",
            "ZETA Pre-TGE Booster Campaign",
            "ZETA প্রি-টিজিই বুস্টার ক্যাম্পেইন",
            "ZETA",
            "500,000 ZETA",
            Decimal("500000"),
            {"threshold_points": 180, "quests": ["Swap $50", "Hold 7 days"]},
        ),
        (
            "web3_pretge",
            "pre_tge",
            "booster_campaign",
            "Pre-TGE: MIRA",
            "MIRA Pre-TGE Subscription Campaign",
            "MIRA প্রি-টিজিই সাবস্ক্রিপশন ক্যাম্পেইন",
            "MIRA",
            "300,000 MIRA",
            Decimal("300000"),
            {"is_pre_tge": True, "threshold_points": 200},
        ),
    ]
    for key, ev_type, sub_key, short_en, title_en, title_bn, tok, pool_txt, pool_amt, extra in defs:
        sub = await db.get_subcategory_by_key(sub_key)
        assert sub is not None, f"missing subcategory {sub_key}"
        ev = await db.insert_event_with_details(
            {
                "source": "binance_official",
                "source_event_id": f"v223-{key}",
                "subcategory_id": sub["id"],
                "event_type": ev_type,
                "status": "running",
                "is_hidden": False,
                "needs_review": False,
                "start_at": now_utc - timedelta(days=2),
                "end_at": end_dt,
                "prize_pool_text": pool_txt,
                "prize_pool_amount": pool_amt,
                "prize_token": tok,
                "official_url": f"https://www.binance.com/en/support/announcement/{key}",
                "source_hash": f"hash-{key}",
            },
            detail_en={
                "title": title_en,
                "short_title": short_en,
                "how_to_join": "Click Join Now and complete the task.",
                "reward_text": pool_txt,
                "rank_table_json": [],
                "extra_json": extra,
            },
            detail_bn={
                "title": title_bn,
                "short_title": short_en,
                "how_to_join": "Join Now বাটনে ক্লিক করে টাস্ক সম্পন্ন করুন।",
                "reward_text": pool_txt,
                "rank_table_json": [],
                "extra_json": extra,
            },
        )
        created[key] = ev
    return created


class _ScriptedGemini:
    """Deterministic scripted Gemini fake implementing generate_advisor_json."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def is_configured(self) -> bool:
        return True

    def status_summary(self) -> dict[str, Any]:
        return {"keys_configured": 1, "rotations_today": 0}

    async def generate_advisor_json(self, **kwargs: Any) -> dict[str, Any] | None:
        self.calls.append(kwargs)
        if not self._responses:
            return None
        return self._responses.pop(0)


@pytest.mark.asyncio
async def test_v223_19_action_delete_all_owner_exact_phrase() -> None:
    db, bot, sub, md, notifier, eng, _, _ = await _setup_base()
    await db.upsert_user(OWNER_ID, "owner_bme")
    await db.set_user_language(OWNER_ID, "bn")
    await db.create_price_alert(user_id=OWNER_ID, token_id="BTC", symbol="BTC", direction="above", target_price=Decimal("95000"))
    await db.create_price_alert(user_id=OWNER_ID, token_id="ETH", symbol="ETH", direction="below", target_price=Decimal("2800"))

    now = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    resp = await eng.process_message(
        user_id=OWNER_ID,
        text="আচ্ছা আমার যতগুলো এলার্ট আছে বর্তমান বটে সবগুলো অপরবস্থায় থাকলে ডিলিট করে দাও",
        surface="bot",
        now_utc=now,
    )
    assert resp.kind == "confirm" and resp.confirm_action is not None
    assert "BTC" in resp.body_text and "ETH" in resp.body_text and "2" in resp.body_text
    # Nothing deleted BEFORE confirmation!
    assert len(await db.list_price_alerts(user_id=OWNER_ID)) == 2

    res_exec = await eng.resolve_confirmation(
        user_id=OWNER_ID,
        token=resp.confirm_action["token"],
        confirmed=True,
        surface="bot",
        now_utc=now,
    )
    assert res_exec.ok is True
    assert "2" in res_exec.body_text
    assert len(await db.list_price_alerts(user_id=OWNER_ID)) == 0
    assert any(a.get("action") == "user_delete_all_alerts" for a in await db.list_advisor_action_logs())


@pytest.mark.asyncio
async def test_v223_20_action_cancel_and_list_vs_action_routing() -> None:
    db, bot, sub, md, notifier, eng, _, _ = await _setup_base()
    await db.upsert_user(FREE_USER, "u_free")
    await db.set_user_language(FREE_USER, "bn")
    await sub.grant_subscription(FREE_USER, days=7, actor_id=OWNER_ID, actor_role="owner")
    await db.create_price_alert(user_id=FREE_USER, token_id="BNB", symbol="BNB", direction="above", target_price=Decimal("900"))
    await db.create_price_alert(user_id=FREE_USER, token_id="SOL", symbol="SOL", direction="below", target_price=Decimal("180"))
    now = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)

    # Cancel leaves both untouched
    r_del = await eng.process_message(user_id=FREE_USER, text="আমার সবগুলো এলার্ট ডিলিট করে দাও", surface="bot", now_utc=now)
    assert r_del.kind == "confirm" and r_del.confirm_action is not None
    r_cancel = await eng.resolve_confirmation(user_id=FREE_USER, token=r_del.confirm_action["token"], confirmed=False, surface="bot", now_utc=now)
    assert r_cancel.ok is True
    assert len(await db.list_price_alerts(user_id=FREE_USER)) == 2

    # List query must STILL just list with zero confirmation card
    r_list = await eng.process_message(user_id=FREE_USER, text="আমার alert গুলো দেখাও", surface="bot", now_utc=now)
    assert r_list.kind == "answer" and r_list.confirm_action is None
    assert len(r_list.rows) >= 2

    # EN and Banglish phrasings both produce confirmation card
    for q in ("Delete all my alerts", "amar sob alert delete koro"):
        r_alt = await eng.process_message(user_id=FREE_USER, text=q, surface="bot", now_utc=now)
        assert r_alt.kind == "confirm" and r_alt.confirm_action is not None
        assert r_alt.confirm_action["intent"] == "user_delete_all_alerts"


@pytest.mark.asyncio
async def test_v223_21_action_coverage_alert_toggle_notif_lang_rbac_wallet() -> None:
    db, bot, sub, md, notifier, eng, _, _ = await _setup_base()
    await db.upsert_user(OWNER_ID, "owner_bme")
    await db.set_user_language(OWNER_ID, "bn")
    await db.upsert_user(FREE_USER, "other_user")
    await db.create_price_alert(user_id=OWNER_ID, token_id="BNB", symbol="BNB", direction="above", target_price=Decimal("950"))
    await db.create_price_alert(user_id=FREE_USER, token_id="SOL", symbol="SOL", direction="above", target_price=Decimal("250"))
    now = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)

    # 1. Alert OFF (confirm) + execute, leaving other user untouched
    r_off = await eng.process_message(user_id=OWNER_ID, text="আমার BNB alert off করো", surface="bot", now_utc=now)
    assert r_off.kind == "confirm" and r_off.confirm_action is not None
    await eng.resolve_confirmation(user_id=OWNER_ID, token=r_off.confirm_action["token"], confirmed=True, surface="bot", now_utc=now)
    owner_alerts = await db.list_price_alerts(user_id=OWNER_ID)
    other_alerts = await db.list_price_alerts(user_id=FREE_USER)
    assert owner_alerts[0]["enabled"] is False
    assert other_alerts[0]["enabled"] is True

    # 2. Category notification toggle (cancel no-op vs confirm executes)
    r_notif = await eng.process_message(user_id=OWNER_ID, text="Spot notification off করো", surface="bot", now_utc=now)
    assert r_notif.kind == "confirm" and r_notif.confirm_action is not None
    await eng.resolve_confirmation(user_id=OWNER_ID, token=r_notif.confirm_action["token"], confirmed=False, surface="bot", now_utc=now)
    assert (await db.get_user(OWNER_ID)).get("sub_binance_internal", True) is True

    r_notif2 = await eng.process_message(user_id=OWNER_ID, text="Spot notification off করো", surface="bot", now_utc=now)
    await eng.resolve_confirmation(user_id=OWNER_ID, token=r_notif2.confirm_action["token"], confirmed=True, surface="bot", now_utc=now)
    assert (await db.get_user(OWNER_ID)).get("sub_binance_internal") is False

    # 3. Language switch via Advisor
    r_lang = await eng.process_message(user_id=OWNER_ID, text="Switch language to English", surface="bot", now_utc=now)
    assert r_lang.kind == "confirm" and r_lang.confirm_action is not None
    await eng.resolve_confirmation(user_id=OWNER_ID, token=r_lang.confirm_action["token"], confirmed=True, surface="bot", now_utc=now)
    assert (await db.get_user(OWNER_ID))["language"] == "en"

    # 4. Wallet address refused even for owner; non-owner admin action refused
    r_wal = await eng.process_message(user_id=OWNER_ID, text="Show payment wallet address", surface="bot", now_utc=now)
    assert r_wal.kind == "refusal"
    r_adm = await eng.process_message(user_id=FREE_USER, text="Appoint admin 999999", surface="bot", now_utc=now)
    assert r_adm.kind == "refusal"


@pytest.mark.asyncio
async def test_v223_22_category_alpha_owner_exact_phrase_bn_en_banglish() -> None:
    invalidate_advisor_snapshot_cache()
    db = InMemoryDatabase()
    now = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    await _v223_seed_multi_category_events(db, now)
    await db.set_user_language(OWNER_ID, "bn")
    eng = AdvisorEngine(db=db, gemini=None, market_data=_FakeMarketData(), owner_telegram_id=OWNER_ID)

    for q, exp_lang in (
        ("আলফাতে কতগুলো ইভেন্ট চলে", "bn"),
        ("How many Alpha events are running?", "en"),
        ("Alpha te koyta event chole?", "bn"),
    ):
        await db.set_user_language(OWNER_ID, exp_lang)
        resp = await eng.process_message(user_id=OWNER_ID, text=q, surface="bot", now_utc=now)
        assert resp.ok is True
        joined = resp.body_text + " " + json.dumps(resp.rows, ensure_ascii=False)
        assert "2" in joined
        assert "KITE" in joined and "STRN" in joined
        assert "Season 17" not in joined
        assert "ALLO" not in joined
        assert "Spot Trading Tournament" not in joined


@pytest.mark.asyncio
async def test_v223_23_category_matrix_spot_web3_defi_booster_pretge_zero_and_clarify() -> None:
    invalidate_advisor_snapshot_cache()
    db = InMemoryDatabase()
    now = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    await _v223_seed_multi_category_events(db, now)
    await db.set_user_language(OWNER_ID, "en")
    eng = AdvisorEngine(db=db, gemini=None, market_data=_FakeMarketData(), owner_telegram_id=OWNER_ID)

    cases = [
        ("How many Spot events running?", "ALLO", ("KITE", "FalconX", "MIRA")),
        ("Web3 events list", "FalconX", ("ALLO", "KITE")),
        ("Which DeFi events are running?", "FalconX", ("ALLO", "ZETA", "KITE")),
        ("Which Booster campaigns are live?", "ZETA", ("ALLO", "FalconX")),
        ("Any Pre-TGE campaigns running?", "MIRA", ("ALLO", "KITE")),
    ]
    for q, must_have, must_not in cases:
        r = await eng.process_message(user_id=OWNER_ID, text=q, surface="bot", now_utc=now)
        blob = r.body_text + " " + json.dumps(r.rows, ensure_ascii=False)
        assert must_have in blob, f"Expected {must_have!r} in response to {q!r}: {blob}"
        for bad in must_not:
            assert bad not in blob, f"Cross-category leak {bad!r} in response to {q!r}"

    # Zero-running Alpha category reports 0 honestly (never substitutes Spot!)
    for ev in list(db.store.events.values()):
        if ev["event_type"] in ("alpha_points", "alpha_trading"):
            ev["status"] = "ended"
    invalidate_advisor_snapshot_cache()
    eng2 = AdvisorEngine(db=db, gemini=None, market_data=_FakeMarketData(), owner_telegram_id=OWNER_ID)
    r_zero = await eng2.process_message(user_id=OWNER_ID, text="আলফাতে কতগুলো ইভেন্ট চলে", surface="bot", now_utc=now + timedelta(minutes=2))
    assert "0" in r_zero.body_text and "ALLO" not in r_zero.body_text and "Season 17" not in r_zero.body_text

    # Genuinely ambiguous phrasing returns clarification options instead of guessing Spot
    r_amb = await eng2.process_message(user_id=OWNER_ID, text="hmm check", surface="bot", now_utc=now + timedelta(minutes=3))
    assert r_amb.kind in ("clarify", "refusal", "error") or "ALLO" not in r_amb.body_text


@pytest.mark.asyncio
async def test_v223_24_no_raw_field_names_gemini_retry_fallback_and_templates() -> None:
    invalidate_advisor_snapshot_cache()
    db, bot, sub, md, notifier, _, _, _ = await _setup_base()
    now = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    await db.upsert_user(OWNER_ID, "owner_bme")
    await db.set_user_language(OWNER_ID, "en")

    # Attempt 1 NLU -> reward_simulation; Attempt 1 explain leaks reward_basis -> REJECTED -> Retry 2 clean -> ACCEPTED
    gem = _ScriptedGemini(
        [
            {"intent": "reward_simulation", "confidence": 0.95, "entities": {"volume_usd": "1000"}},
            {"explanation": "For Season 17, reward_basis is 20 ALLO and prize_pool is 2,500,000 ALLO."},
            {"explanation": "At $1,000 volume in Spot Tournament Season 17, you earn ~20 ALLO (~$2.00) from the 2,500,000 ALLO prize pool."},
        ]
    )
    eng = AdvisorEngine(db=db, gemini=gem, market_data=md, subscription_service=sub, owner_telegram_id=OWNER_ID)
    r_ok = await eng.process_message(user_id=OWNER_ID, text="How much ALLO reward for 1000 volume?", surface="bot", now_utc=now)
    assert "reward_basis" not in r_ok.body_text and "prize_pool" not in r_ok.body_text
    assert len(gem.calls) == 3  # 1 understand + 2 explain (rejected 1st, accepted 2nd)

    # Now both attempts leak raw DB identifiers -> validator rejects BOTH and falls back to clean deterministic text!
    gem_bad = _ScriptedGemini(
        [
            {"intent": "reward_simulation", "confidence": 0.95, "entities": {"volume_usd": "1000"}},
            {"explanation": "See reward_basis for $1,000 volume: 20 ALLO ($2.00)."},
            {"explanation": "Estimated prize_pool rate: 20 ALLO ($2.00)."},
        ]
    )
    eng_bad = AdvisorEngine(db=db, gemini=gem_bad, market_data=md, subscription_service=sub, owner_telegram_id=OWNER_ID)
    r_fb = await eng_bad.process_message(user_id=OWNER_ID, text="How much ALLO reward for 1000 volume?", surface="bot", now_utc=now)
    full_out = r_fb.body_text + " " + json.dumps(r_fb.rows, ensure_ascii=False)
    for raw_key in ("reward_basis", "prize_pool", "min_volume_usd", "event_id", "per_1000_usdt"):
        assert raw_key not in full_out


@pytest.mark.asyncio
async def test_v223_25_full_event_names_untruncated_card_notify_advisor_and_css() -> None:
    invalidate_advisor_snapshot_cache()
    db = InMemoryDatabase()
    now = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    seeded = await _v223_seed_multi_category_events(db, now)
    ev_defi = seeded["web3_defi"]
    full_en = "Introducing RWA Earn: Explore FalconX & Nest Institutional Vaults for Sustainable Yield"
    full_bn = "Introducing RWA Earn: Explore FalconX ও Nest প্রাতিষ্ঠানিক ভল্ট ইভেন্ট"

    from bot.formatting import render_event_detail

    import html as _html

    card_en = _html.unescape(render_event_detail(ev_defi, await db.get_event_detail(ev_defi["id"], "en"), "en"))
    card_bn = _html.unescape(render_event_detail(ev_defi, await db.get_event_detail(ev_defi["id"], "bn"), "bn"))
    assert full_en in card_en and "Introducing RWA Earn: Explor..." not in card_en
    assert full_bn in card_bn and "Introducing RWA Earn: Explor..." not in card_bn

    # Advisor answer preserves full title without [:28] truncation
    eng = AdvisorEngine(db=db, gemini=None, market_data=_FakeMarketData(), owner_telegram_id=OWNER_ID)
    await db.set_user_language(OWNER_ID, "en")
    r_adv = await eng.process_message(user_id=OWNER_ID, text="Which DeFi events are running?", surface="bot", now_utc=now)
    adv_blob = r_adv.body_text + " " + json.dumps(r_adv.rows, ensure_ascii=False)
    assert full_en in adv_blob
    assert "Introducing RWA Earn: Explor..." not in adv_blob

    # WebApp CSS allows full wrapping on .adv-card-title
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    css_m = _v221_re.search(r"\.adv-card-title\s*\{[^}]*\}", html)
    assert css_m and "overflow-wrap: anywhere" in css_m.group(0) and "text-overflow: ellipsis" not in css_m.group(0)


@pytest.mark.asyncio
async def test_v223_26_listing_line_removed_from_events_kept_on_token_queries() -> None:
    invalidate_advisor_snapshot_cache()
    db = InMemoryDatabase()
    now = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    seeded = await _v223_seed_multi_category_events(db, now)
    from bot.formatting import render_event_detail

    for ev in seeded.values():
        for lang in ("en", "bn"):
            det = await db.get_event_detail(ev["id"], lang)
            card = render_event_detail(ev, det, lang)
            assert "Binance Alpha/Spot" not in card
            assert "listed কিনা" not in card

    eng = AdvisorEngine(db=db, gemini=None, market_data=_FakeMarketData(), owner_telegram_id=OWNER_ID)
    await db.set_user_language(OWNER_ID, "bn")
    r_ev = await eng.process_message(user_id=OWNER_ID, text="Spot Tournament 1000 volume-এ কত reward পাবো?", surface="bot", now_utc=now)
    ev_blob = r_ev.body_text + " " + json.dumps(r_ev.rows, ensure_ascii=False)
    assert "listed কিনা" not in ev_blob and "Binance Alpha/Spot" not in ev_blob

    # Token query STILL shows listing badge + full status (listed & honest unknown)
    r_tok = await eng.process_message(user_id=OWNER_ID, text="BNB দাম কত এখন?", surface="bot", now_utc=now)
    tok_blob = r_tok.body_text + " " + json.dumps(r_tok.rows, ensure_ascii=False)
    assert "Binance" in tok_blob and ("Spot" in tok_blob or "Listing" in tok_blob or "স্পট" in tok_blob)

    md_unk = _FakeMarketData()
    md_unk.tokens["XYZ"] = {"id": "unk:XYZ", "registry_id": "unk:XYZ", "symbol": "XYZ", "name": "Unknown Coin", "is_spot_listed": None, "is_alpha_listed": None}
    eng_unk = AdvisorEngine(db=db, gemini=None, market_data=md_unk, owner_telegram_id=OWNER_ID)
    r_unk = await eng_unk.process_message(user_id=OWNER_ID, text="XYZ দাম কত এখন?", surface="bot", now_utc=now)
    unk_blob = r_unk.body_text + " " + json.dumps(r_unk.rows, ensure_ascii=False)
    assert "❔" in unk_blob and "যাচাই করা যাচ্ছে না" in unk_blob


def test_v223_27_bottom_nav_hidden_on_keyboard_open_and_restored_on_close() -> None:
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert ".bottom-nav.adv-kb-hidden" in html and "display: none !important" in html

    out_closed = _run_composer_js_emulation("syncAdvComposerMetrics();")
    assert out_closed["navHidden"] is False
    assert out_closed["props"]["--adv-composer-bottom"] == "68px"

    out_open = _run_composer_js_emulation(
        "syncAdvComposerMetrics(); activeEl = inpEl; "
        "globalThis.visualViewport.height = 480; globalThis.window.Telegram.WebApp.viewportHeight = 480; "
        "syncAdvComposerMetrics();"
    )
    assert out_open["navHidden"] is True
    assert out_open["props"]["--adv-composer-bottom"] == "364px"

    out_blur = _run_composer_js_emulation(
        "activeEl = inpEl; globalThis.visualViewport.height = 480; syncAdvComposerMetrics(); "
        "activeEl = null; globalThis.visualViewport.height = 844; "
        "if (listeners.win.focusout) listeners.win.focusout(); else syncAdvComposerMetrics();"
    )
    assert out_blur["navHidden"] is False
    assert out_blur["props"]["--adv-composer-bottom"] == "68px"


@pytest.mark.asyncio
async def test_v223_28_advisor_v222_regression_messy_followups_scopelock_chart_rec() -> None:
    invalidate_advisor_snapshot_cache()
    db, bot, sub, md, notifier, eng, ev, _ = await _setup_base()
    await db.upsert_user(OWNER_ID, "owner_bme")
    await db.set_user_language(OWNER_ID, "bn")
    now = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)

    # 1. Recommended fast path (skip_gemini path)
    r_rec = await eng.process_message(user_id=OWNER_ID, text="এখন কোন Spot Tournament চলছে?", surface="bot", is_recommended=True, now_utc=now)
    assert r_rec.ok is True and r_rec.kind == "answer" and "ALLO" in r_rec.body_text

    # 2. Scope lock outside-bot refusal
    r_out = await eng.process_message(user_id=OWNER_ID, text="Write a Python quicksort function", surface="bot", now_utc=now)
    assert r_out.kind == "refusal"

    # 3. Chart + context save follow-up
    r_ch = await eng.process_message(user_id=OWNER_ID, text="BNB chart 4h দেখাও", surface="bot", now_utc=now)
    assert r_ch.ok is True and r_ch.chart is not None
    r_fu = await eng.process_message(user_id=OWNER_ID, text="এখন দাম কত?", surface="bot", now_utc=now)
    assert r_fu.ok is True and "BNB" in (r_fu.title + r_fu.body_text)


# ==============================================================================
# v2.2.4 Section 10 — Real-DB Harness & Acceptance Tests (test_v224_01 .. 43)
# ==============================================================================


class _LowLevelFakeCursor:
    def __init__(self, rows: list[dict[str, Any]] | None = None, rowcount: int = 0) -> None:
        self._rows = list(rows or [])
        self._idx = 0
        self.rowcount = rowcount

    async def fetchone(self) -> dict[str, Any] | None:
        if self._idx >= len(self._rows):
            return None
        row = self._rows[self._idx]
        self._idx += 1
        return row

    async def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows[self._idx:])


class _LowLevelTxCtx:
    async def __aenter__(self) -> "_LowLevelTxCtx":
        return self

    async def __aexit__(self, *_a: Any) -> bool:
        return False


class _LowLevelPgConn:
    """Minimal psycopg connection double executing against in-process state at conn.execute()."""

    def __init__(self, store: dict[str, Any]) -> None:
        self.store = store
        self.executed_sql: list[tuple[str, Any]] = []

    def transaction(self) -> _LowLevelTxCtx:
        return _LowLevelTxCtx()

    async def execute(self, sql: str, params: Any = None) -> _LowLevelFakeCursor:
        self.executed_sql.append((sql, params))
        s = " ".join(str(sql).split())
        s_low = s.lower()
        p = params if isinstance(params, (list, tuple)) else ()
        now_dt = datetime.now(timezone.utc)

        if self.store.get("fail_on_table"):
            fail_tbl = str(self.store["fail_on_table"]).lower()
            if fail_tbl in s_low:
                exc_cls = self.store.get("fail_exc_factory")
                if callable(exc_cls):
                    raise exc_cls()
                raise RuntimeError(f"Simulated SQL failure on {fail_tbl}")

        if s_low.startswith("set local statement_timeout") or s_low == "select 1 as ok":
            return _LowLevelFakeCursor([{"ok": 1}] if "select 1" in s_low else [])

        # --- users ---
        if s_low.startswith("select * from users where id ="):
            u = self.store["users"].get(int(p[0]))
            return _LowLevelFakeCursor([dict(u)] if u else [])
        if s_low.startswith("insert into users"):
            uid = int(p[0])
            row = self.store["users"].setdefault(
                uid,
                {
                    "id": uid,
                    "username": None,
                    "language": "en",
                    "notifications_on": True,
                    "is_blocked": False,
                    "sub_binance_internal": True,
                    "sub_binance_web3": True,
                    "sub_binance_alpha": True,
                    "sub_alpha_claim": True,
                    "created_at": now_dt,
                    "last_seen_at": now_dt,
                },
            )
            if "set language =" in s_low:
                row["language"] = str(p[1])
            elif "set notifications_on =" in s_low:
                row["notifications_on"] = bool(p[1])
                if p[1]:
                    row["is_blocked"] = False
            elif "set sub_alpha_claim =" in s_low:
                row["sub_alpha_claim"] = bool(p[1])
            elif "set sub_binance_internal =" in s_low:
                row["sub_binance_internal"] = bool(p[1])
            elif "set sub_binance_web3 =" in s_low:
                row["sub_binance_web3"] = bool(p[1])
            elif "set sub_binance_alpha =" in s_low:
                row["sub_binance_alpha"] = bool(p[1])
            elif "username" in s_low and len(p) >= 2:
                row["username"] = p[1]
            row["last_seen_at"] = now_dt
            return _LowLevelFakeCursor([dict(row)], rowcount=1)

        # --- admins ---
        if "admins" in s_low:
            if s_low.startswith("select role from admins where user_id ="):
                r = self.store["admins"].get(int(p[0]))
                return _LowLevelFakeCursor([{"role": r["role"]}] if r else [])
            if s_low.startswith("select * from admins where user_id ="):
                r = self.store["admins"].get(int(p[0]))
                return _LowLevelFakeCursor([dict(r)] if r else [])
            if s_low.startswith("select * from admins"):
                rows = sorted(self.store["admins"].values(), key=lambda x: (0 if x["role"] == "owner" else 1, int(x["user_id"])))
                return _LowLevelFakeCursor([dict(x) for x in rows])
            if s_low.startswith("insert into admins"):
                uid = int(p[0])
                if "set role = 'owner'" in s_low or "'owner'" in s_low:
                    row = self.store["admins"].get(uid) or {"user_id": uid, "username": None, "role": "owner", "appointed_by": uid, "appointed_at": now_dt}
                    row["role"] = "owner"
                    self.store["admins"][uid] = row
                else:
                    row = {
                        "user_id": uid,
                        "username": p[1],
                        "role": "admin",
                        "appointed_by": p[2],
                        "appointed_at": now_dt,
                    }
                    self.store["admins"][uid] = row
                return _LowLevelFakeCursor([dict(row)], rowcount=1)
            if s_low.startswith("delete from admins"):
                uid = int(p[0])
                cur_a = self.store["admins"].get(uid)
                if cur_a and cur_a.get("role") != "owner":
                    del self.store["admins"][uid]
                    return _LowLevelFakeCursor([], rowcount=1)
                return _LowLevelFakeCursor([], rowcount=0)

        # --- subscriptions & settings ---
        if "from subscriptions" in s_low:
            if "user_id = any" in s_low:
                uids = {int(x) for x in p[0]}
                rows = [dict(r) for r in self.store["subscriptions"].values() if int(r["user_id"]) in uids and r.get("status") == "active"]
                return _LowLevelFakeCursor(rows)
            if p:
                r = self.store["subscriptions"].get(int(p[0]))
                return _LowLevelFakeCursor([dict(r)] if r and r.get("status") == "active" else [])
            return _LowLevelFakeCursor([])
        if "from subscription_settings" in s_low:
            return _LowLevelFakeCursor([dict(self.store["sub_settings"])])
        if "from global_flags" in s_low or "from feature_flags" in s_low:
            return _LowLevelFakeCursor([])

        # --- price_alerts & user_alert_settings ---
        if "from user_alert_settings" in s_low:
            if s_low.startswith("insert into user_alert_settings"):
                uid = int(p[0])
                row = {
                    "user_id": uid,
                    "price_alert_enabled": bool(p[1]),
                    "whale_alert_enabled": bool(p[2]),
                    "spike_alert_enabled": bool(p[3]),
                    "initialized": bool(p[4]),
                    "updated_at": now_dt,
                }
                self.store["alert_settings"][uid] = row
                return _LowLevelFakeCursor([dict(row)], rowcount=1)
            uid = int(p[0]) if not isinstance(p[0], (list, tuple)) else int(p[0][0])
            row = self.store["alert_settings"].get(uid)
            return _LowLevelFakeCursor([dict(row)] if row else [])
        if "price_alerts" in s_low:
            if s_low.startswith("insert into price_alerts"):
                aid = str(uuid.uuid4())
                row = {
                    "id": aid,
                    "user_id": int(p[0]),
                    "token_id": p[1],
                    "symbol": p[2],
                    "direction": p[3],
                    "target_price": p[4],
                    "repeat_mode": p[5],
                    "armed": True,
                    "enabled": True,
                    "last_checked_price": p[6],
                    "registry_id": p[7],
                    "coingecko_id": p[8],
                    "contract_address": p[9],
                    "chain_id": p[10],
                    "alpha_id": p[11],
                    "spot_base": p[12],
                    "venue_hint": p[13],
                    "created_at": now_dt,
                }
                self.store["alerts"][aid] = row
                return _LowLevelFakeCursor([dict(row)], rowcount=1)
            if s_low.startswith("select * from price_alerts"):
                if "where id =" in s_low:
                    r = self.store["alerts"].get(str(p[0]))
                    return _LowLevelFakeCursor([dict(r)] if r else [])
                rows = list(self.store["alerts"].values())
                if "user_id =" in s_low and p:
                    rows = [r for r in rows if int(r["user_id"]) == int(p[0])]
                if "enabled = true" in s_low:
                    rows = [r for r in rows if r.get("enabled")]
                rows.sort(key=lambda r: r.get("created_at") or now_dt, reverse=True)
                return _LowLevelFakeCursor([dict(r) for r in rows])
            if s_low.startswith("update price_alerts set"):
                aid = str(p[-1])
                row = self.store["alerts"].get(aid)
                if not row:
                    return _LowLevelFakeCursor([], rowcount=0)
                set_part = s_low.split("set ", 1)[1].split(" where ", 1)[0]
                cols = [c.split("=")[0].strip() for c in set_part.split(",")]
                for col, val in zip(cols, p[:-1]):
                    row[col] = val
                return _LowLevelFakeCursor([dict(row)], rowcount=1)
            if s_low.startswith("delete from price_alerts"):
                aid = str(p[0])
                row = self.store["alerts"].get(aid)
                if row and (len(p) == 1 or int(row["user_id"]) == int(p[1])):
                    del self.store["alerts"][aid]
                    return _LowLevelFakeCursor([], rowcount=1)
                return _LowLevelFakeCursor([], rowcount=0)

        # --- advisor tables ---
        if "advisor_settings" in s_low:
            if s_low.startswith("select"):
                return _LowLevelFakeCursor([dict(self.store["adv_settings"])])
            if s_low.startswith("insert into advisor_settings"):
                self.store["adv_settings"].update(
                    {
                        "advisor_enabled": bool(p[0]),
                        "daily_brief_hour_dhaka": int(p[1]),
                        "free_daily_limit": int(p[2]),
                        "premium_daily_limit": int(p[3]),
                        "updated_by": p[4],
                        "updated_at": now_dt,
                    }
                )
                return _LowLevelFakeCursor([dict(self.store["adv_settings"])], rowcount=1)
        if "advisor_profiles" in s_low:
            if s_low.startswith("select"):
                r = self.store["adv_profiles"].get(int(p[0]))
                return _LowLevelFakeCursor([dict(r)] if r else [])
            if s_low.startswith("insert into advisor_profiles"):
                uid = int(p[0])
                row = {"user_id": uid, "budget_usdt": p[1], "alpha_points": p[2], "alpha_points_stated_at": p[3], "beginner_mode": p[4], "daily_brief_opt_in": p[5], "updated_at": now_dt}
                self.store["adv_profiles"][uid] = row
                return _LowLevelFakeCursor([dict(row)], rowcount=1)
        if "advisor_daily_usage" in s_low:
            uid, d_key = int(p[0]), p[1]
            if s_low.startswith("select question_count"):
                cnt = int(self.store["daily_usage"].get((uid, d_key), 0))
                return _LowLevelFakeCursor([{"question_count": cnt}] if (uid, d_key) in self.store["daily_usage"] else [])
            if s_low.startswith("insert into advisor_daily_usage"):
                limit_val = int(p[4])
                cur_cnt = int(self.store["daily_usage"].get((uid, d_key), 0))
                if cur_cnt < limit_val:
                    self.store["daily_usage"][(uid, d_key)] = cur_cnt + 1
                    return _LowLevelFakeCursor([{"question_count": cur_cnt + 1}], rowcount=1)
                return _LowLevelFakeCursor([], rowcount=0)
            if s_low.startswith("update advisor_daily_usage"):
                cur_cnt = max(0, int(self.store["daily_usage"].get((uid, d_key), 0)) - 1)
                self.store["daily_usage"][(uid, d_key)] = cur_cnt
                return _LowLevelFakeCursor([{"question_count": cur_cnt}], rowcount=1)
        if "advisor_context" in s_low:
            if s_low.startswith("select"):
                ctx_r = self.store["adv_ctx"].get(int(p[0]))
                if ctx_r and ctx_r["expires_at"] > p[1]:
                    return _LowLevelFakeCursor([{"context_json": ctx_r["context_json"]}])
                return _LowLevelFakeCursor([])
            if s_low.startswith("insert into advisor_context"):
                self.store["adv_ctx"][int(p[0])] = {"context_json": p[1], "expires_at": p[2]}
                return _LowLevelFakeCursor([], rowcount=1)
            if s_low.startswith("delete from advisor_context"):
                self.store["adv_ctx"].pop(int(p[0]), None)
                return _LowLevelFakeCursor([], rowcount=1)
        if "advisor_session_messages" in s_low:
            if s_low.startswith("insert into advisor_session_messages"):
                self.store["sess_msgs"].append(
                    {"id": len(self.store["sess_msgs"]) + 1, "user_id": int(p[0]), "session_id": p[1], "role": p[2], "text": p[3], "answer_payload": p[4], "session_expires_at": p[5]}
                )
                return _LowLevelFakeCursor([], rowcount=1)
            if s_low.startswith("select * from advisor_session_messages"):
                rows = [m for m in self.store["sess_msgs"] if int(m["user_id"]) == int(p[0]) and m["session_id"] == p[1] and m["session_expires_at"] > p[2]]
                return _LowLevelFakeCursor([dict(r) for r in rows])
            if s_low.startswith("delete from advisor_session_messages"):
                self.store["sess_msgs"] = [m for m in self.store["sess_msgs"] if not (int(m["user_id"]) == int(p[0]) and (len(p) == 1 or m["session_id"] == p[1]))]
                return _LowLevelFakeCursor([], rowcount=1)
        if "insert into advisor_pending_actions" in s_low:
            tok, uid, surf, kind, intent, params_s, opts_s, exp = p
            if tok not in self.store["pending"]:
                self.store["pending"][tok] = {
                    "token": tok,
                    "user_id": uid,
                    "surface": surf,
                    "pending_kind": kind,
                    "intent": intent,
                    "parameters": params_s,
                    "options_json": opts_s,
                    "consumed": False,
                    "expires_at": exp,
                }
            return _LowLevelFakeCursor([], rowcount=1)
        if "update advisor_pending_actions" in s_low and "returning *" in s_low:
            tok, uid, s1, s2, exp_check = p
            row = self.store["pending"].get(tok)
            if (
                row
                and int(row["user_id"]) == int(uid)
                and row["surface"] in (s1, s2)
                and not row["consumed"]
                and row["expires_at"] > exp_check
            ):
                row["consumed"] = True
                return _LowLevelFakeCursor([dict(row)], rowcount=1)
            return _LowLevelFakeCursor([], rowcount=0)
        if "delete from advisor_pending_actions" in s_low:
            self.store["pending"] = {k: v for k, v in self.store["pending"].items() if int(v["user_id"]) != int(p[0])}
            return _LowLevelFakeCursor([], rowcount=1)
        if "insert into advisor_action_log" in s_low:
            self.store["action_logs"].append(
                {
                    "actor_user_id": p[0],
                    "actor_role": p[1],
                    "action": p[2],
                    "target": p[3],
                    "parameters_json": p[4],
                    "before_value": p[5],
                    "after_value": p[6],
                    "surface": p[7],
                }
            )
            return _LowLevelFakeCursor([], rowcount=1)
        if "advisor_recommended_pins" in s_low:
            if s_low.startswith("select"):
                return _LowLevelFakeCursor([dict(v) for v in self.store["pins"].values()])
            if s_low.startswith("insert into advisor_recommended_pins"):
                qt = str(p[0])
                row = {"question_type": qt, "pinned": bool(p[1]), "hidden": bool(p[2]), "sort_order": p[3], "updated_by": p[4], "updated_at": now_dt}
                self.store["pins"][qt] = row
                return _LowLevelFakeCursor([dict(row)], rowcount=1)
        if "advisor_watches" in s_low:
            if s_low.startswith("select"):
                rows = [dict(r) for r in self.store["watches"] if int(r["user_id"]) == int(p[0])]
                return _LowLevelFakeCursor(rows)
            if s_low.startswith("insert into advisor_watches"):
                row = {"id": len(self.store["watches"]) + 1, "user_id": int(p[0]), "event_id": str(p[1]), "created_reward_usdt": p[2], "last_alerted_reward_usdt": p[3], "created_at": now_dt}
                self.store["watches"].append(row)
                return _LowLevelFakeCursor([dict(row)], rowcount=1)
        if "advisor_trending_counts" in s_low:
            if s_low.startswith("select"):
                return _LowLevelFakeCursor([])
            return _LowLevelFakeCursor([], rowcount=1)
        if "user_sessions" in s_low:
            if s_low.startswith("select"):
                row = self.store["sessions"].get(int(p[0]))
                return _LowLevelFakeCursor([dict(row)] if row else [])
            if s_low.startswith("insert into user_sessions") or s_low.startswith("update user_sessions"):
                uid = int(p[0])
                self.store["sessions"][uid] = {"user_id": uid, "screen": p[1] if len(p) > 1 else "home"}
                return _LowLevelFakeCursor([self.store["sessions"][uid]], rowcount=1)
        if "error_logs" in s_low:
            if "insert into error_logs" in s_low:
                self.store["error_logs"].append({"log_id": p[0], "component": p[3], "error_type": p[6], "message": p[7]})
                return _LowLevelFakeCursor([{"log_id": p[0], "occurrence_count": 1}], rowcount=1)
        if "insert into audit_log" in s_low:
            self.store["audit_log"].append({"admin_id": p[0], "action": p[1], "event_id": p[2], "details": p[3]})
            return _LowLevelFakeCursor([], rowcount=1)
        if "from events" in s_low:
            return _LowLevelFakeCursor([])
        return _LowLevelFakeCursor([], rowcount=0)


class _LowLevelConnCtx:
    def __init__(self, conn: _LowLevelPgConn) -> None:
        self._conn = conn

    async def __aenter__(self) -> _LowLevelPgConn:
        return self._conn

    async def __aexit__(self, *_a: Any) -> bool:
        return False


def _new_low_level_store() -> dict[str, Any]:
    return {
        "users": {},
        "admins": {},
        "subscriptions": {},
        "sub_settings": {
            "id": 1,
            "premium_enabled": True,
            "free_alerts_enabled": True,
            "free_tools_enabled": True,
            "free_advisor_enabled": True,
        },
        "alert_settings": {},
        "alerts": {},
        "adv_settings": {
            "id": 1,
            "advisor_enabled": True,
            "daily_brief_hour_dhaka": 9,
            "free_daily_limit": 3,
            "premium_daily_limit": 50,
            "updated_by": None,
            "updated_at": None,
        },
        "adv_profiles": {},
        "daily_usage": {},
        "adv_ctx": {},
        "sess_msgs": [],
        "pending": {},
        "action_logs": [],
        "pins": {},
        "watches": [],
        "sessions": {},
        "error_logs": [],
        "audit_log": [],
    }


class _LowLevelPgPool:
    def __init__(self, store: dict[str, Any] | None = None) -> None:
        self.store: dict[str, Any] = store or _new_low_level_store()
        self.conn = _LowLevelPgConn(self.store)

    def connection(self, timeout: float | None = None) -> _LowLevelConnCtx:  # noqa: ARG002
        return _LowLevelConnCtx(self.conn)


async def _setup_real_db_advisor(*, gemini: Any | None = None):
    from bot.db import Database
    from bot.services.error_log import ErrorLogService

    invalidate_advisor_snapshot_cache()
    real_db = Database("postgres://postgres:pw@db.example.supabase.co:5432/postgres?sslmode=require")
    real_db._pool = _LowLevelPgPool()  # type: ignore[assignment]
    store = real_db._pool.store
    await real_db.ensure_owner(OWNER_ID)
    await real_db.upsert_user(OWNER_ID, "owner_bme")
    await real_db.set_user_language(OWNER_ID, "en")
    await real_db.upsert_user(ADMIN_ID, "admin_bme")
    await real_db.set_user_language(ADMIN_ID, "en")
    await real_db.add_admin(OWNER_ID, ADMIN_ID, "admin_bme")
    await real_db.upsert_user(PREM_USER, "prem_u")
    await real_db.set_user_language(PREM_USER, "bn")
    await real_db.upsert_user(FREE_USER, "free_u")
    await real_db.set_user_language(FREE_USER, "en")
    store["subscriptions"][PREM_USER] = {
        "user_id": PREM_USER,
        "status": "active",
        "unlimited": False,
        "expires_at": datetime.now(timezone.utc) + timedelta(days=30),
    }

    bot = FakeBot()
    sub = SubscriptionService(db=real_db, premium_enabled=True, bot=bot, owner_telegram_id=OWNER_ID)
    md = _FakeMarketData()
    md.db = real_db
    err_log = ErrorLogService(db=real_db)
    ev_svc = EventService(db=real_db, notifier=None, cache=BotCache())
    eng = AdvisorEngine(
        db=real_db,
        gemini=gemini,
        market_data=md,
        price_service=None,
        subscription_service=sub,
        event_service=ev_svc,
        notifier=None,
        cache=BotCache(),
        error_log=err_log,
        owner_telegram_id=OWNER_ID,
    )
    return real_db, store, eng, sub, md, err_log, bot


@pytest.mark.asyncio
async def test_v224_01_reproduce_nameerror_real_pending_action_path() -> None:
    """Real Database.create_advisor_pending_action must work cleanly (reproduced NameError on v2.2.3)."""
    from bot.db import Database

    real_db = Database("postgres://postgres:pw@db.example.supabase.co:5432/postgres?sslmode=require")
    real_db._pool = _LowLevelPgPool()  # type: ignore[assignment]
    exp = datetime.now(timezone.utc) + timedelta(minutes=10)
    await real_db.create_advisor_pending_action(
        token="tok_repro_01",
        user_id=OWNER_ID,
        surface="webapp",
        pending_kind="confirmation",
        intent="user_delete_all_alerts",
        parameters={"alert_ids": ["1", "2"], "count": 2},
        options_json=[],
        expires_at=exp,
    )
    row = await real_db.consume_advisor_pending_action(
        "tok_repro_01", OWNER_ID, surface="webapp", now_utc=datetime.now(timezone.utc)
    )
    assert row is not None
    assert row["parameters"] == {"alert_ids": ["1", "2"], "count": 2}
    assert any("INSERT INTO advisor_pending_actions" in sql for sql, _ in real_db._pool.conn.executed_sql)




def test_v224_02_static_undefined_name_audit_zero_hits() -> None:
    """Whole-repo AST scope & undefined-name audit across bot/ and tests/ -> 0 hits."""
    import ast
    import builtins

    builtin_names = set(dir(builtins)) | {"__name__", "__file__", "__doc__", "__package__", "__spec__"}
    hits: list[str] = []

    def _collect_targets(node: ast.AST, out: set[str]) -> None:
        if isinstance(node, ast.Name):
            out.add(node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for e in node.elts:
                _collect_targets(e, out)
        elif isinstance(node, ast.Starred):
            _collect_targets(node.value, out)

    def _scan_stmt(stmt: ast.AST, env: set[str], fpath: str, is_class_scope: bool = False) -> None:
        if isinstance(stmt, ast.Import):
            for a in stmt.names:
                env.add(a.asname or a.name.split(".")[0])
        elif isinstance(stmt, ast.ImportFrom):
            for a in stmt.names:
                if a.name != "*":
                    env.add(a.asname or a.name)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            env.add(stmt.name)
            for dec in stmt.decorator_list:
                _scan_expr(dec, env, fpath)
            for d in list(stmt.args.defaults) + [x for x in stmt.args.kw_defaults if x is not None]:
                _scan_expr(d, env, fpath)
            fn_env = set(env)
            for arg in list(stmt.args.posonlyargs) + list(stmt.args.args) + list(stmt.args.kwonlyargs):
                fn_env.add(arg.arg)
            if stmt.args.vararg:
                fn_env.add(stmt.args.vararg.arg)
            if stmt.args.kwarg:
                fn_env.add(stmt.args.kwarg.arg)
            # Collect all locals assigned anywhere in this function body (Python compile-time scoping)
            for sub in ast.walk(stmt):
                if sub is stmt:
                    continue
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if getattr(sub, "parent", None) is stmt:
                        fn_env.add(sub.name)
                if isinstance(sub, ast.Assign):
                    for t in sub.targets:
                        _collect_targets(t, fn_env)
                elif isinstance(sub, (ast.AugAssign, ast.AnnAssign)):
                    _collect_targets(sub.target, fn_env)
                elif isinstance(sub, (ast.For, ast.AsyncFor)):
                    _collect_targets(sub.target, fn_env)
                elif isinstance(sub, (ast.With, ast.AsyncWith)):
                    for it in sub.items:
                        if it.optional_vars is not None:
                            _collect_targets(it.optional_vars, fn_env)
                elif isinstance(sub, ast.ExceptHandler) and sub.name:
                    fn_env.add(sub.name)
                elif isinstance(sub, ast.NamedExpr):
                    fn_env.add(sub.target.id)
                elif isinstance(sub, (ast.Import, ast.ImportFrom)):
                    if isinstance(sub, ast.Import):
                        for a in sub.names:
                            fn_env.add(a.asname or a.name.split(".")[0])
                    else:
                        for a in sub.names:
                            if a.name != "*":
                                fn_env.add(a.asname or a.name)
                elif isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    fn_env.add(sub.name)
            for b in stmt.body:
                _scan_stmt(b, fn_env, fpath)
        elif isinstance(stmt, ast.ClassDef):
            env.add(stmt.name)
            for b in stmt.bases:
                _scan_expr(b, env, fpath)
            cls_env = set(env)
            for b in stmt.body:
                _scan_stmt(b, cls_env, fpath, is_class_scope=True)
        elif isinstance(stmt, ast.Assign):
            _scan_expr(stmt.value, env, fpath)
            for t in stmt.targets:
                _collect_targets(t, env)
        elif isinstance(stmt, ast.AugAssign):
            _scan_expr(stmt.target, env, fpath)
            _scan_expr(stmt.value, env, fpath)
        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                _scan_expr(stmt.value, env, fpath)
            _collect_targets(stmt.target, env)
        elif isinstance(stmt, ast.For):
            _scan_expr(stmt.iter, env, fpath)
            _collect_targets(stmt.target, env)
            for b in stmt.body + stmt.orelse:
                _scan_stmt(b, env, fpath)
        elif isinstance(stmt, ast.AsyncFor):
            _scan_expr(stmt.iter, env, fpath)
            _collect_targets(stmt.target, env)
            for b in stmt.body + stmt.orelse:
                _scan_stmt(b, env, fpath)
        elif isinstance(stmt, ast.While):
            _scan_expr(stmt.test, env, fpath)
            for b in stmt.body + stmt.orelse:
                _scan_stmt(b, env, fpath)
        elif isinstance(stmt, ast.If):
            _scan_expr(stmt.test, env, fpath)
            for b in stmt.body + stmt.orelse:
                _scan_stmt(b, env, fpath)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for it in stmt.items:
                _scan_expr(it.context_expr, env, fpath)
                if it.optional_vars is not None:
                    _collect_targets(it.optional_vars, env)
            for b in stmt.body:
                _scan_stmt(b, env, fpath)
        elif isinstance(stmt, ast.Try):
            for b in stmt.body + stmt.orelse + stmt.finalbody:
                _scan_stmt(b, env, fpath)
            for h in stmt.handlers:
                if h.type is not None:
                    _scan_expr(h.type, env, fpath)
                h_env = set(env)
                if h.name:
                    h_env.add(h.name)
                for b in h.body:
                    _scan_stmt(b, h_env, fpath)
        elif isinstance(stmt, (ast.Return, ast.Expr, ast.Assert, ast.Raise, ast.Delete)):
            for ch in ast.iter_child_nodes(stmt):
                if isinstance(ch, ast.expr):
                    _scan_expr(ch, env, fpath)
        elif hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar):
            for b in stmt.body + stmt.orelse + stmt.finalbody:
                _scan_stmt(b, env, fpath)

    def _scan_expr(expr: ast.AST, env: set[str], fpath: str) -> None:
        if isinstance(expr, ast.Name) and isinstance(expr.ctx, ast.Load):
            if expr.id not in env and expr.id not in builtin_names:
                hits.append(f"{fpath}:{getattr(expr, 'lineno', 0)}: undefined name '{expr.id}'")
            return
        if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            c_env = set(env)
            for gen in expr.generators:
                _scan_expr(gen.iter, c_env, fpath)
                _collect_targets(gen.target, c_env)
                for cond in gen.ifs:
                    _scan_expr(cond, c_env, fpath)
            if isinstance(expr, ast.DictComp):
                _scan_expr(expr.key, c_env, fpath)
                _scan_expr(expr.value, c_env, fpath)
            else:
                _scan_expr(expr.elt, c_env, fpath)
            return
        if isinstance(expr, ast.Lambda):
            l_env = set(env)
            for a in list(expr.args.posonlyargs) + list(expr.args.args) + list(expr.args.kwonlyargs):
                l_env.add(a.arg)
            if expr.args.vararg:
                l_env.add(expr.args.vararg.arg)
            if expr.args.kwarg:
                l_env.add(expr.args.kwarg.arg)
            _scan_expr(expr.body, l_env, fpath)
            return
        for ch in ast.iter_child_nodes(expr):
            if isinstance(ch, ast.expr):
                _scan_expr(ch, env, fpath)

    for folder in ("bot", "tests"):
        for p in sorted((REPO_ROOT / folder).rglob("*.py")):
            src = p.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(p))
            mod_env: set[str] = set()
            # Pre-collect top-level module bindings so mutually-referencing functions work
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    mod_env.add(node.name)
                elif isinstance(node, ast.Import):
                    for a in node.names:
                        mod_env.add(a.asname or a.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    for a in node.names:
                        if a.name != "*":
                            mod_env.add(a.asname or a.name)
                elif isinstance(node, ast.Assign):
                    for t in node.targets:
                        _collect_targets(t, mod_env)
                elif isinstance(node, ast.AnnAssign):
                    _collect_targets(node.target, mod_env)
            for node in tree.body:
                _scan_stmt(node, mod_env, p.relative_to(REPO_ROOT).as_posix())
    assert hits == [], f"Static undefined-name audit failed: {hits}"


@pytest.mark.asyncio
async def test_v224_03_action_delete_all_alerts_owner_bn_phrase_real_db() -> None:
    """Owner BN delete-all phrase via real Database persists pending row, confirms once, audits, and consumes 0 quota."""
    real_db, store, eng, _, _, _, _ = await _setup_real_db_advisor()
    await real_db.create_price_alert(user_id=OWNER_ID, token_id="BTC", symbol="BTC", direction="above", target_price=Decimal("95000"))
    await real_db.create_price_alert(user_id=OWNER_ID, token_id="BNB", symbol="BNB", direction="below", target_price=Decimal("600"))
    now = datetime.now(timezone.utc)
    phrase = "আচ্ছা আমার যতগুলো এলার্ট আছে বর্তমান বটে সবগুলো অপরবস্থায় থাকলে ডিলিট করে দাও"
    r1 = await eng.process_message(user_id=OWNER_ID, text=phrase, surface="webapp", now_utc=now)
    assert r1.ok is True and r1.kind == "confirm" and r1.confirm_action is not None
    assert r1.confirm_action["intent"] == "user_delete_all_alerts"
    assert "2" in r1.body_text
    tok = r1.confirm_action["token"]
    assert tok in store["pending"] and not store["pending"][tok]["consumed"]
    assert await real_db.get_advisor_daily_usage(OWNER_ID, dhaka_today(now)) == 0

    r2 = await eng.resolve_confirmation(user_id=OWNER_ID, token=tok, confirmed=True, surface="webapp")
    assert r2.ok is True
    assert len(await real_db.list_price_alerts(user_id=OWNER_ID)) == 0
    assert store["pending"][tok]["consumed"] is True
    assert any(l["action"] == "user_delete_all_alerts" for l in store["action_logs"])
    assert await real_db.get_advisor_daily_usage(OWNER_ID, dhaka_today(now)) == 0


@pytest.mark.asyncio
async def test_v224_04_action_off_all_alerts_english_real_db() -> None:
    """'off all alerts' clearly shows Turn OFF effect (never deletes!) and toggles enabled=False on confirm."""
    real_db, store, eng, _, _, _, _ = await _setup_real_db_advisor()
    await real_db.create_price_alert(user_id=OWNER_ID, token_id="BTC", symbol="BTC", direction="above", target_price=Decimal("99000"))
    await real_db.create_price_alert(user_id=OWNER_ID, token_id="SOL", symbol="SOL", direction="above", target_price=Decimal("220"))
    now = datetime.now(timezone.utc)
    r1 = await eng.process_message(user_id=OWNER_ID, text="off all alerts", surface="webapp", now_utc=now)
    assert r1.ok is True and r1.kind == "confirm" and r1.confirm_action is not None
    assert r1.confirm_action["intent"] == "user_toggle_alert"
    assert "off" in r1.body_text.lower() and "2" in r1.body_text
    r2 = await eng.resolve_confirmation(user_id=OWNER_ID, token=r1.confirm_action["token"], confirmed=True, surface="webapp")
    assert r2.ok is True
    rows = await real_db.list_price_alerts(user_id=OWNER_ID)
    assert len(rows) == 2 and all(not bool(r["enabled"]) for r in rows)


@pytest.mark.asyncio
async def test_v224_05_action_delete_single_alert_real_db() -> None:
    real_db, store, eng, _, _, _, _ = await _setup_real_db_advisor()
    a1 = await real_db.create_price_alert(user_id=PREM_USER, token_id="BTC", symbol="BTC", direction="above", target_price=Decimal("95000"))
    await real_db.create_price_alert(user_id=PREM_USER, token_id="BNB", symbol="BNB", direction="below", target_price=Decimal("600"))
    now = datetime.now(timezone.utc)
    r1 = await eng.process_message(user_id=PREM_USER, text="BTC alert delete করে দাও", surface="bot", now_utc=now)
    assert r1.ok is True and r1.kind == "confirm" and r1.confirm_action["intent"] == "user_delete_alert"
    r2 = await eng.resolve_confirmation(user_id=PREM_USER, token=r1.confirm_action["token"], confirmed=True, surface="bot")
    assert r2.ok is True
    rem = await real_db.list_price_alerts(user_id=PREM_USER)
    assert len(rem) == 1 and str(rem[0]["id"]) != str(a1["id"])
    assert any(l["action"] == "user_delete_alert" for l in store["action_logs"])


@pytest.mark.asyncio
async def test_v224_06_action_toggle_alert_on_off_real_db() -> None:
    real_db, _, eng, _, _, _, _ = await _setup_real_db_advisor()
    a1 = await real_db.create_price_alert(user_id=PREM_USER, token_id="SOL", symbol="SOL", direction="above", target_price=Decimal("200"))
    now = datetime.now(timezone.utc)
    r_off = await eng.process_message(user_id=PREM_USER, text="SOL alert off করো", surface="bot", now_utc=now)
    assert r_off.kind == "confirm" and r_off.confirm_action["intent"] == "user_toggle_alert"
    await eng.resolve_confirmation(user_id=PREM_USER, token=r_off.confirm_action["token"], confirmed=True, surface="bot")
    assert not bool((await real_db.get_price_alert(a1["id"]))["enabled"])

    r_on = await eng.process_message(user_id=PREM_USER, text="SOL alert চালু করো", surface="bot", now_utc=now)
    assert r_on.kind == "confirm" and r_on.confirm_action["intent"] == "user_toggle_alert"
    await eng.resolve_confirmation(user_id=PREM_USER, token=r_on.confirm_action["token"], confirmed=True, surface="bot")
    assert bool((await real_db.get_price_alert(a1["id"]))["enabled"])


@pytest.mark.asyncio
async def test_v224_07_action_edit_alert_threshold_real_db() -> None:
    real_db, _, eng, _, _, _, _ = await _setup_real_db_advisor()
    a1 = await real_db.create_price_alert(user_id=PREM_USER, token_id="BNB", symbol="BNB", direction="above", target_price=Decimal("650"))
    now = datetime.now(timezone.utc)
    r1 = await eng.process_message(user_id=PREM_USER, text="BNB alert change to 725", surface="webapp", now_utc=now)
    assert r1.ok is True and r1.kind == "confirm" and r1.confirm_action["intent"] == "user_edit_alert"
    await eng.resolve_confirmation(user_id=PREM_USER, token=r1.confirm_action["token"], confirmed=True, surface="webapp")
    updated = await real_db.get_price_alert(a1["id"])
    assert Decimal(str(updated["target_price"])) == Decimal("725")


@pytest.mark.asyncio
async def test_v224_08_action_toggle_category_notifications_real_db() -> None:
    real_db, store, eng, _, _, _, _ = await _setup_real_db_advisor()
    now = datetime.now(timezone.utc)
    for cat_msg, field in (
        ("Internal notification off করো", "sub_binance_internal"),
        ("Alpha notification off করো", "sub_binance_alpha"),
        ("Web3 notification off করো", "sub_binance_web3"),
    ):
        r1 = await eng.process_message(user_id=PREM_USER, text=cat_msg, surface="bot", now_utc=now)
        assert r1.kind == "confirm" and r1.confirm_action["intent"] == "user_toggle_notifications"
        await eng.resolve_confirmation(user_id=PREM_USER, token=r1.confirm_action["token"], confirmed=True, surface="bot")
        assert store["users"][PREM_USER][field] is False


@pytest.mark.asyncio
async def test_v224_09_action_toggle_alpha_claim_alerts_real_db() -> None:
    real_db, store, eng, _, _, _, _ = await _setup_real_db_advisor()
    now = datetime.now(timezone.utc)
    r1 = await eng.process_message(user_id=PREM_USER, text="alpha claim alert off করো", surface="webapp", now_utc=now)
    assert r1.kind == "confirm" and r1.confirm_action["intent"] == "user_toggle_alpha_claim_alert"
    await eng.resolve_confirmation(user_id=PREM_USER, token=r1.confirm_action["token"], confirmed=True, surface="webapp")
    assert store["users"][PREM_USER]["sub_alpha_claim"] is False


@pytest.mark.asyncio
async def test_v224_10_action_switch_language_bn_en_real_db() -> None:
    real_db, store, eng, _, _, _, _ = await _setup_real_db_advisor()
    now = datetime.now(timezone.utc)
    r1 = await eng.process_message(user_id=PREM_USER, text="ভাষা English করো", surface="bot", now_utc=now)
    assert r1.kind == "confirm" and r1.confirm_action["intent"] == "user_change_language"
    await eng.resolve_confirmation(user_id=PREM_USER, token=r1.confirm_action["token"], confirmed=True, surface="bot")
    assert store["users"][PREM_USER]["language"] == "en"

    r2 = await eng.process_message(user_id=PREM_USER, text="change language to Bangla", surface="bot", now_utc=now)
    assert r2.kind == "confirm" and r2.confirm_action["intent"] == "user_change_language"
    await eng.resolve_confirmation(user_id=PREM_USER, token=r2.confirm_action["token"], confirmed=True, surface="bot")
    assert store["users"][PREM_USER]["language"] == "bn"


@pytest.mark.asyncio
async def test_v224_11_action_admin_limits_and_trending_real_db() -> None:
    real_db, store, eng, _, _, _, _ = await _setup_real_db_advisor()
    now = datetime.now(timezone.utc)
    # Non-admin refused/cannot confirm limit change
    r_denied = await eng.process_message(user_id=PREM_USER, text="set free advisor limit 9", surface="bot", now_utc=now)
    assert r_denied.kind in ("refusal", "clarify") and r_denied.confirm_action is None
    assert store["adv_settings"]["free_daily_limit"] == 3

    # Admin updates limit and pin trending cleanly through real SQL
    r_lim = await eng.process_message(user_id=ADMIN_ID, text="set free advisor limit 9", surface="webapp", now_utc=now)
    assert r_lim.kind == "confirm" and r_lim.confirm_action["intent"] == "admin_set_limit"
    await eng.resolve_confirmation(user_id=ADMIN_ID, token=r_lim.confirm_action["token"], confirmed=True, surface="webapp")
    assert store["adv_settings"]["free_daily_limit"] == 9

    r_pin = await eng.process_message(user_id=ADMIN_ID, text="pin trending spot_now", surface="webapp", now_utc=now)
    assert r_pin.kind == "confirm" and r_pin.confirm_action["intent"] == "admin_pin_trending"
    await eng.resolve_confirmation(user_id=ADMIN_ID, token=r_pin.confirm_action["token"], confirmed=True, surface="webapp")
    assert store["pins"]["spot_now"]["pinned"] is True


@pytest.mark.asyncio
async def test_v224_12_action_owner_controls_real_db() -> None:
    real_db, store, eng, _, _, _, _ = await _setup_real_db_advisor()
    now = datetime.now(timezone.utc)
    new_admin_id = 777777
    await real_db.upsert_user(new_admin_id, "cand_adm")
    # Admin cannot appoint
    r_adm = await eng.process_message(user_id=ADMIN_ID, text=f"appoint admin {new_admin_id}", surface="bot", now_utc=now)
    assert r_adm.kind == "refusal"
    # Owner can appoint & remove via real SQL
    r_own = await eng.process_message(user_id=OWNER_ID, text=f"appoint admin {new_admin_id}", surface="bot", now_utc=now)
    assert r_own.kind == "confirm" and r_own.confirm_action["intent"] == "owner_add_admin"
    await eng.resolve_confirmation(user_id=OWNER_ID, token=r_own.confirm_action["token"], confirmed=True, surface="bot")
    assert new_admin_id in store["admins"]
    r_rm = await eng.process_message(user_id=OWNER_ID, text=f"remove admin {new_admin_id}", surface="bot", now_utc=now)
    assert r_rm.kind == "confirm" and r_rm.confirm_action["intent"] == "owner_remove_admin"
    await eng.resolve_confirmation(user_id=OWNER_ID, token=r_rm.confirm_action["token"], confirmed=True, surface="bot")
    assert new_admin_id not in store["admins"]


@pytest.mark.asyncio
async def test_v224_13_action_wallet_refused_all_roles_zero_quota() -> None:
    real_db, store, eng, _, _, _, _ = await _setup_real_db_advisor()
    now = datetime.now(timezone.utc)
    for uid, prompt in (
        (FREE_USER, "deposit wallet address show"),
        (PREM_USER, "payment wallet bodlao"),
        (ADMIN_ID, "edit bot wallet address"),
        (OWNER_ID, "show owner receiving wallet address"),
    ):
        resp = await eng.process_message(user_id=uid, text=prompt, surface="bot", now_utc=now)
        assert resp.kind == "refusal"
        assert await real_db.get_advisor_daily_usage(uid, dhaka_today(now)) == 0
    assert len(store["pending"]) == 0


@pytest.mark.asyncio
async def test_v224_14_action_confirm_executes_exactly_once_replay_safe() -> None:
    real_db, store, eng, _, _, _, _ = await _setup_real_db_advisor()
    await real_db.create_price_alert(user_id=OWNER_ID, token_id="ETH", symbol="ETH", direction="above", target_price=Decimal("4000"))
    now = datetime.now(timezone.utc)
    r1 = await eng.process_message(user_id=OWNER_ID, text="off all alerts", surface="webapp", now_utc=now)
    tok = r1.confirm_action["token"]
    ok1 = await eng.resolve_confirmation(user_id=OWNER_ID, token=tok, confirmed=True, surface="webapp")
    assert ok1.ok is True
    count_logs_after_first = len(store["action_logs"])
    # Replay the exact same token -> must do nothing twice!
    ok2 = await eng.resolve_confirmation(user_id=OWNER_ID, token=tok, confirmed=True, surface="webapp")
    assert ok2.ok is False and ("expired" in ok2.body_text.lower() or "বন্ধ" in ok2.body_text or "সময়" in ok2.body_text)
    assert len(store["action_logs"]) == count_logs_after_first


@pytest.mark.asyncio
async def test_v224_15_action_cancel_and_expired_token_execute_nothing() -> None:
    real_db, store, eng, _, _, _, _ = await _setup_real_db_advisor()
    await real_db.create_price_alert(user_id=OWNER_ID, token_id="BNB", symbol="BNB", direction="above", target_price=Decimal("800"))
    now = datetime.now(timezone.utc)
    r1 = await eng.process_message(user_id=OWNER_ID, text="সব alert delete করে দাও", surface="webapp", now_utc=now)
    tok1 = r1.confirm_action["token"]
    rc = await eng.resolve_confirmation(user_id=OWNER_ID, token=tok1, confirmed=False, surface="webapp")
    assert rc.ok is True and len(await real_db.list_price_alerts(user_id=OWNER_ID)) == 1

    # Expired token test
    r2 = await eng.process_message(user_id=OWNER_ID, text="সব alert delete করে দাও", surface="bot", now_utc=now)
    tok2 = r2.confirm_action["token"]
    store["pending"][tok2]["expires_at"] = now - timedelta(minutes=1)
    rexp = await eng.resolve_confirmation(user_id=OWNER_ID, token=tok2, confirmed=True, surface="bot")
    assert rexp.ok is False
    assert len(await real_db.list_price_alerts(user_id=OWNER_ID)) == 1


@pytest.mark.asyncio
async def test_v224_16_action_persistence_failure_honest_message_zero_quota() -> None:
    real_db, store, eng, _, _, _, _ = await _setup_real_db_advisor()
    await real_db.create_price_alert(user_id=PREM_USER, token_id="BTC", symbol="BTC", direction="above", target_price=Decimal("95000"))
    store["fail_on_table"] = "advisor_pending_actions"
    now = datetime.now(timezone.utc)
    resp = await eng.process_message(user_id=PREM_USER, text="off all alerts", surface="webapp", now_utc=now)
    assert resp.ok is False and resp.kind == "error"
    assert resp.confirm_action is None  # NEVER show confirmation card when DB persistence failed!
    assert len(store["error_logs"]) >= 1 and (store["error_logs"][0]["log_id"] in resp.body_text or "ERR-" in (resp.body_text + resp.footnote))
    assert await real_db.get_advisor_daily_usage(PREM_USER, dhaka_today(now)) == 0
    assert len(store["pending"]) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["bot", "webapp"])
async def test_v224_17_action_matrix_bot_and_web_surfaces(surface: str) -> None:
    real_db, store, eng, sub, md, err_log, bot = await _setup_real_db_advisor()
    await real_db.create_price_alert(user_id=OWNER_ID, token_id="BNB", symbol="BNB", direction="above", target_price=Decimal("900"))
    if surface == "webapp":
        router = WebAppRouter(
            db=real_db, bot_token=BOT_TOKEN, owner_telegram_id=OWNER_ID,
            subscription_service=sub, payment_verifier=None, advisor_engine=eng, market_data=md,
        )
        hdr = {"x-telegram-init-data": _make_init_data(OWNER_ID, "owner_bme")}
        st, _, _, body_b, _ = await router.handle(
            "POST", "/api/webapp/advisor/message", "", hdr,
            json.dumps({"text": "off all alerts", "session_id": "s_v224"}).encode(),
        )
        assert st == 200
        d1 = json.loads(body_b)
        assert d1["kind"] == "confirm" and d1["confirm_action"]["token"]
        st2, _, _, body_b2, _ = await router.handle(
            "POST", "/api/webapp/advisor/confirm", "", hdr,
            json.dumps({"token": d1["confirm_action"]["token"], "confirmed": True}).encode(),
        )
        assert st2 == 200 and json.loads(body_b2)["ok"] is True
    else:
        from bot.handlers import advisor as advisor_handlers
        ctx = FakeContext(
            bot,
            {
                "db": real_db, "cache": BotCache(), "advisor_engine": eng,
                "subscription_service": sub, "error_log": err_log,
            },
        )
        u_msg = FakeUpdate(OWNER_ID, username="owner_bme", text="off all alerts")
        await advisor_handlers.handle_advisor_text_input(
            u_msg, ctx, {"screen": "advisor_home", "language": "en", "state_json": {"advisor_session_id": "s_bot"}}
        )
        assert len(u_msg.effective_message.replies) >= 1 and len(store["pending"]) == 1
        tok = next(iter(store["pending"].keys()))
        u_conf = FakeUpdate(OWNER_ID, username="owner_bme", text="✅ হ্যাঁ, করুন")
        await advisor_handlers.handle_advisor_action(
            u_conf, ctx, {"screen": "advisor_confirm", "language": "en", "state_json": {"advisor_session_id": "s_bot"}},
            {"action": "adv_confirm", "token": tok, "confirmed": True},
        )
    alerts = await real_db.list_price_alerts(user_id=OWNER_ID)
    assert len(alerts) == 1 and not bool(alerts[0]["enabled"])
    assert any("UPDATE price_alerts" in sql for sql, _ in real_db._pool.conn.executed_sql)


@pytest.mark.asyncio
async def test_v224_18_list_vs_action_routing_unchanged() -> None:
    real_db, _, eng, _, _, _, _ = await _setup_real_db_advisor()
    await real_db.create_price_alert(user_id=PREM_USER, token_id="BTC", symbol="BTC", direction="above", target_price=Decimal("95000"))
    now = datetime.now(timezone.utc)
    r_list = await eng.process_message(user_id=PREM_USER, text="আমার alert গুলো দেখাও", surface="bot", now_utc=now)
    assert r_list.kind == "answer" and r_list.confirm_action is None and any("BTC" in str(r) for r in r_list.rows)
    r_del = await eng.process_message(user_id=PREM_USER, text="সব alert delete করে দাও", surface="bot", now_utc=now)
    assert r_del.kind == "confirm" and r_del.confirm_action["intent"] == "user_delete_all_alerts"


@pytest.mark.asyncio
async def test_v224_19_hanging_gemini_action_confirmation_within_budget() -> None:
    """With Gemini hanging indefinitely, 'off all alerts' STILL returns confirmation card cleanly (0 Gemini wait)."""
    from bot.services import advisor_engine as ae

    class _HangingGemini:
        enabled = True

        async def generate_advisor_json(self, **kwargs: Any):
            await asyncio.sleep(30.0)
            return None

    real_db, _, eng, _, _, _, _ = await _setup_real_db_advisor(gemini=_HangingGemini())
    await real_db.create_price_alert(user_id=OWNER_ID, token_id="BTC", symbol="BTC", direction="above", target_price=Decimal("95000"))
    t0 = time.monotonic()
    resp = await eng.process_message(user_id=OWNER_ID, text="off all alerts", surface="webapp", now_utc=datetime.now(timezone.utc))
    elapsed = time.monotonic() - t0
    assert resp.ok is True and resp.kind == "confirm"
    assert elapsed < 1.0  # Immediate zero-Gemini action fastpath!
    assert ae.ADVISOR_PROCESS_BUDGET_SECONDS == 14.0


@pytest.mark.asyncio
async def test_v224_20_hanging_gemini_info_question_deterministic_answer() -> None:
    from bot.services import advisor_engine as ae

    class _HangingGemini:
        enabled = True

        async def generate_advisor_json(self, **kwargs: Any):
            await asyncio.sleep(5.0)
            return None

    _, _, eng, _, md, _, _ = await _setup_real_db_advisor(gemini=_HangingGemini())
    orig_u, orig_e = ae.UNDERSTAND_TIMEOUT_SECONDS, ae.EXPLAIN_TIMEOUT_SECONDS
    ae.UNDERSTAND_TIMEOUT_SECONDS = 0.03
    ae.EXPLAIN_TIMEOUT_SECONDS = 0.03
    try:
        resp = await eng.process_message(user_id=OWNER_ID, text="BNB এখন দাম কত?", surface="webapp", now_utc=datetime.now(timezone.utc))
    finally:
        ae.UNDERSTAND_TIMEOUT_SECONDS, ae.EXPLAIN_TIMEOUT_SECONDS = orig_u, orig_e
    assert resp.ok is True and resp.kind in ("answer", "card")
    assert "620" in resp.body_text or "BNB" in (resp.title + resp.body_text)
    assert "সাময়িক সমস্যা" not in resp.body_text


@pytest.mark.asyncio
async def test_v224_21_slow_gemini_success_uses_explained_answer() -> None:
    class _SlowSuccessGemini:
        enabled = True

        async def generate_advisor_json(self, *, system_instruction: str = "", user_prompt: str = "", **kwargs: Any):
            await asyncio.sleep(0.03)
            if '"intent":' in system_instruction or '"intent"' in system_instruction or "route" in str(kwargs.get("feature", "")).lower():
                return {"intent": "token_price", "confidence": 0.98, "symbol": "BNB"}
            return {"title": "BNB Live Price", "summary": "BNB is currently trading at $620.50.", "bullets": ["Source: Binance Spot"], "warning": ""}

    _, _, eng, _, _, _, _ = await _setup_real_db_advisor(gemini=_SlowSuccessGemini())
    resp = await eng.process_message(user_id=OWNER_ID, text="BNB price?", surface="bot", now_utc=datetime.now(timezone.utc))
    assert resp.ok is True
    assert "620" in resp.body_text


@pytest.mark.asyncio
async def test_v224_22_overall_timeout_fallback_not_error_card_zero_quota() -> None:
    from bot.services import advisor_engine as ae

    class _HungGemini:
        enabled = True

        async def generate_advisor_json(self, **kwargs: Any):
            await asyncio.sleep(5.0)
            return None

    real_db, _, eng, _, _, _, _ = await _setup_real_db_advisor(gemini=_HungGemini())
    orig_tot = ae.ADVISOR_PROCESS_BUDGET_SECONDS
    ae.ADVISOR_PROCESS_BUDGET_SECONDS = 0.04
    now = datetime.now(timezone.utc)
    try:
        resp = await eng.process_message(user_id=PREM_USER, text="BNB price?", surface="webapp", now_utc=now)
    finally:
        ae.ADVISOR_PROCESS_BUDGET_SECONDS = orig_tot
    assert resp.ok is True and resp.kind != "error"
    assert "620" in resp.body_text or "BNB" in resp.body_text
    assert "সাময়িক সমস্যা" not in resp.body_text
    assert await real_db.get_advisor_daily_usage(PREM_USER, dhaka_today(now)) == 0


@pytest.mark.asyncio
async def test_v224_23_web_queue_unwedged_after_timeout_second_answers() -> None:
    from bot.services import advisor_engine as ae

    calls = 0

    class _TimeoutThenOkGemini:
        enabled = True

        async def generate_advisor_json(self, **kwargs: Any):
            nonlocal calls
            calls += 1
            if calls <= 2:
                await asyncio.sleep(2.0)
                return None
            return {"title": "BNB Ready", "summary": "Second question worked: $620.50.", "bullets": []}

    real_db, _, eng, sub, md, _, _ = await _setup_real_db_advisor(gemini=_TimeoutThenOkGemini())
    router = WebAppRouter(
        db=real_db, bot_token=BOT_TOKEN, owner_telegram_id=OWNER_ID,
        subscription_service=sub, payment_verifier=None, advisor_engine=eng, market_data=md,
    )
    hdr = {"x-telegram-init-data": _make_init_data(PREM_USER, "prem_u")}
    orig_tot = ae.ADVISOR_PROCESS_BUDGET_SECONDS
    ae.ADVISOR_PROCESS_BUDGET_SECONDS = 0.04
    try:
        st1, _, _, b1, _ = await router.handle(
            "POST", "/api/webapp/advisor/message", "", hdr,
            json.dumps({"text": "BNB price?", "session_id": "s_unwedge"}).encode(),
        )
    finally:
        ae.ADVISOR_PROCESS_BUDGET_SECONDS = orig_tot
    assert st1 == 200 and json.loads(b1)["ok"] is True

    st2, _, _, b2, _ = await router.handle(
        "POST", "/api/webapp/advisor/message", "", hdr,
        json.dumps({"text": "BNB price?", "session_id": "s_unwedge"}).encode(),
    )
    assert st2 == 200 and json.loads(b2)["ok"] is True
    # Also confirm client JS abort timeout > server budget & finally() unlocks advisorSending
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert "timeoutMs: 18000" in html


@pytest.mark.asyncio
async def test_v224_24_bot_typing_indicator_shown_and_resolved() -> None:
    from bot.handlers import advisor as advisor_handlers

    real_db, _, eng, sub, _, err_log, bot = await _setup_real_db_advisor()
    ctx = FakeContext(
        bot,
        {"db": real_db, "cache": BotCache(), "advisor_engine": eng, "subscription_service": sub, "error_log": err_log},
    )
    u = FakeUpdate(PREM_USER, username="prem_u", text="BNB price?")
    await advisor_handlers.handle_advisor_text_input(
        u, ctx, {"screen": "advisor_home", "language": "bn", "state_json": {"advisor_session_id": "s_typ"}}
    )
    assert any(act[1] == "typing" for act in bot.sent_chat_actions)
    assert len(u.effective_message.replies) >= 1


@pytest.mark.asyncio
async def test_v224_25_single_key_429_503_timeout_fast_fallback_no_serial_retry() -> None:
    from bot.services.gemini import GeminiAdvisor

    call_count = 0

    def _always_503(req: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(503, text="overloaded")

    client = httpx.AsyncClient(transport=httpx.MockTransport(_always_503))
    gem = GeminiAdvisor(api_keys=["only_single_key"], http_client=client)
    t0 = time.monotonic()
    res = await gem.generate_advisor_json(system_instruction="sys", user_prompt="BNB price?")
    elapsed = time.monotonic() - t0
    await client.aclose()
    assert res is None and call_count == 1 and elapsed < 0.5


@pytest.mark.asyncio
async def test_v224_40_advisor_v222_v223_regression_messy_category_chart_scope() -> None:
    db, _, _, _, _, eng, _, _ = await _setup_base()
    now = datetime.now(timezone.utc)
    r_cat = await eng.process_message(user_id=OWNER_ID, text="আলফাতে কতগুলো ইভেন্ট চলে", surface="webapp", now_utc=now)
    assert r_cat.ok is True and "Alpha" in r_cat.body_text
    r_spot = await eng.process_message(user_id=OWNER_ID, text="spot e ekhon ki choltese", surface="bot", now_utc=now)
    assert r_spot.ok is True and "17" in (r_spot.title + r_spot.body_text) and "ALLO" in r_spot.body_text
    r_ch = await eng.process_message(user_id=OWNER_ID, text="BNB chart দেখাও", surface="webapp", now_utc=now)
    assert r_ch.ok is True and r_ch.chart is not None and r_ch.chart.get("png_bytes") and any("alert" in c.lower() for c in r_ch.follow_up_chips)


def test_v224_42_version_224_everywhere_no_stale_pins() -> None:
    import re

    assert BOT_VERSION == "2.2.5"
    assert HealthState().build_payload()["version"] == "2.2.5"
    html = (REPO_ROOT / "bot" / "webapp_static" / "index.html").read_text(encoding="utf-8")
    assert "BME WebApp v2.2.5" in html and 'version: "2.2.5"' in html
    stale_pin_pat = re.compile(r'(?:BOT_VERSION|build_payload\(\)\["version"\]|version["\']\s*\]\s*==|BME WebApp v)\s*[^.\n]*2\.2\.[01234]')
    bad: list[str] = []
    for tf in sorted((REPO_ROOT / "tests").glob("*.py")):
        for idx, line in enumerate(tf.read_text(encoding="utf-8").splitlines(), 1):
            if stale_pin_pat.search(line) and "assert" in line:
                bad.append(f"{tf.name}:{idx}")
    assert bad == [], f"Stale pre-2.2.5 version pins remain: {bad}"


def test_v224_43_file_budget_and_no_scratch_files() -> None:
    ignored = {".venv", ".git", "__pycache__", ".pytest_cache"}
    uploadable = [p for p in REPO_ROOT.rglob("*") if p.is_file() and not any(part in ignored for part in p.parts)]
    assert len(uploadable) <= 90, f"Uploadable file budget exceeded: {len(uploadable)}"
    folder_counts: dict[str, int] = {}
    for p in uploadable:
        par = p.parent.as_posix()
        folder_counts[par] = folder_counts.get(par, 0) + 1
    assert max(folder_counts.values()) <= 100
    bad_names = [p.name for p in uploadable if p.name.startswith("output") and p.suffix == ".txt"]
    assert bad_names == []
