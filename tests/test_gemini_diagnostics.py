"""Tests for Gemini failure logging, distinct BN/EN admin reasons, startup/health/log-header status, and redaction."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from bot.checkers.announcements import parse_announcement_to_candidate
from bot.config import BOT_VERSION
from bot.handlers import admin as admin_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService, format_error_logs_txt_report
from bot.services.events import EventService
from bot.services.gemini import AI_LABEL_BN, AI_LABEL_EN, GeminiAdvisor
from tests.conftest import FakeBot, FakeContext, FakeUpdate, InMemoryDatabase
from tests.test_acceptance import NOW_REF, OWNER_ID, SEASON_16_ANNOUNCEMENT

FAKE_GEMINI_KEY = "AIzaSyLiveDiagSecretGeminiKey987654321"


async def _seed_spot_event(db: InMemoryDatabase) -> dict[str, Any]:
    svc = EventService(db=db)
    cand = parse_announcement_to_candidate(
        "s16-gemini-diag",
        "Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert ev is not None
    return ev


@pytest.mark.asyncio
async def test_gemini_missing_key_shows_not_configured_bn_en_and_logs_without_crash() -> None:
    """Missing GEMINI_API_KEY: distinct BN/EN 'not configured' message, Error Log entry, health configured=no."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    ev = await _seed_spot_event(db)

    bot = FakeBot()
    err_svc = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID)
    gemini = GeminiAdvisor(api_key="", model="gemini-2.5-flash", error_log=err_svc, db=db)
    assert gemini.enabled is False

    health = HealthState(db=db)
    health.set_bot_polling(True)
    health.set_gemini(gemini)
    payload = health.build_payload()
    assert payload["version"] == BOT_VERSION == "1.17.0"
    assert payload["gemini"]["configured"] is False
    assert payload["gemini"]["model"] == "gemini-2.5-flash"

    ctx = FakeContext(
        bot,
        {"db": db, "error_log": err_svc, "gemini": gemini, "owner_id": OWNER_ID},
    )

    # EN admin reply
    upd_en = FakeUpdate(OWNER_ID, text="🤖 AI Bengali Draft")
    await admin_handlers._admin_ai_bn_draft(upd_en, ctx, ev["id"])
    assert any("not configured" in r["text"].lower() for r in upd_en.effective_message.replies)

    # BN admin reply
    await db.set_user_language(OWNER_ID, "bn")
    upd_bn = FakeUpdate(OWNER_ID, text="🤖 AI বাংলা ড্রাফট")
    await admin_handlers._admin_ai_bn_draft(upd_bn, ctx, ev["id"])
    assert any("কনফিগার করা নেই" in r["text"] for r in upd_bn.effective_message.replies)

    # Logged in ErrorLogService under component="gemini" and deduplicated!
    gem_logs = [e for e in db.store.error_logs if e["component"] == "gemini"]
    assert len(gem_logs) == 1
    assert gem_logs[0]["error_type"] == "GeminiNotConfigured"
    assert gem_logs[0]["occurrence_count"] == 2
    await gemini.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,expected_category,expected_en_substr,expected_bn_substr,expected_err_type",
    [
        (
            "http_400_key",
            "auth_invalid",
            "API key invalid or permission denied (HTTP 400)",
            "API কী অবৈধ বা অনুমতি নেই (HTTP 400)",
            "GeminiAuthError",
        ),
        (
            "http_403",
            "auth_invalid",
            "API key invalid or permission denied (HTTP 403)",
            "API কী অবৈধ বা অনুমতি নেই (HTTP 403)",
            "GeminiAuthError",
        ),
        (
            "http_404_model",
            "model_not_found",
            "not found or not available for your API key/tier (HTTP 404)",
            "পাওয়া যায়নি বা আপনার API কী/টিয়ারে সমর্থিত নয় (HTTP 404)",
            "GeminiModelNotFound",
        ),
        (
            "http_429_quota",
            "quota_rate_limit",
            "quota exhausted or rate-limited (HTTP 429)",
            "কোটা শেষ বা রেট লিমিট হয়েছে (HTTP 429)",
            "GeminiQuotaRateLimit",
        ),
        (
            "timeout",
            "timeout_network",
            "timed out or network failed",
            "টাইমআউট বা নেটওয়ার্ক ত্রুটি",
            "ReadTimeout",
        ),
        (
            "schema_fail",
            "schema_validation",
            "failed JSON/schema validation",
            "JSON/স্কিমা যাচাইয়ে ব্যর্থ",
            "GeminiInvalidOutputJSON",
        ),
        (
            "numbers_unverified",
            "numbers_unverified",
            "numbers did not match",
            "সংখ্যার সাথে না মেলায়",
            "GeminiNumbersUnverified",
        ),
    ],
)
async def test_gemini_each_failure_mode_logs_redacted_error_and_shows_distinct_bn_en_reason(
    mode: str,
    expected_category: str,
    expected_en_substr: str,
    expected_bn_substr: str,
    expected_err_type: str,
) -> None:
    """Every Gemini failure mode (400/403/404/429/timeout/schema/unverified) logs component='gemini', redacts key, and informs admin."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    ev = await _seed_spot_event(db)

    bot = FakeBot()
    err_svc = ErrorLogService(
        db=db,
        bot=bot,
        owner_telegram_id=OWNER_ID,
        secrets=[FAKE_GEMINI_KEY],
    )

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        if mode == "http_400_key":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": 400,
                        "status": "INVALID_ARGUMENT",
                        "message": f"API key not valid for {FAKE_GEMINI_KEY}. Please pass a valid API key.",
                    }
                },
            )
        if mode == "http_403":
            return httpx.Response(
                403,
                json={
                    "error": {
                        "code": 403,
                        "status": "PERMISSION_DENIED",
                        "message": f"Permission denied for key {FAKE_GEMINI_KEY}",
                    }
                },
            )
        if mode == "http_404_model":
            return httpx.Response(
                404,
                json={
                    "error": {
                        "code": 404,
                        "status": "NOT_FOUND",
                        "message": "models/gemini-2.5-flash is not found for API version v1beta",
                    }
                },
            )
        if mode == "http_429_quota":
            return httpx.Response(
                429,
                json={
                    "error": {
                        "code": 429,
                        "status": "RESOURCE_EXHAUSTED",
                        "message": "You exceeded your current quota",
                    }
                },
            )
        if mode == "timeout":
            raise httpx.ReadTimeout(f"Timed out calling Gemini with {FAKE_GEMINI_KEY}")
        if mode == "schema_fail":
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "finishReason": "MAX_TOKENS",
                            "content": {"parts": [{"text": '{"title_bn": "truncated'}]},
                        }
                    ]
                },
            )
        # numbers_unverified: all returned fields alter numbers (400 -> 999, 16 -> 77)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "title_bn": "স্পট টুর্নামেন্ট সিজন 77: 999 BNB",
                                            "short_title_bn": "সিজন 77",
                                            "how_to_join_bn": "9999 USD ট্রেড করুন",
                                        }
                                    )
                                }
                            ]
                        },
                    }
                ]
            },
        )

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(_mock_handler))
    gemini = GeminiAdvisor(
        api_key=FAKE_GEMINI_KEY,
        model="gemini-2.5-flash",
        redactor=err_svc.redactor,
        db=db,
        error_log=err_svc,
        max_retries=0,
        http_client=mock_http,
    )
    ctx = FakeContext(
        bot,
        {"db": db, "error_log": err_svc, "gemini": gemini, "owner_id": OWNER_ID},
    )

    try:
        # 1. EN admin tap
        upd_en = FakeUpdate(OWNER_ID, text="🤖 AI Bengali Draft")
        await admin_handlers._admin_ai_bn_draft(upd_en, ctx, ev["id"])
        en_reply = upd_en.effective_message.replies[-1]["text"]
        assert expected_en_substr in en_reply
        assert FAKE_GEMINI_KEY not in en_reply

        # 2. BN admin tap (also verifies dedup of repeated identical failure!)
        await db.set_user_language(OWNER_ID, "bn")
        upd_bn = FakeUpdate(OWNER_ID, text="🤖 AI বাংলা ড্রাফট")
        await admin_handlers._admin_ai_bn_draft(upd_bn, ctx, ev["id"])
        bn_reply = upd_bn.effective_message.replies[-1]["text"]
        assert expected_bn_substr in bn_reply
        assert FAKE_GEMINI_KEY not in bn_reply

        # 3. Verify Error Log entry in DB: component='gemini', deduped, key redacted!
        # (model_not_found activates 1h cooldown after first 404 -> single incident row, count == 1)
        gem_logs = [e for e in db.store.error_logs if e["component"] == "gemini"]
        assert len(gem_logs) == 1
        entry = gem_logs[0]
        assert entry["error_type"] == expected_err_type
        expected_occ = 1 if mode == "http_404_model" else 2
        assert entry["occurrence_count"] == expected_occ
        assert f"category={expected_category}" in entry["error_message"]
        assert "feature=bn_draft" in entry["error_message"]
        assert "model=gemini-2.5-flash" in entry["error_message"]
        assert FAKE_GEMINI_KEY not in entry["error_message"]

        # 4. Verify downloadable .txt contains the Gemini header & redacted entry
        all_entries, total = await db.list_error_logs(filter_key="all", limit=50, offset=0)
        summary = await db.get_error_logs_summary()
        _, raw_bytes, _, _ = format_error_logs_txt_report(
            all_entries,
            summary=summary,
            total_in_db=total,
            redactor=err_svc.redactor,
            gemini_status=gemini.status_summary(),
        )
        txt = raw_bytes.decode("utf-8")
        assert f"Bot version: {BOT_VERSION}" in txt
        assert "Gemini: configured=yes (model=gemini-2.5-flash)" in txt
        assert "Component: gemini" in txt
        assert f"Error type: {expected_err_type}" in txt
        assert FAKE_GEMINI_KEY not in txt
    finally:
        await mock_http.aclose()


@pytest.mark.asyncio
async def test_gemini_success_request_shape_labelled_and_shown_in_error_logs_summary() -> None:
    """Mocked success verifies Gemini 2.5 request shape, AI label, and Error Logs header Gemini status."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    ev = await _seed_spot_event(db)

    captured: dict[str, Any] = {}

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "title_bn": "স্পট ট্রেডিং টুর্নামেন্ট সিজন 16: 400 BNB রিওয়ার্ড পুল",
                                            "short_title_bn": "স্পট টুর্নামেন্ট S16",
                                            "how_to_join_bn": "১. ল্যান্ডিং পেজে Join Now চাপুন।\n২. যোগ্য পেয়ারে ট্রেড করুন।",
                                        }
                                    )
                                }
                            ]
                        },
                    }
                ]
            },
        )

    bot = FakeBot()
    err_svc = ErrorLogService(
        db=db, bot=bot, owner_telegram_id=OWNER_ID, secrets=[FAKE_GEMINI_KEY]
    )
    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(_ok_handler))
    gemini = GeminiAdvisor(
        api_key=FAKE_GEMINI_KEY,
        model="gemini-2.5-flash",
        redactor=err_svc.redactor,
        db=db,
        error_log=err_svc,
        http_client=mock_http,
    )
    ctx = FakeContext(
        bot,
        {"db": db, "error_log": err_svc, "gemini": gemini, "owner_id": OWNER_ID},
    )

    try:
        upd = FakeUpdate(OWNER_ID, text="🤖 AI Bengali Draft")
        await admin_handlers._admin_ai_bn_draft(upd, ctx, ev["id"])
        reply = upd.effective_message.replies[-1]["text"]

        # Verify request shape against current Gemini 2.5 v1beta API docs
        assert (
            captured["url"]
            == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
        )
        assert captured["headers"].get("x-goog-api-key") == FAKE_GEMINI_KEY
        gen_cfg = captured["body"]["generationConfig"]
        assert gen_cfg["responseMimeType"] == "application/json"
        assert gen_cfg["thinkingConfig"] == {"thinkingBudget": 0}
        assert gen_cfg["maxOutputTokens"] == 1500

        # Verify labelled AI suggestion returned cleanly
        assert AI_LABEL_EN in reply
        assert AI_LABEL_BN in reply
        assert "400 BNB" in reply
        assert gemini.last_success_at is not None

        # Verify Error Logs summary screen displays Gemini configured=yes + ok timestamp (never the key!)
        upd_logs = FakeUpdate(OWNER_ID, text="🧾 Error Logs")
        await admin_handlers._show_error_logs_list(upd_logs, ctx)
        logs_txt = upd_logs.effective_message.replies[-1]["text"]
        assert "<b>Gemini:</b> configured=<code>yes</code> (<code>gemini-2.5-flash</code>)" in logs_txt
        assert FAKE_GEMINI_KEY not in logs_txt
    finally:
        await mock_http.aclose()
