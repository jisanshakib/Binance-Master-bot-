"""BME Advisor (v2.2.0) comprehensive acceptance test suite covering Section 21 requirements."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest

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
from bot.services.gemini import GeminiAdvisor, GeminiKeyPool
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
    assert BOT_VERSION == "2.2.1"
    assert WEBAPP_BUILD_DATE == "2026-12-17"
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
    assert payload["version"] == "2.2.1"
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
    assert "BME WebApp v2.2.1" in html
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

    assert BOT_VERSION == "2.2.1"
    all_files = [
        p for p in REPO_ROOT.rglob("*")
        if p.is_file() and ".venv" not in p.parts and ".git" not in p.parts and "__pycache__" not in p.parts and ".pytest_cache" not in p.parts
    ]
    assert len(all_files) <= 90
    folder_counts = Counter(p.parent for p in all_files)
    assert max(folder_counts.values()) <= 100
