"""Tests for v1.4.1 live-deploy fixes:
1. Gemini default model = gemini-3.5-flash-lite + 1h model_not_found cooldown (no retry loop).
2. error_logs_component_check migration SQL, component audit, fallback mapping, startup check.
3. Token price primary data-api.binance.vision mirror, api.binance.com fallback, 418/403 long backoff.
4. BOT_VERSION == 1.4.1.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from bot.checkers.announcements import parse_announcement_to_candidate
from bot.checkers.http_client import OfficialBinanceClient
from bot.config import BOT_VERSION, DEFAULT_GEMINI_MODEL, Settings
from bot.db import check_error_log_constraint_components
from bot.health import HealthState
from bot.security import (
    is_official_binance_fetch_host,
    is_official_binance_host,
    is_safe_official_binance_url,
)
from bot.services.error_log import (
    VALID_COMPONENTS,
    ErrorLogService,
    format_error_logs_txt_report,
)
from bot.services.events import EventService
from bot.services.explanation import EventExplanationService
from bot.services.gemini import GeminiAdvisor
from bot.services.prices import (
    SOURCE_BINANCE_FUTURES,
    SOURCE_BINANCE_GCP,
    SPOT_TICKER_FALLBACK_URL,
    SPOT_TICKER_PRIMARY_URL,
    TokenPriceService,
)
from tests.conftest import InMemoryDatabase
from tests.test_acceptance import NOW_REF, SEASON_16_ANNOUNCEMENT

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.asyncio
async def test_gemini_default_model_35_flash_lite_request_shape_and_model_not_found_cooldown() -> None:
    """Default model is gemini-3.5-flash-lite; model_not_found triggers 1h cooldown and stops backfill loops."""
    assert BOT_VERSION == "1.11.1"
    assert DEFAULT_GEMINI_MODEL == "gemini-3.5-flash-lite"
    assert HealthState().build_payload()["version"] == "1.11.1"

    cfg = Settings(
        bot_token="123456789:ABCDEF1234567890ABCDEF1234567890",
        owner_telegram_id=123456,
        database_url="postgresql://postgres.projref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
    )
    assert cfg.gemini_model == "gemini-3.5-flash-lite"

    # 1. Verify exact v1beta request shape with gemini-3.5-flash-lite
    captured_req: dict[str, Any] = {}

    def _ok_35_handler(request: httpx.Request) -> httpx.Response:
        captured_req["url"] = str(request.url)
        captured_req["headers"] = dict(request.headers)
        captured_req["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "en": {
                                                "what_is_it": "Binance Spot Trading Tournament Season 16.",
                                                "steps": [
                                                    "Click Join Now on the Binance event page.",
                                                    "Trade at least 500 USD on ETH/USDC or SIGN/USDT.",
                                                ],
                                                "how_reward_works": "Share 400 BNB prize pool.",
                                                "watch_out": "Volume before registration does not count.",
                                            },
                                            "bn": {
                                                "what_is_it": "বাইন্যান্স স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬।",
                                                "steps": [
                                                    "Binance ইভেন্ট পেজে গিয়ে Join Now ক্লিক করুন।",
                                                    "ETH/USDC বা SIGN/USDT-এ কমপক্ষে 500 USD ট্রেড করুন।",
                                                ],
                                                "how_reward_works": "400 BNB প্রাইজ পুল ভাগ করে দেওয়া হবে।",
                                                "watch_out": "রেজিস্ট্রেশনের আগের ট্রেড ভলিউম গণনা হবে না।",
                                            },
                                            "title_bn": "স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬",
                                            "short_title_bn": "Spot Season 16",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    svc = EventService(db=db)
    cand = parse_announcement_to_candidate(
        "s16-35lite",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    det_en = await db.get_event_detail(ev["id"], "en")

    client_ok = httpx.AsyncClient(transport=httpx.MockTransport(_ok_35_handler))
    try:
        gemini_ok = GeminiAdvisor(api_key="test-key-secret-1234", error_log=err_log, http_client=client_ok)
        assert gemini_ok.model == "gemini-3.5-flash-lite"
        bundle = await gemini_ok.generate_join_guide_bundle(ev, det_en, source_hash="h1")
        assert bundle is not None
        assert captured_req["url"] == (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            "gemini-3.5-flash-lite:generateContent"
        )
        assert captured_req["headers"].get("x-goog-api-key") == "test-key-secret-1234"
        assert "thinkingConfig" not in captured_req["body"]["generationConfig"]
        assert captured_req["body"]["generationConfig"]["responseMimeType"] == "application/json"
    finally:
        await client_ok.aclose()

    # 2. Live Google model_not_found -> 1h cooldown stops backfill loop across multiple events + 1 error log
    calls_404 = 0

    def _404_model_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls_404
        calls_404 += 1
        return httpx.Response(
            404,
            json={
                "error": {
                    "code": 404,
                    "status": "NOT_FOUND",
                    "message": (
                        "models/gemini-2.5-flash is no longer available to new users. "
                        "Please update your code to use models/gemini-3.5-flash-lite"
                    ),
                }
            },
        )

    db2 = InMemoryDatabase()
    err_log2 = ErrorLogService(db=db2)
    svc2 = EventService(db=db2)
    for idx in (1, 2, 3):
        c = parse_announcement_to_candidate(
            f"s16-loop-{idx}",
            f"Binance Spot Trading Tournament Season {16 + idx}",
            SEASON_16_ANNOUNCEMENT,
        )
        await svc2.ingest_candidate(c, now_utc=NOW_REF, notify=False)

    client_404 = httpx.AsyncClient(transport=httpx.MockTransport(_404_model_handler))
    try:
        gemini_404 = GeminiAdvisor(
            api_key="test-key-secret-9999",
            model="gemini-2.5-flash",
            error_log=err_log2,
            model_unavailable_cooldown_seconds=3600.0,
            http_client=client_404,
        )
        expl = EventExplanationService(db=db2, gemini=gemini_404, error_log=err_log2)

        # Backfill across 3 events -> MUST stop after 1st 404 (1 HTTP call, NOT 3!)
        st1 = await expl.process_pending_and_backfill(limit=5, now_utc=NOW_REF)
        assert calls_404 == 1
        assert st1["checked"] == 1
        assert st1["pending"] == 1
        assert gemini_404.model_unavailable_remaining() > 3500.0
        assert gemini_404.status_summary()["model_unavailable"] is True

        # Second backfill cycle during 1h cooldown -> 0 HTTP calls!
        st2 = await expl.process_pending_and_backfill(
            limit=5, now_utc=NOW_REF + timedelta(minutes=10)
        )
        assert calls_404 == 1
        assert st2["skipped_backoff"] == 1

        # Only ONE ErrorLog incident written (not flooded!)
        g_errs = [e for e in db2.store.error_logs if e["error_type"] == "GeminiModelNotFound"]
        assert len(g_errs) == 1
    finally:
        await client_404.aclose()


@pytest.mark.asyncio
async def test_error_logs_component_constraint_audit_migration_and_fallback_mapping() -> None:
    """Verify migration SQL + schema.sql include all code components, startup check detects missing ones,
    and ErrorLogService maps unknown/DB-rejected components to 'main' preserving [component=...] in message.
    """
    schema_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    mig_path = REPO_ROOT / "db" / "migrations" / "20261213_add_gemini_error_log_component.sql"
    assert mig_path.exists()
    mig_sql = mig_path.read_text(encoding="utf-8")
    assert "DROP CONSTRAINT IF EXISTS error_logs_component_check" in mig_sql
    assert "'gemini'" in mig_sql
    assert "'gemini'" in schema_sql

    # Audit EVERY literal component="..." in bot/ against VALID_COMPONENTS, schema.sql, and migration SQL
    used_components: set[str] = set()
    for py_file in (REPO_ROOT / "bot").rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        for m in re.finditer(r'component\s*=\s*"([a-z0-9_]+)"', src):
            used_components.add(m.group(1))
    assert "gemini" in used_components
    for comp in used_components:
        assert comp in VALID_COMPONENTS, f"Component {comp!r} missing from VALID_COMPONENTS"
        assert f"'{comp}'" in schema_sql, f"Component {comp!r} missing from db/schema.sql"
        assert f"'{comp}'" in mig_sql, f"Component {comp!r} missing from migration SQL"

    # Startup constraint parser catches missing 'gemini' on old DB and passes on migrated DB
    old_def = (
        "CHECK ((component = ANY (ARRAY['announcements'::text, 'alpha'::text, 'web3'::text, "
        "'leaderboard'::text, 'onchain'::text, 'notify'::text, 'telegram'::text, 'db'::text, "
        "'admin'::text, 'wizard'::text, 'cache'::text, 'health'::text, 'main'::text])))"
    )
    assert check_error_log_constraint_components(old_def, VALID_COMPONENTS) == ["gemini"]
    new_def = old_def.replace("'main'::text", "'gemini'::text, 'main'::text")
    assert check_error_log_constraint_components(new_def, VALID_COMPONENTS) == []

    # Fallback path 1: unknown component maps to 'main' with [component=...] preserved
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    row = await err_log.log(
        severity="ERROR",
        component="future_module",
        error_type="TestErr",
        message="Something failed",
    )
    assert row is not None
    assert row["component"] == "main"
    assert "[component=future_module] Something failed" in row["error_message"]

    # Fallback path 2: simulate older Supabase rejecting component='gemini' with CheckViolation
    class _OldConstraintDb(InMemoryDatabase):
        def __init__(self) -> None:
            super().__init__()
            self.rejected_calls = 0

        async def upsert_error_log(self, **kwargs: Any) -> tuple[dict[str, Any], bool]:
            if kwargs.get("component") == "gemini":
                self.rejected_calls += 1
                raise RuntimeError(
                    'new row for relation "error_logs" violates check constraint "error_logs_component_check"'
                )
            return await super().upsert_error_log(**kwargs)

    old_db = _OldConstraintDb()
    err_old = ErrorLogService(db=old_db)
    r1 = await err_old.log(
        severity="ERROR",
        component="gemini",
        error_type="GeminiModelNotFound",
        message="model=gemini-2.5-flash not found",
    )
    assert r1 is not None
    assert old_db.rejected_calls == 1
    assert len(old_db.store.error_logs) == 1
    assert old_db.store.error_logs[0]["component"] == "main"
    assert "[component=gemini] model=gemini-2.5-flash not found" in old_db.store.error_logs[0]["error_message"]

    # 2nd Gemini error remembers 'gemini' is unsupported -> skips failing DB call, writes directly to 'main'
    await err_old.log(
        severity="WARNING",
        component="gemini",
        error_type="GeminiQuotaRateLimit",
        message="HTTP 429 quota",
    )
    assert old_db.rejected_calls == 1  # No extra failed DB write!
    assert len(old_db.store.error_logs) == 2

    # Verify those fallback entries appear in the Admin downloadable .txt report!
    _, content_bytes, _, _ = format_error_logs_txt_report(old_db.store.error_logs, summary={})
    txt = content_bytes.decode("utf-8")
    assert "[component=gemini] model=gemini-2.5-flash not found" in txt
    assert "[component=gemini] HTTP 429 quota" in txt


@pytest.mark.asyncio
async def test_price_ticker_mirror_primary_fallback_and_418_403_long_backoff() -> None:
    """Primary uses data-api.binance.vision, falls back to api.binance.com on 418/403,
    and backs off 30-60 min when blocked (0 probes every 5 min, <1h stale kept, >=1h hidden).
    """
    # Host allowlist separation: mirror allowed for read-only fetches, NOT for user event links
    assert is_official_binance_fetch_host("data-api.binance.vision") is True
    assert is_official_binance_fetch_host("api.binance.com") is True
    assert is_official_binance_fetch_host("evil.binance.vision") is False
    assert is_official_binance_host("data-api.binance.vision") is False
    assert is_safe_official_binance_url("https://data-api.binance.vision/api/v3/ticker/price") is False

    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    calls: list[str] = []
    modes = {"primary": 200, "fallback": 200}

    def _mock_mirrors(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        host = request.url.host
        code = modes["primary"] if host == "api-gcp.binance.com" else modes["fallback"]
        if code != 200:
            return httpx.Response(code, text=f"Blocked {code}")
        q_syms = request.url.params.get("symbols")
        prices = {"BNBUSDT": "453.86000000", "SENTUSDT": "0.02664000"}
        if q_syms:
            arr = json.loads(q_syms)
            return httpx.Response(200, json=[{"symbol": s, "price": prices[s]} for s in arr])
        sym = request.url.params.get("symbol", "")
        return httpx.Response(200, json={"symbol": sym, "price": prices[sym]})

    http = OfficialBinanceClient(max_retries=0)
    http._client = httpx.AsyncClient(
        transport=httpx.MockTransport(_mock_mirrors), follow_redirects=False
    )
    try:
        svc = TokenPriceService(
            http,
            okx_url=None,
            bybit_url=None,
            kraken_url=None,
            coinbase_base_url=None,
            coingecko_url=None,
            ttl_seconds=300,
            max_stale_seconds=3600,
            block_backoff_seconds=3600.0,
            error_log=err_log,
        )
        t0 = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)

        # 1. Primary (api-gcp.binance.com) succeeds in 1 call (never touches fapi)
        res = await svc.refresh_tokens(["BNB", "SENT"], now_utc=t0)
        assert len(calls) == 1
        assert calls[0].startswith(SPOT_TICKER_PRIMARY_URL)
        assert res["BNB"].price_usdt == Decimal("453.86000000")

        # 2. Primary returns HTTP 418 at t0 + 6m -> rests primary 60m and falls back to fapi.binance.com
        modes["primary"] = 418
        modes["fallback"] = 200
        t1 = t0 + timedelta(minutes=6)
        res2 = await svc.refresh_tokens(["BNB", "SENT"], now_utc=t1)
        assert calls[1].startswith(SPOT_TICKER_PRIMARY_URL)
        assert calls[2].startswith(SPOT_TICKER_FALLBACK_URL)
        assert svc.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=t1) == pytest.approx(3600.0)
        assert res2["BNB"].price_usdt == Decimal("453.86000000")

        # 3. At t0 + 12m: primary still resting -> goes straight to fallback; fallback returns 418!
        modes["fallback"] = 418
        t2 = t0 + timedelta(minutes=12)
        calls_before_t2 = len(calls)
        await svc.refresh_tokens(["BNB", "SENT"], now_utc=t2)
        assert len(calls) == calls_before_t2 + 1
        assert calls[-1].startswith(SPOT_TICKER_FALLBACK_URL)
        assert svc.source_block_remaining(SOURCE_BINANCE_FUTURES, now_utc=t2) == pytest.approx(3600.0)

        # 4. Repeated 5-min cycles while BOTH resting (+17m, +22m, +27m) -> ZERO HTTP calls!
        calls_after_block = len(calls)
        for mins in (17, 22, 27):
            t_mid = t0 + timedelta(minutes=mins)
            r_mid = await svc.refresh_tokens(["BNB", "SENT"], now_utc=t_mid)
            assert len(calls) == calls_after_block  # Never probes into block every 5 min!
            # Last good price (<1h from t1) still served as stale with its original timestamp
            assert r_mid["BNB"].is_stale is True
            assert r_mid["BNB"].fetched_at == t1

        # Only 1 incident logged
        p_errs = [e for e in db.store.error_logs if e["error_type"] == "TokenPriceFetchError"]
        assert len(p_errs) == 1

        # 5. Once >=1h past t1 (t0 + 67m) while blocked -> stale quote expires, $ value hidden (None)
        modes["primary"] = 403
        modes["fallback"] = 403
        http._backoff_until.clear()
        t_expired = t0 + timedelta(minutes=67)
        await svc.refresh_tokens(["BNB", "SENT"], now_utc=t_expired)
        assert svc.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=t_expired) == pytest.approx(3600.0)
        assert svc.get_cached_quote("BNB", now_utc=t_expired) is None
    finally:
        await http.close()
