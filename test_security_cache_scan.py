"""Tests for Security Hardening, Async TTL Cache, Pagination, and Owner Full Scan (Reply Keyboard)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.checkers.announcements import parse_announcement_to_candidate
from bot.checkers.http_client import FetchError, OfficialBinanceClient
from bot.checkers.leaderboard import LeaderboardChecker
from bot.db import Database
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.handlers import start as start_handlers
from bot.security import (
    RateLimiter,
    is_safe_official_binance_url,
    sanitize_text,
)
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from bot.services.scanner import FullScanService, format_scan_summary
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)
from tests.test_acceptance import NOW_REF, OWNER_ID, SEASON_16_ANNOUNCEMENT, STRN_ANNOUNCEMENT


class CountingDatabase(InMemoryDatabase):
    def __init__(self) -> None:
        super().__init__()
        self.read_counts: dict[str, int] = {}

    def _bump(self, name: str) -> None:
        self.read_counts[name] = self.read_counts.get(name, 0) + 1

    def total_reads(self) -> int:
        return sum(self.read_counts.values())

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        self._bump("get_user")
        return await super().get_user(user_id)

    async def list_categories(self) -> list[dict[str, Any]]:
        self._bump("list_categories")
        return await super().list_categories()

    async def list_subcategories(self, category_id: int) -> list[dict[str, Any]]:
        self._bump("list_subcategories")
        return await super().list_subcategories(category_id)

    async def list_visible_events_for_subcategory(
        self, subcategory_id: int, language: str, now_utc: datetime | None = None
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        self._bump("list_visible_events")
        return await super().list_visible_events_for_subcategory(
            subcategory_id, language, now_utc
        )

    async def get_event_with_detail(
        self, event_id: str, language: str
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        self._bump("get_event_with_detail")
        return await super().get_event_with_detail(event_id, language)

    async def get_latest_leaderboard(self, event_id: str) -> dict[str, Any] | None:
        self._bump("get_latest_leaderboard")
        return await super().get_latest_leaderboard(event_id)


def test_security_url_and_input_validation() -> None:
    assert is_safe_official_binance_url("https://www.binance.com/en/support/announcement/detail/abc")
    assert is_safe_official_binance_url("https://web3.binance.com/en/earn/rwa-plume-nfxcf")
    assert is_safe_official_binance_url("https://binance.com/en/activity/spot")
    assert is_safe_official_binance_url("https://academy.binance.com/en/articles/test")

    assert not is_safe_official_binance_url("http://www.binance.com/en/support/announcement/detail/abc")
    assert not is_safe_official_binance_url("https://evil-binance.com/fake")
    assert not is_safe_official_binance_url("https://binance.com.evil.org/fake")
    assert not is_safe_official_binance_url("https://www.binance.com@evil.com/fake")
    assert not is_safe_official_binance_url("https://127.0.0.1/admin")

    dirty = "Hello\x00\x07 <script>alert(1)</script> " + ("A" * 500)
    clean = sanitize_text(dirty, max_length=50, allow_newlines=False)
    assert "\x00" not in clean and "\x07" not in clean and len(clean) <= 50


@pytest.mark.asyncio
async def test_security_ssrf_redirect_rate_limit_and_sql_allowlist() -> None:
    def _mock_transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/redirect-evil":
            return httpx.Response(302, headers={"Location": "https://evil.example.com/steal"})
        if request.url.path == "/huge":
            return httpx.Response(200, headers={"Content-Length": "99999999"}, content=b"{}")
        return httpx.Response(200, json={"ok": True})

    client = OfficialBinanceClient(max_bytes=1024)
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_mock_transport), follow_redirects=False
    )
    try:
        with pytest.raises(ValueError, match="Blocked non-official host"):
            await client.get_json("https://evil.example.com/api")
        with pytest.raises(ValueError, match="Blocked non-official host"):
            await client.get_json("https://www.binance.com/redirect-evil")
        with pytest.raises(FetchError, match="exceeds max size"):
            await client.get_json("https://www.binance.com/huge", raise_on_error=True)
    finally:
        await client.close()

    limiter = RateLimiter(max_actions=3, window_seconds=10.0)
    assert limiter.allow(99, now=100.0) is True
    assert limiter.allow(99, now=101.0) is True
    assert limiter.allow(99, now=102.0) is True
    assert limiter.allow(99, now=103.0) is False
    assert limiter.allow(100, now=103.0) is True
    assert limiter.allow(99, now=111.0) is True

    real_db = Database("postgres://postgres:pw@db.ref.supabase.co:5432/postgres?sslmode=require")
    with pytest.raises(ValueError, match="Disallowed column"):
        await real_db.update_event_fields(
            "12345678-1234-1234-1234-123456789abc",
            {"status = 'deleted'; DROP TABLE users; --": "x"},
        )


@pytest.mark.asyncio
async def test_security_non_owner_and_non_admin_blocked_from_admin_and_scan() -> None:
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")

    await db.upsert_user(5501, "helper_admin")
    await db.set_user_language(5501, "en")
    await db.add_admin(OWNER_ID, 5501, "helper_admin")

    await db.upsert_user(5502, "normal_user")
    await db.set_user_language(5502, "en")

    ctx = FakeContext(FakeBot(), {"db": db, "cache": BotCache()})

    # Owner SEES scan button (EN & BN)
    u_owner_en = FakeUpdate(OWNER_ID, text="/admin")
    await admin_handlers.admin_command(u_owner_en, ctx)
    assert "🔍 Check All Events & Add" in extract_button_texts(
        u_owner_en.effective_message.replies[0]["reply_markup"]
    )

    await db.set_user_language(OWNER_ID, "bn")
    u_owner_bn = FakeUpdate(OWNER_ID, text="/admin")
    await admin_handlers.admin_command(u_owner_bn, ctx)
    assert "🔍 সব ইভেন্ট চেক করে যোগ করো" in extract_button_texts(
        u_owner_bn.effective_message.replies[0]["reply_markup"]
    )

    # Appointed admin does NOT see scan button and typing the label manually returns Admin Panel (never runs scan!)
    u_adm = FakeUpdate(5501, text="/admin")
    await admin_handlers.admin_command(u_adm, ctx)
    assert "🔍 Check All Events & Add" not in extract_button_texts(
        u_adm.effective_message.replies[0]["reply_markup"]
    )
    r_adm_try = await tap_button(5501, "🔍 Check All Events & Add", ctx)
    assert "Admin Panel" in r_adm_try["text"]
    assert "Full Scan" not in r_adm_try["text"]

    # Direct server-side action invocation by appointed admin -> "Only the owner can do that."
    u_adm_direct = FakeUpdate(5501, text="🔍 Check All Events & Add")
    await admin_handlers.handle_admin_action(
        u_adm_direct, ctx, {}, {"action": "adm_scan_all"}
    )
    assert "Only the owner can do that." in u_adm_direct.effective_message.replies[0]["text"]

    # Normal user typing admin label manually gets Main Menu silently!
    r_norm = await tap_button(5502, "🔍 Check All Events & Add", ctx)
    assert "Binance Events Tracker" in r_norm["text"]
    assert "Admin" not in r_norm["text"]

    # Demoted admin is blocked IMMEDIATELY (admin auth NEVER cached!)
    await db.remove_admin(OWNER_ID, 5501)
    u_demoted = FakeUpdate(5501, text="/admin")
    await admin_handlers.admin_command(u_demoted, ctx)
    assert "Binance Events Tracker" in u_demoted.effective_message.replies[0]["text"]


@pytest.mark.asyncio
async def test_cache_hits_invalidation_and_bn_en_isolation() -> None:
    db = CountingDatabase()
    cache = BotCache()
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot, cache=cache)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(6101, "en_user")
    await db.set_user_language(6101, "en")
    await db.upsert_user(6102, "bn_user")
    await db.set_user_language(6102, "bn")

    ctx = FakeContext(
        bot,
        {"db": db, "cache": cache, "event_service": svc, "notifier": notifier},
    )

    cand = parse_announcement_to_candidate(
        "spot-cache-s16",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    ev_id = ev["id"]
    await svc.admin_edit_field(
        OWNER_ID, ev_id, "title", "bn", "স্পট টুর্নামেন্ট সিজন ১৬ (বাংলা)"
    )

    # First open EN -> warms detail cache
    await browse_handlers.show_event_detail(FakeUpdate(6101, text="open"), ctx, ev_id)
    reads_after_first = db.total_reads()

    # Second open EN -> ZERO DB reads!
    u_en_hit = FakeUpdate(6101, text="open")
    await browse_handlers.show_event_detail(u_en_hit, ctx, ev_id)
    assert db.total_reads() == reads_after_first
    assert "🏆 <b>Spot Season 16</b>" in u_en_hit.effective_message.replies[0]["text"]
    assert "💰 Prize: 400 BNB" in u_en_hit.effective_message.replies[0]["text"]

    # Open SAME event in BN -> separate BN cache!
    u_bn = FakeUpdate(6102, text="open")
    await browse_handlers.show_event_detail(u_bn, ctx, ev_id)
    bn_text = u_bn.effective_message.replies[0]["text"]
    assert "স্পট টুর্নামেন্ট সিজন ১৬ (বাংলা)" in bn_text
    assert "📊 Pair: ETH/USDC · SIGN/USDT" in bn_text
    assert "🎯 সর্বনিম্ন volume: 500 USD" in bn_text

    # Second BN open -> ZERO DB reads!
    reads_after_bn = db.total_reads()
    await browse_handlers.show_event_detail(FakeUpdate(6102, text="open"), ctx, ev_id)
    assert db.total_reads() == reads_after_bn

    # Edit in EN -> invalidates detail cache immediately
    await svc.admin_edit_field(OWNER_ID, ev_id, "title", "en", "Spot S16 Edited Title")
    u_en_after = FakeUpdate(6101, text="open")
    await browse_handlers.show_event_detail(u_en_after, ctx, ev_id)
    assert "Spot S16 Edited Title" in u_en_after.effective_message.replies[0]["text"]

    # Leaderboard update -> invalidates detail cache immediately
    lb = LeaderboardChecker(http_client=None, db=db, notifier=notifier, cache=cache)
    await lb.process_snapshot(
        ev,
        [{"rank": 1, "user_masked": "zz***9", "volume": "$2,000,000", "reward": "4 BNB"}],
        total_participants=1500,
        after_1000_count=500,
        after_1000_total_volume=Decimal("250000"),
    )
    u_en_lb = FakeUpdate(6101, text="open")
    await browse_handlers.show_event_detail(u_en_lb, ctx, ev_id)
    assert "500 users" in u_en_lb.effective_message.replies[0]["text"]
    assert "$250,000" in u_en_lb.effective_message.replies[0]["text"]
    assert "zz***9" not in u_en_lb.effective_message.replies[0]["text"]

    # Hide event -> invalidates cache immediately so user CANNOT see cached detail!
    await admin_handlers._admin_toggle_hide(FakeUpdate(OWNER_ID, text="hide"), ctx, ev_id, True)
    u_en_hidden = FakeUpdate(6101, text="open")
    await browse_handlers.show_event_detail(u_en_hidden, ctx, ev_id)
    assert "no longer available" in u_en_hidden.effective_message.replies[0]["text"]


@pytest.mark.asyncio
async def test_http_client_etag_304_and_negative_cache_and_bad_parse() -> None:
    calls = {"n": 0}

    def _transport(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if request.url.path == "/etag-test":
            if request.headers.get("If-None-Match") == '"v1"':
                return httpx.Response(304)
            return httpx.Response(200, headers={"ETag": '"v1"'}, json={"data": [1, 2, 3]})
        if request.url.path == "/bad-json":
            return httpx.Response(200, content=b"{not valid json")
        return httpx.Response(503)

    client = OfficialBinanceClient(cache_ttl=0.01, stale_ttl=5.0, negative_ttl=10.0)
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_transport), follow_redirects=False
    )
    try:
        assert await client.get_json("https://www.binance.com/etag-test") == {"data": [1, 2, 3]}
        await asyncio.sleep(0.02)
        assert await client.get_json("https://www.binance.com/etag-test") == {"data": [1, 2, 3]}
        assert calls["n"] == 2
        assert await client.get_json("https://www.binance.com/bad-json") is None
        assert "https://www.binance.com/bad-json" not in client._http_cache
    finally:
        await client.close()


class FakeDiscoveryChecker:
    def __init__(
        self,
        candidates: list[EventCandidate] | None = None,
        *,
        fail_with: Exception | None = None,
        delay: float = 0.0,
    ) -> None:
        self._candidates = candidates or []
        self._fail_with = fail_with
        self._delay = delay

    async def discover_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._fail_with is not None:
            raise self._fail_with
        return list(self._candidates)

    async def discover_defi_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
        return await self.discover_candidates(bypass_cache=bypass_cache)

    async def discover_booster_candidates(self, *, bypass_cache: bool = False) -> list[EventCandidate]:
        return []


@pytest.mark.asyncio
async def test_owner_scan_adds_missing_skips_existing_and_never_resurrects_hidden_or_deleted() -> None:
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(7101, "subscriber")
    await db.set_user_language(7101, "en")

    notifier = NotificationService(db=db, bot=bot, cache=cache)
    svc = EventService(db=db, notifier=notifier, cache=cache)

    cand_existing = parse_announcement_to_candidate(
        "spot-existing",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    await svc.ingest_candidate(cand_existing, now_utc=NOW_REF, notify=False)

    cand_hidden = EventCandidate(
        source="binance_web3_defi",
        source_event_id="defi-hidden",
        event_type="defi",
        start_at=NOW_REF - timedelta(days=1),
        end_at=NOW_REF + timedelta(days=15),
        prize_pool_text="50,000 USDC",
        official_url="https://web3.binance.com/en/earn/hidden-vault",
        detail_en={
            "title": "Hidden Vault",
            "short_title": "Hidden Vault",
            "how_to_join": "Deposit USDC",
            "extra_json": {
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "lock_period": "30 days",
            },
        },
    )
    ev_hidden, _ = await svc.ingest_candidate(cand_hidden, now_utc=NOW_REF, notify=False)
    await db.update_event_fields(ev_hidden["id"], {"is_hidden": True})

    cand_deleted = EventCandidate(
        source="binance_web3_booster",
        source_event_id="booster-deleted",
        event_type="booster",
        start_at=NOW_REF - timedelta(days=1),
        end_at=NOW_REF + timedelta(days=15),
        prize_pool_text="100,000 TKN",
        official_url="https://web3.binance.com/en/booster/deleted-proj",
        detail_en={
            "title": "Deleted Booster",
            "short_title": "Deleted Booster",
            "how_to_join": "Complete quests",
            "extra_json": {"quests": [{"action": "Swap $20", "verification": "On-chain"}]},
        },
    )
    ev_deleted, _ = await svc.ingest_candidate(cand_deleted, now_utc=NOW_REF, notify=False)
    await db.update_event_fields(ev_deleted["id"], {"status": "deleted"})

    cand_new_strn = parse_announcement_to_candidate(
        "alpha-strn-missing",
        "Binance Alpha STRN Trading Competition",
        STRN_ANNOUNCEMENT,
    )

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={
            "announcements": FakeDiscoveryChecker([cand_existing, cand_new_strn]),
            "web3": FakeDiscoveryChecker([cand_hidden, cand_deleted]),
            "alpha": FakeDiscoveryChecker(fail_with=FetchError("HTTP 503 from Alpha API")),
        },
        cooldown_seconds=30.0,
    )
    ctx = FakeContext(
        bot,
        {"db": db, "cache": cache, "event_service": svc, "notifier": notifier, "scanner": scanner},
    )

    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    r_scan = await tap_button(OWNER_ID, "🔍 Check All Events & Add", ctx)
    final_summary = r_scan["text"]

    assert "Newly added: <b>1</b>" in final_summary
    assert "Already in bot / skipped: <b>3</b>" in final_summary
    assert "Binance Alpha STRN Trading Competition" in final_summary
    assert "Failed Sources" in final_summary
    assert "HTTP 503 from Alpha API" in final_summary
    assert (await db.get_event(ev_hidden["id"]))["is_hidden"] is True
    assert (await db.get_event(ev_deleted["id"]))["status"] == "deleted"
    assert any(m["chat_id"] == 7101 and "STRN" in m["text"] for m in bot.sent_messages)
    assert any(a["action"] == "owner_full_scan" and a["admin_id"] == OWNER_ID for a in db.store.audit_log)

    # Go back and tap scan again immediately -> cooldown!
    await tap_button(OWNER_ID, "⬅️ Back", ctx)
    r_cool = await tap_button(OWNER_ID, "🔍 Check All Events & Add", ctx)
    assert "Please wait" in r_cool["text"]


@pytest.mark.asyncio
async def test_owner_scan_blocks_concurrent_second_tap() -> None:
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    svc = EventService(db=db)

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={"announcements": FakeDiscoveryChecker([], delay=0.15)},
        cooldown_seconds=0.0,
    )
    task1 = asyncio.create_task(scanner.run_full_scan(owner_id=OWNER_ID))
    await asyncio.sleep(0.02)
    report2 = await scanner.run_full_scan(owner_id=OWNER_ID)
    report1 = await task1

    assert report2.status == "already_running"
    assert "already running" in format_scan_summary(report2, "en").lower()
    assert report1.status == "completed"


@pytest.mark.asyncio
async def test_subcategory_list_pagination() -> None:
    db = InMemoryDatabase()
    cache = BotCache()
    svc = EventService(db=db, cache=cache)
    await db.upsert_user(7201, "pager")
    await db.set_user_language(7201, "en")

    for i in range(12):
        cand = EventCandidate(
            source="binance_web3_defi",
            source_event_id=f"defi-page-{i}",
            event_type="defi",
            start_at=NOW_REF - timedelta(days=1),
            end_at=NOW_REF + timedelta(days=2 + i),
            prize_pool_text=f"{10000 + i} USDC",
            official_url=f"https://web3.binance.com/en/earn/vault-{i}",
            detail_en={
                "title": f"Vault #{i}",
                "short_title": f"Vault #{i}",
                "how_to_join": "Subscribe",
                "extra_json": {
                    "deposit_token": "USDC",
                    "min_deposit": "100 USDC",
                    "lock_period": "7 days",
                },
            },
        )
        await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)

    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache})
    await start_handlers.menu_command(FakeUpdate(7201, text="/menu"), ctx)
    await tap_button(7201, "🌐 Binance Web3", ctx)
    r_p0 = await tap_button(7201, "📌 DeFi Event", ctx)
    p0_btns = extract_button_texts(r_p0["reply_markup"])
    assert sum(1 for b in p0_btns if b.startswith("🏆")) == 10
    assert "Next ▶️" in p0_btns

    r_p1 = await tap_button(7201, "Next ▶️", ctx)
    p1_btns = extract_button_texts(r_p1["reply_markup"])
    assert sum(1 for b in p1_btns if b.startswith("🏆")) == 2
    assert "◀️ Previous" in p1_btns

    r_back_p0 = await tap_button(7201, "◀️ Previous", ctx)
    assert sum(1 for b in extract_button_texts(r_back_p0["reply_markup"]) if b.startswith("🏆")) == 10
