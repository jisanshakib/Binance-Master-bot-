"""Tests for Owner Panel env-authoritative role fix, Strict Role Separation, and DeFi Detection."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from bot.cache import BotCache
from bot.checkers.announcements import classify_announcement, parse_announcement_to_candidate
from bot.checkers.http_client import FetchError
from bot.config import Settings, load_settings, parse_owner_telegram_id
from bot.handlers import admin as admin_handlers
from bot.handlers import start as start_handlers
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.scanner import FullScanService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)
from tests.test_acceptance import NOW_REF

TEST_BOT_TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
TEST_DB_URL = (
    "postgresql://postgres.projref:SuperSecretPw"
    "@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
)
TEST_OWNER_ID = 777001
TEST_ADMIN_ID = 777002
TEST_PUBLIC_ID = 777003

NFXCF_DEFI_ANNOUNCEMENT = """
Binance Wallet RWA Earn: Plume FALX Structured Credit Facility (nFXCF) — Share $50,000 in BNB!
Promotion Period: 2026-12-01 00:00 (UTC) to 2027-01-29 23:59 (UTC)
Subscribe at least 100 USDC into the Plume NestVault FALX Structured Credit Facility via Binance Wallet > Discover > DeFi to receive nFXCF receipt tokens.
Estimated yield: ~11.5% APY (changes dynamically).
Hold period: hold the receipt token nFXCF throughout the promotion period.
Redemption rules: Regular redemption is monthly and funds may take 45-90 days; instant redemption if available carries a 0.15% fee.
Reward pool: $50,000 in BNB equally shared by eligible 100+ USDC subscribers.
"""

INCOMPLETE_RWA_ANNOUNCEMENT = """
Introducing RWA Earn: Explore Real-World Asset Yield Opportunities in Binance Wallet
Binance Wallet is introducing RWA Earn, a dedicated hub within Binance Wallet DeFi that brings together institutional-grade tokenized real-world asset (RWA) products in one place.
Following the RWA Earn launch, an RWA Season campaign with a total of $1,000,000 worth of rewards with Bitwise, Ember, Plume, Unitas will be accessible on Binance Wallet.
Flexible products may still have redemption processing periods. Expected APY is not guaranteed and may fluctuate.
"""


def _make_settings(owner_raw: Any = TEST_OWNER_ID) -> Settings:
    return Settings(
        bot_token=TEST_BOT_TOKEN,
        owner_telegram_id=owner_raw,
        database_url=TEST_DB_URL,
    )


def test_owner_env_parsing_handles_whitespace_quotes_and_rejects_invalid_secret_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert parse_owner_telegram_id(TEST_OWNER_ID) == TEST_OWNER_ID
    assert parse_owner_telegram_id(f"  {TEST_OWNER_ID}  ") == TEST_OWNER_ID
    assert parse_owner_telegram_id(f'"{TEST_OWNER_ID}"') == TEST_OWNER_ID
    assert parse_owner_telegram_id(f" '{TEST_OWNER_ID}' ") == TEST_OWNER_ID

    cfg = _make_settings(f'  "{TEST_OWNER_ID}"  ')
    assert cfg.owner_telegram_id == TEST_OWNER_ID
    assert isinstance(cfg.owner_telegram_id, int)

    for bad in ("", "   ", "not_a_number", "0", "-55", "@owner_handle", "123abc"):
        with pytest.raises(ValueError) as exc_info:
            parse_owner_telegram_id(bad)
        # Never echoes the raw invalid value
        if bad.strip():
            assert bad.strip() not in str(exc_info.value)

    # Missing OWNER_TELEGRAM_ID fails load_settings clearly without leaking secrets
    monkeypatch.setenv("BOT_TOKEN", TEST_BOT_TOKEN)
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.delenv("OWNER_TELEGRAM_ID", raising=False)
    with pytest.raises(RuntimeError, match="OWNER_TELEGRAM_ID"):
        load_settings(env_file=None)


@pytest.mark.asyncio
async def test_owner_start_and_menu_open_owner_panel_directly_bn_and_en_without_db_row() -> None:
    """Env OWNER_TELEGRAM_ID works even when DB admins table is EMPTY; opens Owner Panel on /start & /menu."""
    db = InMemoryDatabase()  # Notice: ensure_owner() is NOT called!
    cache = BotCache()
    settings = _make_settings(f' "{TEST_OWNER_ID}" ')
    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache, "settings": settings})

    # First /start -> language prompt
    u1 = FakeUpdate(TEST_OWNER_ID, username="boss", text="/start")
    await start_handlers.start_command(u1, ctx)
    assert extract_button_texts(u1.effective_message.replies[0]["reply_markup"]) == ["বাংলা", "English"]

    # Choose বাংলা -> goes STRAIGHT to Owner Panel in Bengali (NO public categories!)
    r_bn = await tap_button(TEST_OWNER_ID, "বাংলা", ctx)
    assert "ওনার প্যানেল" in r_bn["text"]
    bn_btns = extract_button_texts(r_bn["reply_markup"])
    assert "🔍 সব ইভেন্ট চেক করে যোগ করো" in bn_btns
    assert "👥 অ্যাডমিন পরিচালনা" in bn_btns
    assert "🧾 এরর লগ" in bn_btns
    assert "🌐 ভাষা: বাংলা / English" in bn_btns
    assert not any("বাইন্যান্স ইন্টারনাল" in b for b in bn_btns)
    assert not any("বাইন্যান্স ওয়েব৩" in b for b in bn_btns)
    assert not any("বাইন্যান্স আলফা" in b for b in bn_btns)
    assert "🏠 মূল মেনু" not in bn_btns

    # /menu opens Owner Panel directly too
    u_menu = FakeUpdate(TEST_OWNER_ID, username="boss", text="/menu")
    await start_handlers.menu_command(u_menu, ctx)
    assert "ওনার প্যানেল" in u_menu.effective_message.replies[0]["text"]

    # Switch panel language to English via panel button
    r_lang = await tap_button(TEST_OWNER_ID, "🌐 ভাষা: বাংলা / English", ctx)
    assert extract_button_texts(r_lang["reply_markup"]) == ["বাংলা", "English"]
    r_en = await tap_button(TEST_OWNER_ID, "English", ctx)
    assert "Owner Panel" in r_en["text"]
    en_btns = extract_button_texts(r_en["reply_markup"])
    assert "🔍 Check All Events & Add" in en_btns
    assert "👥 Manage Admins" in en_btns
    assert "🧾 Error Logs" in en_btns
    assert "➕ Add Event Manually" in en_btns
    assert "📋 All Events" in en_btns
    assert "📊 Stats" in en_btns
    assert "🌐 Language: বাংলা / English" in en_btns
    assert not any("Binance Internal" in b for b in en_btns)
    assert "🏠 Main Menu" not in en_btns

    # Even if a stale public action is dispatched directly for owner, strict separation routes back to Owner Panel
    u_pub = FakeUpdate(TEST_OWNER_ID, text="🏦 Binance Internal")
    await start_handlers._execute_mapped_action(
        u_pub, ctx, {}, {"action": "cat", "category_id": 1}
    )
    assert "Owner Panel" in u_pub.effective_message.replies[0]["text"]


@pytest.mark.asyncio
async def test_admin_and_public_strict_role_separation_and_role_change_invalidation() -> None:
    """Admins get Admin Panel only; public gets Public Menu only; role transitions invalidate old keyboards."""
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    settings = _make_settings(TEST_OWNER_ID)
    ctx = FakeContext(bot, {"db": db, "cache": cache, "settings": settings})

    # Seed public user who initially uses Public Main Menu
    await db.upsert_user(TEST_PUBLIC_ID, "alice")
    await db.set_user_language(TEST_PUBLIC_ID, "en")
    u_pub_start = FakeUpdate(TEST_PUBLIC_ID, username="alice", text="/start")
    await start_handlers.start_command(u_pub_start, ctx)
    pub_btns = extract_button_texts(u_pub_start.effective_message.replies[0]["reply_markup"])
    assert any("Binance Internal" in b for b in pub_btns)
    assert "🔍 Check All Events & Add" not in pub_btns
    assert "👥 Manage Admins" not in pub_btns

    # Public user sending /admin or typing owner/admin labels -> silently returns Public Main Menu
    u_pub_adm = FakeUpdate(TEST_PUBLIC_ID, username="alice", text="/admin")
    await admin_handlers.admin_command(u_pub_adm, ctx)
    assert "Binance Events Tracker" in u_pub_adm.effective_message.replies[0]["text"]
    r_typed = await tap_button(TEST_PUBLIC_ID, "🔍 Check All Events & Add", ctx)
    assert "Binance Events Tracker" in r_typed["text"]
    assert "Owner Panel" not in r_typed["text"]

    # Owner appoints TEST_ADMIN_ID (previously public with an active public session!)
    await db.upsert_user(TEST_OWNER_ID, "boss")
    await db.set_user_language(TEST_OWNER_ID, "en")
    await db.upsert_user(TEST_ADMIN_ID, "mod_user")
    await db.set_user_language(TEST_ADMIN_ID, "en")
    await start_handlers.start_command(FakeUpdate(TEST_ADMIN_ID, username="mod_user", text="/start"), ctx)
    assert (await db.get_user_session(TEST_ADMIN_ID))["screen"] == "main_menu"

    # Appoint via Owner Panel flow
    await start_handlers.start_command(FakeUpdate(TEST_OWNER_ID, username="boss", text="/start"), ctx)
    await tap_button(TEST_OWNER_ID, "👥 Manage Admins", ctx)
    await tap_button(TEST_OWNER_ID, "➕ Add Admin", ctx)
    await tap_button(TEST_OWNER_ID, str(TEST_ADMIN_ID), ctx)
    await tap_button(TEST_OWNER_ID, "✅ Yes", ctx)

    # Old public session was invalidated!
    assert await db.get_user_session(TEST_ADMIN_ID) is None

    # Appointed admin /start & /menu -> Admin Panel ONLY (no public categories, no owner-only buttons)
    u_mod_start = FakeUpdate(TEST_ADMIN_ID, username="mod_user", text="/start")
    await start_handlers.start_command(u_mod_start, ctx)
    mod_btns = extract_button_texts(u_mod_start.effective_message.replies[0]["reply_markup"])
    assert "Admin Panel" in u_mod_start.effective_message.replies[0]["text"]
    assert "📋 All Events" in mod_btns
    assert "🧾 Error Logs" in mod_btns
    assert "🔍 Check All Events & Add" not in mod_btns
    assert "👥 Manage Admins" not in mod_btns
    assert not any("Binance Internal" in b for b in mod_btns)

    # Admin cannot invoke owner-only action
    u_forged = FakeUpdate(TEST_ADMIN_ID, text="forged")
    await admin_handlers.handle_admin_action(u_forged, ctx, {}, {"action": "adm_admins"})
    assert "Only the owner can do that." in u_forged.effective_message.replies[0]["text"]

    # Owner removes admin -> admin session is immediately invalidated!
    await tap_button(TEST_OWNER_ID, "❌ Remove @mod_user", ctx)
    assert await db.get_user_session(TEST_ADMIN_ID) is None

    # Demoted user tapping old admin label CANNOT run admin action -> gets Public Main Menu!
    r_demoted_tap = await tap_button(TEST_ADMIN_ID, "📋 All Events", ctx)
    assert "Binance Events Tracker" in r_demoted_tap["text"]
    assert "Manage Events" not in r_demoted_tap["text"]

    # Next /start opens Public Main Menu
    u_mod_after = FakeUpdate(TEST_ADMIN_ID, username="mod_user", text="/start")
    await start_handlers.start_command(u_mod_after, ctx)
    assert "Binance Events Tracker" in u_mod_after.effective_message.replies[0]["text"]


def test_defi_classification_distinguishes_defi_from_spot_alpha_booster_and_noise() -> None:
    # True DeFi events
    assert (
        classify_announcement(
            "Introducing RWA Earn: Explore Real-World Asset Yield Opportunities in Binance Wallet",
            INCOMPLETE_RWA_ANNOUNCEMENT,
        )
        == "defi"
    )
    assert (
        classify_announcement(
            "Introducing RWA Earn: Explore Real-World Asset Yield Opportunities in Binance Wallet",
            "",
        )
        == "defi"
    )
    assert (
        classify_announcement(
            "Binance Wallet RWA Earn: Plume FALX Structured Credit Facility (nFXCF)",
            NFXCF_DEFI_ANNOUNCEMENT,
        )
        == "defi"
    )
    assert (
        classify_announcement(
            "Binance Wallet DeFi: Subscribe USDC to Concrete Vault and Earn 8.5% APR",
            "Deposit 100 USDC into Concrete Vault on Binance Wallet to receive ctDefiUSDT receipt tokens.",
        )
        == "defi"
    )

    # Must distinguish Spot / Alpha / Booster accurately
    assert (
        classify_announcement(
            "Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
            "Spot trading tournament",
        )
        == "spot_tournament"
    )
    assert (
        classify_announcement(
            "Binance Alpha Trading Competition: Trade Concrete (CT) and Share $200K Worth of Rewards",
            "Purchase Concrete (CT) on Binance Alpha.",
        )
        == "alpha_trading"
    )
    assert (
        classify_announcement(
            "Binance Wallet Booster Campaign: Complete Quests to Share 500,000 TKN",
            "Pre-TGE Booster Campaign with Alpha Points check and on-chain deposit quest.",
        )
        == "booster"
    )
    assert (
        classify_announcement(
            "Binance Alpha Points Airdrop: Claim 60 CYS",
            "Requires 245 Alpha Points.",
        )
        == "alpha_points"
    )

    # Noise / non-DeFi exclusions
    assert (
        classify_announcement(
            "Binance Earn: Enjoy Up to 5% APR with USDC Flexible Products (2026-12-12)",
            "Subscribe to USDC Simple Earn Flexible Products on Binance.",
        )
        is None
    )
    assert (
        classify_announcement(
            "Wallet Maintenance for Bitcoin (BTC) Network - 2026-12-10",
            "Deposits and withdrawals suspended during wallet maintenance.",
        )
        is None
    )
    assert (
        classify_announcement(
            "Binance Wallet to Discontinue Support for Zeta",
            "Binance Wallet will discontinue support for Zeta network.",
        )
        is None
    )
    assert (
        classify_announcement(
            "Binance Will Add Predict (PREDICT) on Earn, Buy Crypto, Convert, VIP Loan, Margin & Futures",
            "New listing announcement.",
        )
        is None
    )


@pytest.mark.asyncio
async def test_defi_nfxcf_fixture_parse_dedup_needs_review_and_owner_scan_summary() -> None:
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    svc = EventService(db=db, error_log=err_log)
    await db.ensure_owner(TEST_OWNER_ID)

    # 1. Full nFXCF fixture parses cleanly and publishes to defi_event
    nfxcf_cand = parse_announcement_to_candidate(
        "rwa-plume-nfxcf-2026",
        "Binance Wallet RWA Earn: Plume FALX Structured Credit Facility (nFXCF)",
        NFXCF_DEFI_ANNOUNCEMENT,
    )
    assert nfxcf_cand is not None
    assert nfxcf_cand.event_type == "defi"
    assert nfxcf_cand.start_at == datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    assert nfxcf_cand.end_at == datetime(2027, 1, 29, 23, 59, tzinfo=timezone.utc)
    assert nfxcf_cand.prize_pool_text == "50,000 BNB"
    extra = nfxcf_cand.detail_en["extra_json"]
    assert extra["deposit_token"] == "USDC"
    assert extra["min_deposit"] == "100 USDC"
    assert extra["receipt_token_symbol"] == "nFXCF"
    assert "Plume" in extra["protocol"]
    assert "11.5% APY" in extra["apy"]
    assert "45-90 days" in extra["redemption_rules"]

    # 2. Incomplete RWA Earn fixture (like live a083ee130bf34f3cb36d00364a8e3351) is NOT dropped silently -> needs_review!
    rwa_cand = parse_announcement_to_candidate(
        "a083ee130bf34f3cb36d00364a8e3351",
        "Introducing RWA Earn: Explore Real-World Asset Yield Opportunities in Binance Wallet",
        INCOMPLETE_RWA_ANNOUNCEMENT,
    )
    assert rwa_cand is not None
    assert rwa_cand.event_type == "defi"
    assert rwa_cand.start_at is None and rwa_cand.end_at is None
    assert rwa_cand.prize_pool_text == "1,000,000 USD"

    class _FakeCms:
        async def discover_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            return [nfxcf_cand, rwa_cand]

    class _FailingWeb3:
        async def discover_defi_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            raise FetchError("HTTP 404 from Web3 Discover DeFi API")

        async def discover_booster_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
            raise FetchError("HTTP 404 from Web3 Discover Booster API")

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={"announcements": _FakeCms(), "web3": _FailingWeb3()},
        cooldown_seconds=0.0,
        error_log=err_log,
    )

    report = await scanner.run_full_scan(owner_id=TEST_OWNER_ID, now_utc=NOW_REF)
    assert report.defi_found == 2
    assert report.defi_added == 1
    assert report.defi_needs_review == 1
    assert len(report.failed_sources) == 2

    # nFXCF published & visible; incomplete RWA saved as needs_review (NOT visible to users) & logged!
    nfxcf_ev = await db.get_event_by_source("binance_announcement", "rwa-plume-nfxcf-2026")
    rwa_ev = await db.get_event_by_source("binance_announcement", "a083ee130bf34f3cb36d00364a8e3351")
    assert nfxcf_ev is not None and nfxcf_ev["needs_review"] is False
    assert rwa_ev is not None and rwa_ev["needs_review"] is True
    assert "Start and end timestamps" in (rwa_ev["review_reason"] or "")
    assert any(e["component"] == "web3" for e in db.store.error_logs)
    assert any(e["error_type"] == "ValidationError" for e in db.store.error_logs)

    # Second scan deduplicates cleanly (no duplicate DeFi inserts)
    report2 = await scanner.run_full_scan(owner_id=TEST_OWNER_ID, now_utc=NOW_REF)
    assert report2.defi_found == 2
    assert report2.defi_added == 0
    assert report2.defi_skipped == 2
