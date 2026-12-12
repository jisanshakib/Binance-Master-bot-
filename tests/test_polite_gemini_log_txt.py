"""Tests for Part 1 (Polite Leaderboard Fetching), Part 2 (Guarded Gemini), and Part 3 (Error Logs .txt Download)."""

from __future__ import annotations

import asyncio
import json
import pathlib
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.checkers.announcements import AnnouncementChecker, parse_announcement_to_candidate
from bot.checkers.http_client import FetchError, OfficialBinanceClient, parse_retry_after
from bot.checkers.leaderboard import (
    GROWTH_PAAS_SUMMARY_URL,
    LeaderboardChecker,
    fetch_growth_paas_leaderboard,
)
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.services.error_log import (
    ErrorLogService,
    ErrorSecretRedactor,
    format_error_logs_txt_report,
)
from bot.services.events import EventService
from bot.services.gemini import (
    AI_LABEL_BN,
    AI_LABEL_EN,
    GeminiAdvisor,
)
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
from tests.test_leaderboard_extraction import _make_growth_paas_rows
from tests.test_spot_short_card import SEASON_15_SENT_ANNOUNCEMENT

BOT_ROOT = pathlib.Path(__file__).resolve().parent.parent / "bot"


# ======================================================================
# PART 1 — Polite Leaderboard Fetching & No-Evasion Static Audit
# ======================================================================
@pytest.mark.asyncio
async def test_polite_fetch_concurrency_cap_page_delay_retry_after_and_backoff() -> None:
    """Verify max concurrency <=2, jittered page delay, Retry-After header, and 429/403/202 backoff."""
    rid = 100048550
    all_rows = _make_growth_paas_rows(450, rid)
    in_flight = 0
    max_in_flight = 0
    recorded_sleeps: list[float] = []

    async def _fake_sleep(secs: float) -> None:
        recorded_sleeps.append(secs)
        await asyncio.sleep(0.005)

    async def _async_handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.01)
            body = json.loads(request.content.decode("utf-8"))
            page_idx = int(body["pageIndex"])
            start = (page_idx - 1) * 100
            return httpx.Response(
                200,
                json={
                    "code": "000000",
                    "success": True,
                    "data": {
                        "eligibleUserCount": 450,
                        "updatedTime": 1797098399000,
                        "resourceSummaryList": {
                            "total": 450,
                            "data": all_rows[start : start + 100],
                        },
                    },
                },
            )
        finally:
            in_flight -= 1

    client = OfficialBinanceClient(sleep_fn=_fake_sleep, jitter_fn=lambda a, b: (a + b) / 2)
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_async_handler), follow_redirects=False
    )
    try:
        res = await fetch_growth_paas_leaderboard(
            client,
            rid,
            concurrency=2,
            page_delay_range=(0.15, 0.35),
            sleep_fn=_fake_sleep,
            jitter_fn=lambda a, b: 0.25,
        )
    finally:
        await client.close()

    assert res is not None
    assert res.ranked_total == 450
    # Concurrency strictly capped at 2!
    assert max_in_flight <= 2
    # Delay applied for pages 2..5 (4 pages)
    assert len(recorded_sleeps) == 4
    assert all(0.15 <= s <= 0.35 for s in recorded_sleeps)

    # Verify Retry-After parsing (integer + HTTP-date) & 429/403/202 backoff
    assert parse_retry_after("120") == 120.0
    assert parse_retry_after("99999") == 900.0  # bounded cap

    calls = {"429": 0, "403": 0, "202": 0}

    def _block_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "test429" in path:
            calls["429"] += 1
            return httpx.Response(429, headers={"Retry-After": "120"})
        if "test403" in path:
            calls["403"] += 1
            return httpx.Response(403)
        calls["202"] += 1
        return httpx.Response(202, headers={"x-amzn-waf-action": "challenge"})

    c2 = OfficialBinanceClient(sleep_fn=_fake_sleep, jitter_fn=lambda a, b: 1.0)
    c2._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_block_handler), follow_redirects=False
    )
    try:
        with pytest.raises(FetchError) as exc429:
            await c2.post_json("https://www.binance.com/bapi/test429", {"a": 1}, raise_on_error=True)
        assert exc429.value.status_code == 429
        assert exc429.value.retry_after == 120.0
        # Large Retry-After (>5s) did NOT inline-retry (no retry storm!)
        assert calls["429"] == 1
        assert c2.backoff_remaining("https://www.binance.com/bapi/test429") >= 115.0

        with pytest.raises(FetchError) as exc403:
            await c2.post_json("https://www.binance.com/bapi/test403", {"a": 1}, raise_on_error=True)
        assert exc403.value.status_code == 403
        assert calls["403"] == 1
        assert c2.backoff_remaining("https://www.binance.com/bapi/test403") >= 55.0

        st202 = await c2.get_text_with_status("https://www.binance.com/en/test202", raise_on_error=True)
        assert st202 == (202, "")
        assert calls["202"] == 1
        assert c2.backoff_remaining("https://www.binance.com/en/test202") >= 55.0
    finally:
        await c2.close()


