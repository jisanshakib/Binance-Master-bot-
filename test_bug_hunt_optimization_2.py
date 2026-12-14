"""Regression & optimization verification suite for v1.10.1 (Full Bug Hunt + Optimization #2)."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.checkers.announcements import (
    AnnouncementChecker,
    _extract_alpha_claim_deadline,
    _parse_spot_rank_table,
)
from bot.checkers.http_client import FetchError, OfficialBinanceClient
from bot.checkers.leaderboard import LeaderboardChecker, fetch_light_probe_signal
from bot.checkers.onchain import OnChainChecker, RpcPool, decode_mint_log
from bot.config import BOT_VERSION, SecretRedactingFilter, Settings
from bot.formatting import (
    _alpha_points_card_header,
    format_decimal,
    format_reward_estimate,
    format_usd_amount,
    render_event_detail,
    render_event_join_guide_view,
)
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.handlers import settings as settings_handlers
from bot.handlers import start as start_handlers
from bot.health import HealthServer, HealthState
from bot.security import RateLimiter, is_safe_official_binance_url
from bot.services.calculator import (
    extract_spot_calculator_context,
    parse_alpha_early_bird_spans,
)
from bot.services.error_log import ErrorSecretRedactor
from bot.services.events import EventCandidate, EventService
from bot.services.explanation import EventExplanationService
from bot.services.gemini import GeminiAdvisor, GeminiJoinGuideBundle
from bot.services.notify import NotificationService
from bot.services.prices import (
    SOURCE_BINANCE_FUTURES,
    SOURCE_BINANCE_GCP,
    TokenPriceService,
)
from bot.services.translation import EventTranslationService
from bot.ui import _cap_telegram_text
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
NOW_REF = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
OWNER_ID = 99001


# ---------------------------------------------------------------------------
# 1. On-Chain RPC Secret Leak, Decode Crash, and Chunk Subdivision Storm
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_onchain_rpc_error_never_leaks_api_key_and_resilient_chunk_only_subdivides_range_limits() -> None:
    secret_key = "SUPER_SECRET_ALCHEMY_KEY_987654321"
    rpc_url = f"https://eth-mainnet.g.alchemy.com/v2/{secret_key}"

    def _fail_transport(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, request=request, text="Internal Server Error")

    pool = RpcPool(eth_rpc_url=rpc_url)
    pool._client = httpx.AsyncClient(transport=httpx.MockTransport(_fail_transport))
    try:
        with pytest.raises(RuntimeError) as exc_info:
            await pool.call(1, "eth_blockNumber", [])
        err_str = str(exc_info.value)
        assert secret_key not in err_str
        assert rpc_url not in err_str
        assert "HTTPStatusError(status=500)" in err_str
    finally:
        await pool.close()

    # decode_mint_log handles "0x" data and removed=True reorg logs safely
    zero_topic = "0x" + "0" * 64
    recip_topic = "0x" + "0" * 24 + "a" * 40
    transfer_topic = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
    mint_0x = decode_mint_log(
        {
            "topics": [transfer_topic, zero_topic, recip_topic],
            "transactionHash": "0xabc",
            "logIndex": "0x1",
            "blockNumber": "0x10",
            "data": "0x",
        }
    )
    assert mint_0x is not None and mint_0x["amount_raw"] == 0
    assert (
        decode_mint_log(
            {
                "topics": [transfer_topic, zero_topic, recip_topic],
                "transactionHash": "0xabc",
                "logIndex": "0x1",
                "blockNumber": "0x10",
                "data": "0x10",
                "removed": True,
            }
        )
        is None
    )

    # _fetch_chunk_resilient must NOT subdivide on network/429 outages, MUST subdivide on range limits
    calls_outage = 0

    class _OutageRpc:
        async def get_mint_logs(self, *args: Any) -> list[dict[str, Any]]:
            nonlocal calls_outage
            calls_outage += 1
            raise RuntimeError("No healthy RPC endpoints available for chain_id=1")

    checker_out = OnChainChecker(_OutageRpc(), InMemoryDatabase())  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="No healthy RPC"):
        await checker_out._fetch_chunk_resilient(1, "0x" + "1" * 40, 1000, 6000)
    assert calls_outage == 1  # No 6x subdivision storm!

    calls_range: list[tuple[int, int]] = []

    class _RangeLimitRpc:
        async def get_mint_logs(self, _c: int, _t: str, s: int, e: int) -> list[dict[str, Any]]:
            calls_range.append((s, e))
            if (e - s + 1) > 1000:
                raise RuntimeError("RPC error: block range limit exceeded (max 1000)")
            return []

    checker_rng = OnChainChecker(_RangeLimitRpc(), InMemoryDatabase())  # type: ignore[arg-type]
    assert await checker_rng._fetch_chunk_resilient(1, "0x" + "1" * 40, 1, 2000) == []
    assert len(calls_range) == 3  # 1..2000 -> split into 1..1000 and 1001..2000


# ---------------------------------------------------------------------------
# 2. Spot Light Probe JSON Keys, Bounded State Pruning & Ended Snapshot Fix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spot_light_probe_reads_eligible_trading_volume_and_bounded_state_and_ended_snapshot() -> None:
    class _GrowthPaasHTTP:
        async def post_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "code": "000000",
                "success": True,
                "data": {
                    "updatedTime": "2026-12-14T11:00:00Z",
                    "eligibleUserCount": 1450,
                    "eligibleTradingVolume": "9876543.21",
                    "resourceSummaryList": {"total": 1450, "data": [{"amount": "100"}]},
                },
            }

    sig = await fetch_light_probe_signal(_GrowthPaasHTTP(), 100048970)  # type: ignore[arg-type]
    assert sig.total_volume == Decimal("9876543.21")

    # Fallback to resourceSummaryList["data"] preserving Decimal("0")
    class _ZeroVolHTTP:
        async def post_json(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "code": "000000",
                "success": True,
                "data": {
                    "updatedTime": "2026-12-14T11:00:00Z",
                    "resourceSummaryList": {"total": 1, "data": [{"amount": "0"}]},
                },
            }

    sig0 = await fetch_light_probe_signal(_ZeroVolHTTP(), 100048970)  # type: ignore[arg-type]
    assert sig0.total_volume == Decimal("0")

    # Bounded pruning covers _post_end_state, _timing_metrics, _last_notify_at & protects active IDs
    db = InMemoryDatabase()
    lb = LeaderboardChecker(_GrowthPaasHTTP(), db, notifier=None)  # type: ignore[arg-type]
    for i in range(40):
        k = f"ev-{i}"
        lb._post_end_state[k] = {"probes": 1}
        lb._timing_metrics[k] = {"delay_seconds": 1.0}
        lb._last_notify_at[k] = NOW_REF
    lb._prune_event_state(max_entries=16, active_ids={"ev-0", "ev-1"})
    assert "ev-0" in lb._post_end_state and "ev-1" in lb._post_end_state
    assert len(lb._post_end_state) < 40
    assert len(lb._timing_metrics) < 40
    assert len(lb._last_notify_at) < 40

    # Ended event process_snapshot with after_1000_total_volume=None must NOT raise UnboundLocalError
    ev_svc = EventService(db=db)
    ev, _ = await ev_svc.ingest_candidate(
        EventCandidate(
            source="binance_announcement",
            source_event_id="ended-no-vol",
            event_type="spot_tournament",
            start_at=NOW_REF - timedelta(days=5),
            end_at=NOW_REF - timedelta(hours=1),
            prize_pool_text="100 BNB",
            prize_pool_amount=Decimal("100"),
            prize_token="BNB",
            official_url="https://www.binance.com/en/support/announcement/ended-no-vol",
            detail_en={
                "title": "Spot Tournament Ended",
                "short_title": "Spot End",
                "how_to_join": "Trade.",
                "rank_table_json": [{"rank_range": "1-1000", "reward": "100 BNB", "amount": "100", "token": "BNB"}],
                "extra_json": {"pairs": ["BNB/USDT"], "min_volume": "500 USD"},
            },
        ),
        now_utc=NOW_REF,
        allow_ended=True,
        notify=False,
    )
    assert ev is not None
    changed = await lb.process_snapshot(
        ev,
        [{"rank": 1, "user_masked": "a***1", "volume": "5000", "reward": ""}],
        total_participants=1200,
        total_volume=Decimal("50000"),
        ranked_total=1200,
        after_1000_count=200,
        after_1000_total_volume=None,
    )
    assert changed is True


# ---------------------------------------------------------------------------
# 3. Announcements: Gemini Seen Cache, Body Pre-Filter, Sprint Reset, Claim Date
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_announcements_gemini_seen_cache_body_prefilter_sprint_reset_and_claim_date() -> None:
    # 1. Sprint section reset when Main Reward follows Sprint Rewards
    body_sprint_then_main = (
        "Sprint Reward Structure:\n"
        "Round 1 (2026-12-01 to 2026-12-03): 20 BNB\n"
        "Main Reward Structure:\n"
        "1st Place | 50 BNB\n"
        "2nd Place | 30 BNB\n"
    )
    ranks, sprints = _parse_spot_rank_table(body_sprint_then_main, "BNB")
    assert len(sprints) == 1
    assert len(ranks) == 2

    # 2. Claim deadline with comma: "claim before Jan 5, 2027"
    iso_dl, _, _ = _extract_alpha_claim_deadline("Users must claim before Jan 5, 2027.", None)
    assert iso_dl == "2027-01-05T12:00:00Z"

    # 3. Gemini seen-article cache prevents repeated fetches/calls every 60s + body pre-filter catches Alpha List
    detail_fetches: dict[str, int] = {}
    gemini_calls = 0

    class _FakeCMSHttp:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            if "list" in url:
                if (params or {}).get("catalogId") == 93 and (params or {}).get("pageNo") == 1:
                    return {
                        "data": {
                            "catalogs": [
                                {
                                    "articles": [
                                        {"code": "unrelated-1", "title": "Binance Updates Tick Size for XYZ"},
                                        {"code": "alpha-list-1", "title": "Binance Alpha Will List TestToken (TTK)"},
                                    ]
                                }
                            ]
                        }
                    }
                return {"data": {"catalogs": []}}
            code = (params or {}).get("articleCode", "")
            detail_fetches[code] = detail_fetches.get(code, 0) + 1
            if code == "alpha-list-1":
                return {
                    "data": {
                        "body": (
                            "Binance Alpha Will List TestToken (TTK). Eligible users with at least 240 Binance Alpha Points "
                            "can claim 500 TTK tokens from 2026-12-15 10:00 (UTC) to 2026-12-16 10:00 (UTC). "
                            "Claiming consumes 15 Binance Alpha Points."
                        )
                    }
                }
            return {"data": {"body": "Routine tick size update announcement."}}

    class _FakeGemini:
        enabled = True

        async def classify_ambiguous_announcement(self, title: str, body: str) -> None:
            nonlocal gemini_calls
            gemini_calls += 1
            return None

    db = InMemoryDatabase()
    ev_svc = EventService(db=db)
    checker = AnnouncementChecker(_FakeCMSHttp(), ev_svc, db, gemini=_FakeGemini())  # type: ignore[arg-type]

    # Run 3 consecutive 60s cycles: unrelated-1 should be fetched & sent to Gemini AT MOST ONCE!
    await checker.run_once()
    await checker.run_once()
    await checker.run_once()
    assert detail_fetches.get("unrelated-1", 0) == 1
    assert gemini_calls == 1
    # And body-disambiguated "Binance Alpha Will List..." WAS fetched and ingested!
    assert detail_fetches.get("alpha-list-1", 0) >= 1
    ingested = await db.get_event_by_source("binance_announcement", "alpha-list-1")
    assert ingested is not None and ingested["event_type"] == "alpha_points"


# ---------------------------------------------------------------------------
# 4. Services: Auto-Checker Preserves BN, Concurrent Lost-Update Fix, notify_on_change
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_checker_preserves_translated_bn_and_concurrent_gemini_no_lost_update_and_notify_on_change() -> None:
    db = InMemoryDatabase()
    bot = FakeBot()
    await db.upsert_user(3001, "u_en")
    await db.set_user_language(3001, "en")
    notifier = NotificationService(db=db, bot=bot)
    ev_svc = EventService(db=db, notifier=notifier)

    def _cand(prize: str = "400 BNB") -> EventCandidate:
        return EventCandidate(
            source="binance_announcement",
            source_event_id="bn-preserve-1",
            event_type="spot_tournament",
            start_at=NOW_REF - timedelta(hours=2),
            end_at=NOW_REF + timedelta(days=3),
            prize_pool_text=prize,
            prize_pool_amount=Decimal(prize.split()[0]),
            prize_token="BNB",
            official_url="https://www.binance.com/en/support/announcement/bn-preserve-1",
            detail_en={
                "title": "Spot Tournament Preserve BN",
                "short_title": "Spot BN",
                "how_to_join": "Join and trade.",
                "rank_table_json": [{"rank_range": "1-1000", "reward": prize, "amount": prize.split()[0], "token": "BNB"}],
                "extra_json": {"pairs": ["BNB/USDT"], "min_volume": "500 USD"},
            },
            detail_bn=None,  # Auto-checker emits detail_bn=None!
        )

    ev, action = await ev_svc.ingest_candidate(_cand(), now_utc=NOW_REF, notify=True)
    assert ev is not None and action == "created"
    ev_id = str(ev["id"])

    # Simulate Gemini translating BN fields + generating BN join guide concurrently
    class _SlowDualGemini:
        enabled = True
        model = "gemini-test"

        async def translate_event_fields_bn(self, *args: Any, **kwargs: Any) -> Any:
            await asyncio.sleep(0.03)
            return SimpleNamespace(
                translated_fields={
                    "title": "স্পট টুর্নামেন্ট বাংলা শিরোনাম",
                    "short_title": "স্পট বাংলা",
                    "how_to_join": "জয়েন করে ট্রেড করুন।",
                },
                model="gemini-test",
                translated_at=NOW_REF,
            )

        async def generate_join_guide_bundle(self, *args: Any, **kwargs: Any) -> GeminiJoinGuideBundle:
            await asyncio.sleep(0.05)
            return GeminiJoinGuideBundle(
                explanation_en="Step 1: Join. Step 2: Trade BNB/USDT.",
                explanation_bn="ধাপ ১: জয়েন করুন। ধাপ ২: BNB/USDT ট্রেড করুন।",
                title_bn="স্পট টুর্নামেন্ট বাংলা শিরোনাম",
                short_title_bn="স্পট বাংলা",
                model="gemini-test",
                generated_at=NOW_REF,
            )

    dual_g = _SlowDualGemini()
    tr_svc = EventTranslationService(db=db, gemini=dual_g)  # type: ignore[arg-type]
    exp_svc = EventExplanationService(db=db, gemini=dual_g)  # type: ignore[arg-type]

    # Run BOTH concurrently -> NEITHER may overwrite the other!
    await asyncio.gather(
        tr_svc.translate_for_event(ev_id, now_utc=NOW_REF),
        exp_svc.generate_for_event(ev_id, now_utc=NOW_REF),
    )
    bn_after = await db.get_event_detail(ev_id, "bn")
    assert bn_after is not None
    assert bn_after["title"] == "স্পট টুর্নামেন্ট বাংলা শিরোনাম"
    assert bn_after["extra_json"].get("bn_translation_pending") is False
    assert "ধাপ ১" in (bn_after["extra_json"].get("join_guide_text") or "")

    # Now periodic 60s auto-checker re-polls unchanged event with detail_bn=None -> BN MUST STAY TRANSLATED!
    _, action2 = await ev_svc.ingest_candidate(_cand(), now_utc=NOW_REF, notify=False)
    assert action2 == "unchanged"
    bn_after_poll = await db.get_event_detail(ev_id, "bn")
    assert bn_after_poll is not None
    assert bn_after_poll["title"] == "স্পট টুর্নামেন্ট বাংলা শিরোনাম"
    assert bn_after_poll["extra_json"].get("bn_translation_pending") is False
    assert "ধাপ ১" in (bn_after_poll["extra_json"].get("join_guide_text") or "")

    # notify_on_change=True must actually broadcast a change notification (not dedupe against "new_event")
    await db.update_event_fields(ev_id, {"notify_on_change": True})
    bot.sent_messages.clear()
    _, action3 = await ev_svc.ingest_candidate(_cand("500 BNB"), now_utc=NOW_REF, notify=True)
    assert action3 == "updated"
    assert len(bot.sent_messages) == 1


# ---------------------------------------------------------------------------
# 5. Notify: Fail-Closed on DB Error, Non-Blocking Broadcast, Ended Ordering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notify_fail_closed_on_db_outage_and_concurrent_broadcast_does_not_stall() -> None:
    db = InMemoryDatabase()
    await db.upsert_user(4001, "u1")
    await db.set_user_language(4001, "en")

    class _FailingSubcatDB(InMemoryDatabase):
        async def get_subcategory(self, subcategory_id: int) -> dict[str, Any] | None:
            raise ConnectionError("Transient DB timeout")

    bad_db = _FailingSubcatDB()
    await bad_db.upsert_user(4001, "u1")
    await bad_db.set_user_language(4001, "en")
    bot = FakeBot()
    notifier_bad = NotificationService(db=bad_db, bot=bot)
    fake_ev = {
        "id": "11111111-1111-1111-1111-111111111111",
        "subcategory_id": 1,
        "event_type": "spot_tournament",
        "status": "running",
        "is_hidden": False,
        "needs_review": False,
    }
    sent, failed = await notifier_bad.broadcast(
        fake_ev, "new_event", "new_event", lambda _l: asyncio.sleep(0, result="hi")
    )
    assert sent == 0 and failed == 0
    assert bot.sent_messages == []
    # Must NOT have logged to notifications_log so next tick can retry!
    assert await bad_db.has_notification_been_sent(fake_ev["id"], "new_event", "new_event") is False

    # Urgent second broadcast must complete while slow first broadcast is sleeping between batches
    for uid in range(4100, 4105):
        await db.upsert_user(uid, f"u{uid}")
        await db.set_user_language(uid, "en")
    notifier_fast = NotificationService(db=db, bot=FakeBot(), rate_per_second=2)
    ev_a = {**fake_ev, "id": "22222222-2222-2222-2222-222222222222"}
    ev_b = {**fake_ev, "id": "33333333-3333-3333-3333-333333333333"}

    t_slow = asyncio.create_task(
        notifier_fast.broadcast(ev_a, "new_event", "k_a", lambda _l: asyncio.sleep(0, result="A"))
    )
    await asyncio.sleep(0.05)  # ev_a is now mid-sleep between batches
    t0 = asyncio.get_running_loop().time()
    # Urgent single-batch broadcast completes immediately without waiting for ev_a's 2s sleeps!
    notifier_fast.rate_per_second = 25
    s_b, _ = await notifier_fast.broadcast(
        ev_b, "leaderboard", "k_b", lambda _l: asyncio.sleep(0, result="B")
    )
    elapsed_b = asyncio.get_running_loop().time() - t0
    await t_slow
    assert s_b == 6
    assert elapsed_b < 0.5


# ---------------------------------------------------------------------------
# 6. Prices 429 Backoff + Memory Bounds + Secret Redaction (JSON/Exception)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prices_429_backoff_and_secret_redaction_json_and_exceptions() -> None:
    class _Http429:
        async def get_json(self, *args: Any, **kwargs: Any) -> Any:
            raise FetchError("HTTP 429", status_code=429, retry_after=120.0)

    ps = TokenPriceService(http_client=_Http429())
    await ps._try_binance_gcp({"BNBUSDT": "BNB"}, NOW_REF)
    assert ps.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=NOW_REF) >= 900.0
    await ps._try_binance_futures({"BNBUSDT": "BNB"}, NOW_REF)
    assert ps.source_block_remaining(SOURCE_BINANCE_FUTURES, now_utc=NOW_REF) >= 900.0

    # Secret redaction catches JSON-quoted and quoted secrets + Exception args in logging
    redactor = ErrorSecretRedactor(["exact_secret_123"])
    red_json = redactor.redact('{"api_key": "MySecretKey999", "password": "DbPass!@#"}')
    assert "MySecretKey999" not in red_json
    assert "DbPass!@#" not in red_json

    filt = SecretRedactingFilter(["decoded_pw_xyz"])
    rec = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname="x.py",
        lineno=1,
        msg="Failed: %s",
        args=(RuntimeError("connect failed with decoded_pw_xyz"),),
        exc_info=None,
    )
    filt.filter(rec)
    assert "decoded_pw_xyz" not in rec.getMessage()

    # Gemini rejects path-injection model names
    bad_g = GeminiAdvisor(api_key="AIzaFakeKeyForValidation1234567890", model="../v1beta/evil")
    with pytest.raises(ValueError, match="Invalid Gemini model"):
        bad_g._endpoint_url()
    await bad_g.close()


# ---------------------------------------------------------------------------
# 7. Security URL Crash, Rate Limit on /admin|/cancel|/done, 0-DB DoS, 24h Restart Decay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_security_url_crash_rate_limit_commands_dos_zero_db_and_24h_restart_decay() -> None:
    # Malformed URLs must return False, NEVER raise ValueError
    for bad_url in (
        "https://www.binance.com:99999/en/support",
        "https://www.binance.com:abc/en/support",
        "https://[::1/en/support",
        "https://www.binance.com.../en/support",
        "https://www.binance.com/en/support\x00evil",
    ):
        assert is_safe_official_binance_url(bad_url) is False

    # Rate limit on /admin, /cancel, /done + 0 DB reads for already-paused spammers
    raw_db = InMemoryDatabase()
    admin_reads = 0

    class _CountingAdminDB(InMemoryDatabase):
        async def get_admin(self, user_id: int) -> dict[str, Any] | None:
            nonlocal admin_reads
            admin_reads += 1
            return await super().get_admin(user_id)

    db = _CountingAdminDB(raw_db.store)
    await db.ensure_owner(OWNER_ID)
    pub_id = 66001
    await db.upsert_user(pub_id, "flooder")
    await db.set_user_language(pub_id, "en")

    rl = RateLimiter(max_actions=20, window_seconds=60.0)
    ctx = FakeContext(FakeBot(), {"db": db, "cache": BotCache(), "rate_limiter": rl})

    # Trigger 1-min pause on 21st action
    now_live = datetime.now(timezone.utc)
    for _ in range(21):
        await start_handlers.enforce_rate_limit(
            FakeUpdate(pub_id, username="flooder", text="hi"), ctx, now_utc=now_live
        )

    # Now spam /admin, /cancel, /done -> ALL blocked with ZERO replies AND ZERO DB reads!
    admin_reads = 0
    for cmd_fn, cmd_txt in (
        (admin_handlers.admin_command, "/admin"),
        (admin_handlers.cancel_command, "/cancel"),
        (admin_handlers.done_command, "/done"),
    ):
        u_cmd = FakeUpdate(pub_id, username="flooder", text=cmd_txt)
        await cmd_fn(u_cmd, ctx)
        assert u_cmd.effective_message.replies == []
    assert admin_reads == 0

    # 24h restart decay retention: between T+24h and T+48h, list_active_rate_penalties MUST still return the row!
    t_ban = NOW_REF - timedelta(hours=30)
    await db.upsert_rate_penalty(
        77001,
        username="repeat_spammer",
        violation_count=4,
        paused_until=t_ban + timedelta(hours=24),  # ended 6h ago (still within 24h clean decay window!)
        last_violation_at=t_ban,
        penalties_today=1,
        penalties_today_date=t_ban.date(),
    )
    loaded = await db.list_active_rate_penalties(now_utc=NOW_REF)
    assert any(int(r["user_id"]) == 77001 and int(r["violation_count"]) == 4 for r in loaded)

    # RateLimiter.allow() monotonic buckets never collide with check() UTC buckets
    rl2 = RateLimiter(max_actions=2, window_seconds=60.0)
    assert rl2.allow(555, now=10.0) is True
    assert rl2.check(555, now_utc=NOW_REF).allowed is True
    assert rl2.check(555, now_utc=NOW_REF + timedelta(seconds=1)).allowed is True


# ---------------------------------------------------------------------------
# 8. Formatting, Calculator, Wizard Ranks: Case-Insensitivity & Settings Visibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_formatting_decimal_html_cap_calculator_spans_and_settings_hidden_category() -> None:
    # Negative -0.x sign preservation + huge 30-digit Decimal without quantize InvalidOperation
    assert format_decimal(Decimal("-0.5")) == "-0.5"
    assert format_usd_amount(Decimal("-0.25")) == "-$0.25"
    assert format_reward_estimate(Decimal("-0.05")) == "-0.05"
    huge = Decimal("123456789012345678901234567890.123456")
    assert format_decimal(huge).startswith("123,456,789")

    # HTML truncation closes open tags cleanly and respects <= 4096 chars
    oversized = "<b>" + ("Line of bold text\n" * 400) + "</b>"
    capped = _cap_telegram_text(oversized, is_html=True)
    assert len(capped) <= 4096
    assert capped.count("<b>") == capped.count("</b>")

    # Admin-locked title on Alpha Points card is honored
    hdr, _ = _alpha_points_card_header(
        {"prize_token": "XYZ", "locked_fields": ["en.title"]},
        {"title": "Custom Admin Alpha Title", "extra_json": {"token": "XYZ"}},
        "en",
    )
    assert hdr == "Custom Admin Alpha Title"

    # Unsorted Early Bird spans sort and merge cleanly; invalid calculator decimals fail gracefully
    spans = parse_alpha_early_bird_spans(
        [{"day": "Day 3", "multiplier": "2x"}, {"day": "Day 1-2", "multiplier": "4x"}]
    )
    assert [s.start_day for s in spans] == [1, 3]
    ctx_bad, code_bad = extract_spot_calculator_context(
        {"event_type": "spot_tournament", "status": "running", "prize_token": "BNB"},
        {
            "extra_json": {
                "min_volume": "500 USD",
                "leaderboard_after_1000": {
                    "after_1000_count": 10,
                    "after_1000_total_volume": "NaN",
                    "reward_per_1000_usd": "0.1",
                    "proportional_pool": "80",
                    "cap_per_user": "0.1",
                },
            }
        },
        None,
    )
    assert ctx_bad is None and code_bad == "not_ready"

    # Hidden category is filtered out of Settings -> Notification Subscriptions
    db = InMemoryDatabase()
    cache = BotCache()
    await db.upsert_user(55001, "pub")
    await db.set_user_language(55001, "en")
    alpha_cat = next(c for c in await db.list_categories() if c["key"] == "binance_alpha")
    await db.set_category_visibility(int(alpha_cat["id"]), False)
    ctx = FakeContext(FakeBot(), {"db": db, "cache": cache})
    u_set = FakeUpdate(55001, text="subs")
    await settings_handlers.show_notification_subscriptions(u_set, ctx)
    btns = extract_button_texts(u_set.effective_message.replies[0]["reply_markup"])
    assert any("Binance Internal" in b for b in btns)
    assert not any("Binance Alpha" in b for b in btns)
    assert not any("Alpha Claim" in b for b in btns)


# ---------------------------------------------------------------------------
# 9. Optimization Regressions, Cache LRU, HTTP bypass_cache & Schema v1.10.1
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_optimizations_cache_lru_http_bypass_cache_health_and_schema_v1101() -> None:
    # 1. BotCache O(1) LRU eviction + stats includes sessions & calc_home_lists
    cache = BotCache()
    cache.users.max_size = 3
    cache.set_user(1, {"id": 1})
    cache.set_user(2, {"id": 2})
    cache.set_user(3, {"id": 3})
    # Touch key 1 -> key 2 becomes LRU and should be evicted when key 4 is inserted
    assert cache.get_user(1)[0] is True
    cache.set_user(4, {"id": 4})
    assert cache.get_user(1)[0] is True
    assert cache.get_user(2)[0] is False
    st = cache.stats()
    assert "sessions" in st and "calc_home_lists" in st

    # 2. OfficialBinanceClient must NOT insert bypass_cache=True payloads into _http_cache
    client = OfficialBinanceClient()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True})),
        follow_redirects=False,
    )
    try:
        res = await client.post_json(
            "https://www.binance.com/bapi/growth/v1/friendly/growth-paas/resource/summary/list",
            {"resourceId": 1},
            bypass_cache=True,
        )
        assert res == {"ok": True}
        assert len(client._http_cache) == 0
    finally:
        await client.close()

    # 3. HealthState ignores stale errors from disabled checkers when active_checkers is set
    db = InMemoryDatabase()
    await db.record_checker_run("announcements", True)
    await db.record_checker_run("alpha", False, "disabled endpoint 404")
    hs = HealthState(db=db, active_checkers={"announcements", "leaderboard", "onchain"})
    hs.set_bot_polling(True)
    await hs.refresh_if_stale(force=True)
    assert hs.build_payload()["status"] == "ok"

    # 4. Version bump 1.10.1 + clean single db/schema.sql (no duplicate is_visible ALTERs + new hot indexes)
    assert BOT_VERSION == "1.18.0"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "1.18.0" in raw_sql[:400]
    is_vis_alters = re.findall(
        r"ALTER\s+TABLE\s+public\.categories\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+is_visible",
        raw_sql,
        re.IGNORECASE,
    )
    assert len(is_vis_alters) == 1
    for idx_name in (
        "idx_events_subcat_visible",
        "idx_events_published_active",
        "idx_events_updated_at",
        "idx_user_rate_penalties_last_violation",
        "idx_user_rate_penalties_today",
        "idx_error_logs_dedupe_recent",
        "idx_audit_log_created_at",
    ):
        assert idx_name in raw_sql