@pytest.mark.asyncio
async def test_polite_cache_first_manual_cooldown_global_lock_and_unchanged_no_rewrite() -> None:
    """User tap = zero HTTP; manual Update Leaderboard respects cooldown; global lock serializes S15+S16; unchanged hash = no DB rewrite."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(7701, "public_user")
    await db.set_user_language(7701, "en")

    cache = BotCache()
    bot = FakeBot()
    notifier = NotificationService(bot=bot, db=db)
    svc = EventService(db=db, cache=cache)

    c15 = parse_announcement_to_candidate(
        "s15-polite",
        "Spot Trading Tournament Season 15: Trade to Share Up to 8,000,000 SENT Token Vouchers",
        SEASON_15_SENT_ANNOUNCEMENT,
    )
    c16 = parse_announcement_to_candidate(
        "s16-polite",
        "Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
        SEASON_16_ANNOUNCEMENT,
    )
    ev15, _ = await svc.ingest_candidate(c15, now_utc=NOW_REF, notify=False)
    ev16, _ = await svc.ingest_candidate(c16, now_utc=NOW_REF, notify=False)
    await db.update_event_fields(ev15["id"], {"status": "running"})
    await db.update_event_fields(ev16["id"], {"status": "running"})
    await svc.admin_edit_field(OWNER_ID, ev15["id"], "leaderboard_resource_id", None, "100048550")
    await svc.admin_edit_field(OWNER_ID, ev16["id"], "leaderboard_resource_id", None, "100048970")
    ev15 = await db.get_event(ev15["id"])
    ev16 = await db.get_event(ev16["id"])

    http_calls = 0
    active_rids: set[int] = set()
    concurrent_rids_detected = False

    async def _serialized_handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls, concurrent_rids_detected
        http_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        rid = int(body["resourceId"])
        if active_rids and rid not in active_rids:
            concurrent_rids_detected = True
        active_rids.add(rid)
        try:
            await asyncio.sleep(0.01)
            rows = _make_growth_paas_rows(120, rid)
            start = (int(body["pageIndex"]) - 1) * 100
            return httpx.Response(
                200,
                json={
                    "code": "000000",
                    "success": True,
                    "data": {
                        "eligibleUserCount": 120,
                        "updatedTime": 1797098399000,
                        "resourceSummaryList": {"total": 120, "data": rows[start : start + 100]},
                    },
                },
            )
        finally:
            active_rids.discard(rid)

    client = OfficialBinanceClient()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_serialized_handler), follow_redirects=False
    )
    try:
        lb = LeaderboardChecker(
            client,
            db,
            notifier=notifier,
            cache=cache,
            manual_cooldown_seconds=60.0,
            page_delay_range=(0.0, 0.0),
        )

        # 1. Global lock: running S15 + S16 concurrently via gather NEVER bursts both resourceIds simultaneously!
        r15, r16 = await asyncio.gather(lb.check_event(ev15), lb.check_event(ev16))
        assert r15 is True and r16 is True
        assert concurrent_rids_detected is False
        snaps_before = len(db.store.leaderboard_snapshots)
        notifs_before = len(bot.sent_messages)

        # 2. Unchanged hash -> NO DB rewrite, NO notification!
        assert await lb.check_event(ev15) is False
        assert len(db.store.leaderboard_snapshots) == snaps_before
        assert len(bot.sent_messages) == notifs_before

        # 3. User tapping Spot detail AND user tapping Refresh -> ZERO leaderboard HTTP calls!
        calls_before_user = http_calls
        ctx = FakeContext(
            bot,
            {"db": db, "cache": cache, "checkers": {"leaderboard": lb}, "owner_id": OWNER_ID},
        )
        await browse_handlers.show_event_detail(FakeUpdate(7701, text="open"), ctx, ev15["id"], is_refresh=False)
        await browse_handlers.show_event_detail(FakeUpdate(7701, text="refresh"), ctx, ev15["id"], is_refresh=True)
        assert http_calls == calls_before_user

        # 4. Admin manual Update Leaderboard respects cooldown (2nd tap = ZERO HTTP!)
        res1 = await lb.manual_update_event(ev15)
        assert res1["status"] == "unchanged"
        calls_after_first_manual = http_calls
        res2 = await lb.manual_update_event(ev15)
        assert res2["status"] == "cooldown"
        assert res2["remaining_seconds"] > 0
        assert http_calls == calls_after_first_manual
    finally:
        await client.close()


def test_static_no_evasion_no_proxy_rotation_no_waf_bypass_no_fingerprint_spoofing() -> None:
    """Static codebase audit: forbid proxy rotation, CAPTCHA/WAF bypass, and browser fingerprint spoofing."""
    forbidden_patterns = (
        r"\bcloudscraper\b",
        r"\bundected_chromedriver\b",
        r"\bplaywright_stealth\b",
        r"\b2captcha\b",
        r"\banticaptcha\b",
        r"\baws-waf-token\b",
        r"\brotate_prox",
        r"Sec-CH-UA",
        r"Sec-Fetch-Mode",
        r"Mozilla/5\.0 \(Windows NT",
        r"proxies\s*=",
    )
    for py_file in BOT_ROOT.rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        for pat in forbidden_patterns:
            assert not re.search(pat, src, re.IGNORECASE), (
                f"Forbidden evasion/spoofing pattern '{pat}' found in {py_file}"
            )

    http_src = (BOT_ROOT / "checkers" / "http_client.py").read_text(encoding="utf-8")
    assert "Accept-Encoding" in http_src and "gzip" in http_src
    assert "Retry-After" in http_src


# ======================================================================
# PART 2 — Guarded Gemini Advisor (Mocked)
# ======================================================================
@pytest.mark.asyncio
async def test_gemini_disabled_by_default_and_failure_never_blocks_publishing() -> None:
    """Gemini is OFF when key is empty; even when enabled and failing (500), deterministic publishing succeeds."""
    off_advisor = GeminiAdvisor(api_key="")
    assert off_advisor.enabled is False
    assert await off_advisor.classify_ambiguous_announcement("Title", "Body") is None
    await off_advisor.close()

    # Enabled but returning HTTP 500 -> never blocks deterministic announcement ingestion!
    def _fail_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="upstream error")

    fail_http = httpx.AsyncClient(transport=httpx.MockTransport(_fail_500))
    broken_gemini = GeminiAdvisor(api_key="AIzaFakeGeminiTestKey123456789012", http_client=fail_http)

    db = InMemoryDatabase()
    svc = EventService(db=db)
    cand = parse_announcement_to_candidate(
        "s16-det-ok",
        "Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, action = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert action == "created" and ev is not None

    checker = AnnouncementChecker(http_client=None, event_service=svc, db=db, gemini=broken_gemini)
    ev_ambig, status = await checker.try_gemini_ambiguous_draft(
        "ambig-500", "Special Yield Campaign", "Participate for rewards"
    )
    assert ev_ambig is None and status == "none"
    await fail_http.aclose()


@pytest.mark.asyncio
async def test_gemini_classification_draft_source_verification_bn_draft_and_redaction() -> None:
    """Verify: needs_review only, unverified numbers discarded, BN draft labelled, secrets redacted before send."""
    fake_secret_token = "999888777:AAHVerySecretBotToken999888777"
    fake_db_pass = "SupaSecretPass42!"
    fake_gemini_key = "AIzaSyFakeGeminiKeyForTest1234567890"
    fake_owner_id = 777666555
    redactor = ErrorSecretRedactor(
        [fake_secret_token, fake_db_pass, fake_gemini_key],
        owner_telegram_id=fake_owner_id,
    )

    outbound_requests: list[dict[str, Any]] = []

    def _mock_gemini(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-goog-api-key") == fake_gemini_key
        assert fake_gemini_key not in str(request.url)  # NEVER in URL!
        payload = json.loads(request.content.decode("utf-8"))
        user_txt = payload["contents"][0]["parts"][0]["text"]
        outbound_requests.append({"url": str(request.url), "text": user_txt})

        if "classify official Binance announcements" in payload["systemInstruction"]["parts"][0]["text"]:
            out = {
                "event_type": "defi",
                "confidence": 0.88,
                "reason": "Mentions Web3 vault subscription for yield",
            }
        elif "Extract ONLY facts" in payload["systemInstruction"]["parts"][0]["text"]:
            # Mix REAL source facts with HALLUCINATED numbers/date/pair -> hallucinated MUST be discarded!
            out = {
                "title": "Binance Web3 Vault Campaign",
                "period_start_utc": "2026-12-10 00:00",  # real
                "period_end_utc": "2099-01-01 00:00",  # hallucinated -> DISCARD!
                "pairs": ["ETH/USDC", "FAKE/USDT"],  # FAKE/USDT hallucinated -> DISCARD!
                "prize_pool_text": "999,999 BNB",  # hallucinated number -> DISCARD!
                "min_volume": "500 USD",  # real -> KEEP!
            }
        elif "Translate the Binance event" in payload["systemInstruction"]["parts"][0]["text"]:
            out = {
                "title_bn": "স্পট ট্রেডিং টুর্নামেন্ট সিজন 16: 400 BNB পুল",  # numbers match -> KEEP
                "short_title_bn": "স্পট টুর্নামেন্ট 999",  # hallucinated 999 -> DISCARD!
                "how_to_join_bn": "১. ইভেন্ট পেজে যোগ দিন এবং 500 USD ট্রেড করুন।",
            }
        else:
            out = {
                "summary_bn": "বাইন্যান্স সার্ভার সাময়িকভাবে রেট লিমিট করেছে।",
                "likely_cause_bn": "অতিরিক্ত অনুরোধের কারণে 429 এসেছে।",
                "suggested_check_bn": "কিছুক্ষণ পর আবার লিডারবোর্ড আপডেট করুন।",
            }
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": json.dumps(out)}]}}]},
        )

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_gemini))
    db = InMemoryDatabase()
    svc = EventService(db=db)
    advisor = GeminiAdvisor(
        api_key=fake_gemini_key,
        redactor=redactor,
        db=db,
        http_client=mock_client,
    )
    checker = AnnouncementChecker(http_client=None, event_service=svc, db=db, gemini=advisor)

    # 1. Ambiguous announcement -> routed STRICTLY to needs_review (NEVER auto-published!)
    source_body = (
        "Subscribe during 2026-12-10 00:00 UTC on ETH/USDC with minimum 500 USD. "
        f"Leaked debug: {fake_secret_token} password={fake_db_pass} owner={fake_owner_id} test@example.com"
    )
    ev, status = await checker.try_gemini_ambiguous_draft(
        "ambig-001", "Binance Web3 Vault Campaign", source_body
    )
    assert status == "needs_review"
    assert ev is not None
    assert ev["needs_review"] is True
    assert AI_LABEL_EN in ev["review_reason"]
    assert AI_LABEL_BN in ev["review_reason"]
    # Verify secrets/PII were redacted BEFORE sending to Gemini!
    for req in outbound_requests:
        for secret in (fake_secret_token, fake_db_pass, fake_gemini_key, str(fake_owner_id), "test@example.com"):
            assert secret not in req["text"]

    # Verify hallucinated values were DISCARDED and real values KEPT
    det_en = await db.get_event_detail(ev["id"], "en")
    ai_meta = det_en["extra_json"]["ai_suggestion"]
    assert det_en["extra_json"]["pairs"] == ["ETH/USDC"]
    assert "FAKE/USDT" not in det_en["extra_json"]["pairs"]
    assert det_en["extra_json"]["min_volume"] == "500 USD"
    assert ev["prize_pool_text"] != "999,999 BNB"
    assert any("period_end_utc" in d for d in ai_meta["discarded_unverified"])
    assert any("prize_pool_text" in d for d in ai_meta["discarded_unverified"])
    assert any("FAKE/USDT" in d for d in ai_meta["discarded_unverified"])

    # 2. Bengali translation draft: labelled + discards altered numbers
    bn_draft = await advisor.draft_bengali_translation(
        {
            "title": "Spot Trading Tournament Season 16: 400 BNB Pool",
            "short_title": "Spot Tournament S16",
            "how_to_join": "1. Join on event page and trade 500 USD.",
        },
        admin_id=OWNER_ID,
    )
    assert bn_draft is not None
    assert bn_draft.label_bn == AI_LABEL_BN
    assert bn_draft.title_bn is not None and "400 BNB" in bn_draft.title_bn
    assert bn_draft.short_title_bn is None  # hallucinated 999 discarded!
    assert "short_title_bn:number_mismatch" in bn_draft.discarded_unverified

    # 3. Admin Bengali error explanation (redacts secrets before send!)
    exp = await advisor.explain_error_log_bn(
        {
            "log_id": "ERR-20261212-0001",
            "severity": "ERROR",
            "component": "leaderboard",
            "error_type": "FetchError",
            "error_message": f"HTTP 429 with {fake_secret_token} owner {fake_owner_id}",
            "bot_action": "backed off",
        },
        admin_id=OWNER_ID,
    )
    assert exp is not None
    assert exp.label_bn == AI_LABEL_BN
    assert "429" in exp.likely_cause_bn
    assert fake_secret_token not in outbound_requests[-1]["text"]
    assert str(fake_owner_id) not in outbound_requests[-1]["text"]

    # Audit logged!
    actions = {a["action"] for a in db.store.audit_log}
    assert {"gemini_classify_draft", "gemini_field_draft", "gemini_bn_draft", "gemini_explain_error_bn"}.issubset(actions)
    await mock_client.aclose()


# ======================================================================
# PART 3 — Downloadable Error Logs .txt File
# ======================================================================
@pytest.mark.asyncio
async def test_error_logs_txt_download_auth_filename_format_order_cap_redaction_and_audit() -> None:
    """Admin/Owner download .txt; public blocked; filename/order/cap/header/redaction/audit verified."""
    fake_bot_token = "555444333:AAHSuperSecretDownloadToken999999"
    fake_db_pass = "UltraSecretPostgresPass88!"
    fake_db_url = f"postgresql://postgres.projref:{fake_db_pass}@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
    fake_rpc_key = "ALCHEMYKEYSECRET1122334455"
    fake_gemini_key = "AIzaSyDownloadTestGeminiSecretKey99"
    owner_id = 888777666
    admin_id = 8105
    public_id = 8106

    db = InMemoryDatabase()
    await db.ensure_owner(owner_id)
    await db.upsert_user(owner_id, "owner")
    await db.set_user_language(owner_id, "bn")
    await db.upsert_user(admin_id, "admin1")
    await db.set_user_language(admin_id, "en")
    await db.add_admin(owner_id, admin_id, "admin1")
    await db.upsert_user(public_id, "public1")
    await db.set_user_language(public_id, "en")

    bot = FakeBot()
    err_svc = ErrorLogService(
        db=db,
        bot=bot,
        owner_telegram_id=owner_id,
        secrets=[fake_bot_token, fake_db_url, fake_db_pass, fake_rpc_key, fake_gemini_key],
    )
    await db.record_checker_run("leaderboard", False, f"HTTP 429 key={fake_gemini_key}")
    await db.record_checker_run("announcements", True)

    base_dt = datetime(2026, 12, 12, 18, 0, 0, tzinfo=timezone.utc)
    # Create 55 distinct errors (oldest -> newest) with secrets injected into messages
    for i in range(55):
        await err_svc.log(
            severity="CRITICAL" if i == 54 else "ERROR",
            component="leaderboard" if i % 2 == 0 else "db",
            error_type=f"ErrKind{i}",
            message=(
                f"Failure #{i} token={fake_bot_token} db={fake_db_url} "
                f"rpc=/v2/{fake_rpc_key} gemini={fake_gemini_key} owner={owner_id}"
            ),
            bot_action="kept last good snapshot",
            retry_count=1,
            now_utc=base_dt + timedelta(minutes=i),
        )

    # 1. Direct formatter check: newest first, truncation header, filename Dhaka format, full redaction
    all_entries, total_db = await db.list_error_logs(filter_key="all", limit=200, offset=0)
    summary = await db.get_error_logs_summary()
    fname, raw_bytes, count, truncated = format_error_logs_txt_report(
        all_entries,
        summary=summary,
        total_in_db=total_db,
        max_entries=50,
        redactor=err_svc.redactor,
        now_utc=datetime(2026, 12, 12, 19, 30, 0, tzinfo=timezone.utc),
    )
    # 19:30 UTC == 01:30 Dhaka on 2026-12-13!
    assert fname == "binance-bot-error-logs-20261213-0130-Dhaka.txt"
    assert count == 50
    assert truncated is True
    txt = raw_bytes.decode("utf-8")
    assert "BINANCE EVENTS BOT — ERROR LOGS REPORT" in txt
    assert "Total errors in file: 50 (Total in DB: 55)" in txt
    assert "Truncated to the newest 50 error(s)" in txt
    assert "Checker status summary:" in txt
    assert "leaderboard:" in txt
    assert "--- BOT ERROR REPORT ---" in txt
    assert "--- END ---" in txt
    # Newest first: ErrKind54 MUST appear BEFORE ErrKind53 and ErrKind5!
    assert (
        txt.index("Error type: ErrKind54\n")
        < txt.index("Error type: ErrKind53\n")
        < txt.index("Error type: ErrKind5\n")
    )
    # Zero secrets leaked (including OWNER_TELEGRAM_ID and GEMINI_API_KEY!)
    for secret in (fake_bot_token, fake_db_pass, fake_rpc_key, fake_gemini_key, str(owner_id)):
        assert secret not in txt

    # Reset per-admin download cooldown table for clean handler test
    admin_handlers._ERROR_TXT_LAST_DOWNLOAD.clear()

    ctx = FakeContext(
        bot,
        {
            "db": db,
            "error_log": err_svc,
            "owner_id": owner_id,
            "error_txt_download_cooldown": 10.0,
        },
    )

    # 2. Public user CANNOT download .txt (zero documents sent!)
    upd_pub = FakeUpdate(public_id, text="📄 Download Error Logs (.txt)")
    await admin_handlers._download_error_logs_txt(upd_pub, ctx, limit=200)
    assert len(bot.sent_documents) == 0

    # 3. Appointed admin (EN) downloads Last 50 via Reply Keyboard -> sent ONLY to admin_id
    await admin_handlers.admin_command(FakeUpdate(admin_id, text="/admin"), ctx)
    r_adm = await tap_button(admin_id, "🧾 Error Logs", ctx)
    adm_btns = extract_button_texts(r_adm["reply_markup"])
    assert "📄 Download Error Logs (.txt)" in adm_btns
    assert "📄 Download Last 50 (.txt)" in adm_btns
    await tap_button(admin_id, "📄 Download Last 50 (.txt)", ctx)

    assert len(bot.sent_documents) == 1
    doc = bot.sent_documents[0]
    assert doc["chat_id"] == admin_id
    assert re.fullmatch(r"binance-bot-error-logs-\d{8}-\d{4}-Dhaka\.txt", doc["filename"])
    for secret in (fake_bot_token, fake_db_pass, fake_rpc_key, fake_gemini_key, str(owner_id)):
        assert secret not in doc["text"]
    assert any(
        a["action"] == "download_error_logs_txt" and a["admin_id"] == admin_id
        for a in db.store.audit_log
    )

    # 4. Immediate second download by same admin hits rate limit (no 2nd doc!)
    await tap_button(admin_id, "📄 Download Error Logs (.txt)", ctx)
    assert len(bot.sent_documents) == 1

    # 5. Owner (BN) sees Bengali button and downloads all 55 errors -> sent ONLY to owner_id
    await admin_handlers.admin_command(FakeUpdate(owner_id, text="/admin"), ctx)
    r_own = await tap_button(owner_id, "🧾 এরর লগ", ctx)
    own_btns = extract_button_texts(r_own["reply_markup"])
    assert "📄 এরর লগ ডাউনলোড (.txt)" in own_btns
    await tap_button(owner_id, "📄 এরর লগ ডাউনলোড (.txt)", ctx)
    assert len(bot.sent_documents) == 2
    assert bot.sent_documents[1]["chat_id"] == owner_id
    assert "Total errors in file: 55 (Total in DB: 55)" in bot.sent_documents[1]["text"]


@pytest.mark.asyncio
async def test_http_transient_timeout_retries_once_4xx_never_retries_and_negative_cache_rests() -> None:
    """Timeout retries once politely; 400/404 never retries; negative cache blocks hammering failing source."""
    counts = {"timeout": 0, "bad400": 0, "err500": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "timeout-once" in path:
            counts["timeout"] += 1
            if counts["timeout"] == 1:
                raise httpx.ReadTimeout("simulated transient timeout")
            return httpx.Response(200, json={"ok": True})
        if "bad-400" in path:
            counts["bad400"] += 1
            return httpx.Response(400, json={"code": "000002", "message": "illegal parameter"})
        counts["err500"] += 1
        return httpx.Response(500, text="server error")

    async def _fast_sleep(_: float) -> None:
        return None

    client = OfficialBinanceClient(max_retries=1, negative_ttl=30.0, sleep_fn=_fast_sleep)
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), follow_redirects=False
    )
    try:
        # 1. Transient timeout retries once and succeeds!
        res = await client.get_json("https://www.binance.com/bapi/timeout-once", raise_on_error=True)
        assert res == {"ok": True}
        assert counts["timeout"] == 2

        # 2. 400 validation error NEVER retries!
        with pytest.raises(FetchError):
            await client.get_json("https://www.binance.com/bapi/bad-400", raise_on_error=True)
        assert counts["bad400"] == 1
        assert client.negative_cache_remaining("https://www.binance.com/bapi/bad-400") > 0

        # 3. Subsequent call hits negative cache (zero upstream hit!)
        with pytest.raises(FetchError, match="negative cache"):
            await client.get_json("https://www.binance.com/bapi/bad-400", raise_on_error=True)
        assert counts["bad400"] == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_update_leaderboard_button_progress_rich_bn_en_summary_and_public_blocked() -> None:
    """Admin/Owner Update Leaderboard shows progress + rich BN/EN summary (ranked/after1000/per1000/pages/duration); public blocked."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(7801, "public_user")
    await db.set_user_language(7801, "en")

    cache = BotCache()
    bot = FakeBot()
    notifier = NotificationService(bot=bot, db=db)
    svc = EventService(db=db, cache=cache)

    cand = parse_announcement_to_candidate(
        "s15-btn-test",
        "Spot Trading Tournament Season 15: Trade to Share Up to 8,000,000 SENT Token Vouchers",
        SEASON_15_SENT_ANNOUNCEMENT,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    await db.update_event_fields(ev["id"], {"status": "running"})
    await svc.admin_edit_field(OWNER_ID, ev["id"], "leaderboard_resource_id", None, "100048550")
    ev = await db.get_event(ev["id"])

    all_rows = _make_growth_paas_rows(1150, 100048550, after_1000_vol=Decimal("520.00"))
    calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content.decode("utf-8"))
        start = (int(body["pageIndex"]) - 1) * 100
        return httpx.Response(
            200,
            json={
                "code": "000000",
                "success": True,
                "data": {
                    "eligibleUserCount": 1150,
                    "updatedTime": 1797098399000,
                    "resourceSummaryList": {"total": 1150, "data": all_rows[start : start + 100]},
                },
            },
        )

    client = OfficialBinanceClient()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), follow_redirects=False
    )
    try:
        lb = LeaderboardChecker(
            client,
            db,
            notifier=notifier,
            cache=cache,
            manual_cooldown_seconds=60.0,
            page_delay_range=(0.0, 0.0),
        )
        ctx = FakeContext(
            bot,
            {"db": db, "cache": cache, "checkers": {"leaderboard": lb}, "owner_id": OWNER_ID},
        )

        # 1. Public user CANNOT trigger Update Leaderboard (zero HTTP calls!)
        upd_pub = FakeUpdate(7801, text="🔄 Update Leaderboard")
        await admin_handlers._admin_update_leaderboard(upd_pub, ctx, ev["id"])
        assert calls == 0
        assert any("Binance Events Tracker" in r["text"] for r in upd_pub.effective_message.replies)

        # 2. Owner triggers Update Leaderboard (EN) -> progress message + rich summary + users notified
        upd_own = FakeUpdate(OWNER_ID, text="🔄 Update Leaderboard")
        await admin_handlers._admin_update_leaderboard(upd_own, ctx, ev["id"])
        assert calls == 12
        replies = [r["text"] for r in upd_own.effective_message.replies]
        assert any("Updating leaderboard from Binance" in txt for txt in replies)
        summary_msg = replies[-1]
        assert "Leaderboard Updated" in summary_msg
        assert "150 users (1,150 ranked participants)" in summary_msg
        assert "$78,000" in summary_msg
        assert "SENT (cap 2,000 SENT per user)" in summary_msg
        assert "2026-12-12 17:59 UTC / 23:59 Dhaka" in summary_msg
        assert "Pages: <b>12</b>" in summary_msg
        assert "Duration:" in summary_msg
        assert len(bot.sent_messages) >= 1  # public user notified on hash change

        # 3. Second immediate tap hits cooldown (zero HTTP calls!)
        calls_before_cd = calls
        await db.set_user_language(OWNER_ID, "bn")
        upd_cd = FakeUpdate(OWNER_ID, text="🔄 লিডারবোর্ড আপডেট")
        await admin_handlers._admin_update_leaderboard(upd_cd, ctx, ev["id"])
        assert calls == calls_before_cd
        assert any("সেকেন্ড অপেক্ষা করুন" in r["text"] for r in upd_cd.effective_message.replies)
    finally:
        await client.close()
