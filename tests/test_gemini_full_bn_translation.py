"""Tests for v1.4.7 full automatic Gemini Bengali translation of EVERY event field.

Covers:
1. New event auto-queues & saves full BN with ZERO admin tap; BN user sees BN card,
   EN user sees EN card, identical structure, for Spot AND non-Spot (DeFi, Booster, Alpha Trading).
2. Strict validation preserves numbers/dates/pairs/tokens/URLs; rejects altered numbers/pairs/URLs,
   retries once, saves NOTHING on failure, logs reason in Error Logs (component='gemini').
3. EN change re-translates unlocked fields; admin-locked BN fields are NEVER overwritten.
4. Backfill queues existing missing-BN events (rate-limited, zero duplicate notifications).
5. Gemini failure / 429 Retry-After / missing key: event still publishes in EN, retry queued,
   Admin Stats shows missing-BN count + Gemini calls today, zero crash.
6. Source-hash cache (event + field level) prevents duplicate Gemini calls; calls_today accurate.
7. Join Guide BN+EN continues generating and validating cleanly alongside full BN translation.
8. Admin Event Actions BN status (ready/pending/failed/admin-locked) + Reply-Keyboard-only
   Re-translate BN button (zero inline buttons).
9. BOT_VERSION == "1.4.7".
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest
from telegram import ReplyKeyboardMarkup

from bot.cache import BotCache
from bot.config import BOT_VERSION
from bot.formatting import render_event_detail
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.explanation import EventExplanationService
from bot.services.gemini import (
    GeminiAdvisor,
    validate_bn_translation_field,
)
from bot.services.notify import NotificationService
from bot.services.translation import EventTranslationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)

OWNER_ID = 947001
USER_EN = 947010
USER_BN = 947011
NOW = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)


def _gemini_ok_response(obj: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": json.dumps(obj, ensure_ascii=False)}]
                    }
                }
            ]
        },
    )


def _spot_candidate(slug: str = "spot-s16-bn-auto") -> EventCandidate:
    return EventCandidate(
        source="binance_announcement",
        source_event_id=slug,
        event_type="spot_tournament",
        start_at=NOW - timedelta(days=1),
        end_at=NOW + timedelta(days=5),
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url=f"https://www.binance.com/en/support/announcement/detail/{slug}",
        detail_en={
            "title": "Spot Trading Tournament Season 16: Share 400 BNB",
            "short_title": "Spot Season 16",
            "how_to_join": "1. Click Join Now on the landing page.\n2. Trade at least 500 USD on ETH/USDC or SIGN/USDT.",
            "reward_text": "400 BNB in token vouchers distributed by 2026-12-31.",
            "rank_table_json": [{"rank_range": "1st-1000th", "reward": "400 BNB"}],
            "extra_json": {
                "season": "Season 16",
                "pairs": ["ETH/USDC", "SIGN/USDT"],
                "min_volume": "500 USD",
            },
        },
    )


def _defi_candidate(slug: str = "defi-plume-bn-auto") -> EventCandidate:
    return EventCandidate(
        source="binance_announcement",
        source_event_id=slug,
        event_type="defi",
        start_at=NOW - timedelta(days=1),
        end_at=NOW + timedelta(days=30),
        prize_pool_text="$50,000 BNB",
        prize_pool_amount=Decimal("50000"),
        prize_token="BNB",
        official_url=f"https://www.binance.com/en/support/announcement/detail/{slug}",
        detail_en={
            "title": "Binance Wallet RWA Earn: Plume nFXCF Vault ($50,000 BNB)",
            "short_title": "Plume nFXCF Vault",
            "how_to_join": "1. Open Binance Wallet > Discover > DeFi.\n2. Subscribe at least 100 USDC to mint nFXCF.",
            "reward_text": "$50,000 BNB pool shared equally among 100+ USDC subscribers.",
            "rank_table_json": [],
            "extra_json": {
                "vault_name": "Plume FALX Structured Credit Facility",
                "protocol": "Plume",
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "apy": "~8.5% APY estimated",
                "lock_period": "Hold through 2027-01-29",
                "redemption_rules": "Regular monthly redemption takes 45-90 days; instant fee 0.15%.",
                "receipt_token_symbol": "nFXCF",
            },
        },
    )


def _booster_candidate(slug: str = "booster-project-bn-auto") -> EventCandidate:
    return EventCandidate(
        source="binance_announcement",
        source_event_id=slug,
        event_type="booster",
        start_at=NOW - timedelta(days=1),
        end_at=NOW + timedelta(days=14),
        prize_pool_text="1,000,000 BOOST",
        prize_pool_amount=Decimal("1000000"),
        prize_token="BOOST",
        official_url=f"https://www.binance.com/en/support/announcement/detail/{slug}",
        detail_en={
            "title": "BoostFi Pre-TGE Booster Campaign: 1,000,000 BOOST",
            "short_title": "BoostFi Booster",
            "how_to_join": "1. Open Wallet > Discover > Booster.\n2. Claim manually after lock-up ends.",
            "reward_text": "1,000,000 BOOST (2% of total supply).",
            "rank_table_json": [],
            "extra_json": {
                "project": "BoostFi",
                "token": "BOOST",
                "stages": "Week 1 of 4",
                "alpha_threshold": "61 Alpha Points (checked, not spent)",
                "quests": [
                    {"action": "Swap at least 10 USDC on BNB Chain", "verification": "on-chain"},
                    {"action": "Follow official BoostFi account", "verification": "social check"},
                ],
                "vesting": "Locked until TGE; weekly unlock schedule",
                "unlock_date": "Decided by BoostFi project team",
                "tge_date": "2027-01-15",
            },
        },
    )


def _fake_bn_translate_payload(fields: dict[str, str]) -> dict[str, str]:
    """Deterministic accurate mock Bengali translator that preserves all numbers/dates/pairs/tokens/URLs."""
    mapping = {
        "Spot Trading Tournament Season 16: Share 400 BNB": "স্পট ট্রেডিং টুর্নামেন্ট সিজন 16: 400 BNB ভাগ করুন",
        "Spot Season 16": "স্পট সিজন 16",
        "1. Click Join Now on the landing page.\n2. Trade at least 500 USD on ETH/USDC or SIGN/USDT.": "1. ল্যান্ডিং পেজে Join Now ক্লিক করুন।\n2. ETH/USDC বা SIGN/USDT-এ কমপক্ষে 500 USD ট্রেড করুন।",
        "400 BNB in token vouchers distributed by 2026-12-31.": "2026-12-31 তারিখের মধ্যে 400 BNB টোকেন ভাউচার বিতরণ করা হবে।",
        "500 USD": "500 USD (সর্বনিম্ন)",
        "Binance Wallet RWA Earn: Plume nFXCF Vault ($50,000 BNB)": "বাইন্যান্স ওয়ালেট RWA আর্ন: Plume nFXCF ভল্ট ($50,000 BNB)",
        "Plume nFXCF Vault": "Plume nFXCF ভল্ট",
        "1. Open Binance Wallet > Discover > DeFi.\n2. Subscribe at least 100 USDC to mint nFXCF.": "1. Binance Wallet > Discover > DeFi খুলুন।\n2. nFXCF মিন্ট করতে কমপক্ষে 100 USDC সাবস্ক্রাইব করুন।",
        "$50,000 BNB pool shared equally among 100+ USDC subscribers.": "100+ USDC সাবস্ক্রাইবারদের মধ্যে $50,000 BNB পুল সমানভাবে ভাগ হবে।",
        "Plume FALX Structured Credit Facility": "Plume FALX স্ট্রাকচার্ড ক্রেডিট ফ্যাসিলিটি",
        "100 USDC": "100 USDC (সর্বনিম্ন)",
        "~8.5% APY estimated": "~8.5% APY আনুমানিক",
        "Hold through 2027-01-29": "2027-01-29 পর্যন্ত হোল্ড করুন",
        "Regular monthly redemption takes 45-90 days; instant fee 0.15%.": "নিয়মিত মাসিক রিডেম্পশনে 45-90 দিন লাগে; তাৎক্ষণিক ফি 0.15%।",
        "BoostFi Pre-TGE Booster Campaign: 1,000,000 BOOST": "BoostFi প্রি-TGE বুস্টার ক্যাম্পেইন: 1,000,000 BOOST",
        "BoostFi Booster": "BoostFi বুস্টার",
        "1. Open Wallet > Discover > Booster.\n2. Claim manually after lock-up ends.": "1. Wallet > Discover > Booster খুলুন।\n2. লক-আপ শেষে ম্যানুয়ালি ক্লেইম করুন।",
        "1,000,000 BOOST (2% of total supply).": "1,000,000 BOOST (মোট সাপ্লাইয়ের 2%)।",
        "Week 1 of 4": "4 সপ্তাহের মধ্যে সপ্তাহ 1",
        "61 Alpha Points (checked, not spent)": "61 Alpha Points (যাচাই করা হবে, খরচ হবে না)",
        "Swap at least 10 USDC on BNB Chain": "BNB চেইনে কমপক্ষে 10 USDC সোয়াপ করুন",
        "on-chain": "অন-চেইন যাচাই",
        "Follow official BoostFi account": "অফিশিয়াল BoostFi অ্যাকাউন্ট ফলো করুন",
        "social check": "সোশ্যাল যাচাই",
        "Locked until TGE; weekly unlock schedule": "TGE পর্যন্ত লক থাকবে; সাপ্তাহিক আনলক সময়সূচী",
        "Decided by BoostFi project team": "BoostFi প্রজেক্ট টিম সিদ্ধান্ত নেবে",
        "2027-01-15": "2027-01-15 (নির্ধারিত তারিখ)",
    }
    return {k: mapping.get(v, f"বাংলা: {v}") for k, v in fields.items()}


def test_validation_preserves_numbers_dates_pairs_tokens_urls_and_rejects_alterations() -> None:
    """Strict field validator catches altered numbers, dates, pairs, tokens, URLs, truncation & promises."""
    assert BOT_VERSION == "1.11.0"
    assert HealthState().build_payload()["version"] == "1.11.0"

    en = (
        "Trade 500 USD on ETH/USDC by 2026-12-17 10:00 for 400 BNB (15% bonus). "
        "See https://www.binance.com/en/support/announcement/detail/s16"
    )
    good_bn = (
        "400 BNB (15% বোনাস) পেতে 2026-12-17 10:00-এর মধ্যে ETH/USDC-এ 500 USD ট্রেড করুন। "
        "দেখুন https://www.binance.com/en/support/announcement/detail/s16"
    )
    ok, errs = validate_bn_translation_field(en, good_bn, required_tokens={"BNB", "ETH", "USDC", "USD"})
    assert ok is True and errs == []

    # Altered number (500 -> 600)
    bad_num = good_bn.replace("500", "600")
    ok_n, errs_n = validate_bn_translation_field(en, bad_num, required_tokens={"BNB"})
    assert ok_n is False and any("number_mismatch" in e for e in errs_n)

    # Altered pair (ETH/USDC -> BTC/USDC)
    bad_pair = good_bn.replace("ETH/USDC", "BTC/USDC")
    ok_p, errs_p = validate_bn_translation_field(en, bad_pair, required_tokens={"BNB"})
    assert ok_p is False and any("pair_mismatch" in e for e in errs_p)

    # Altered date (2026-12-17 -> 2026-12-18)
    bad_date = good_bn.replace("2026-12-17", "2026-12-18")
    ok_d, errs_d = validate_bn_translation_field(en, bad_date, required_tokens={"BNB"})
    assert ok_d is False and any("missing_date" in e for e in errs_d)

    # Dropped token symbol (BNB removed)
    bad_tok = good_bn.replace("400 BNB", "400 টোকেন")
    ok_t, errs_t = validate_bn_translation_field(en, bad_tok, required_tokens={"BNB"})
    assert ok_t is False and any("missing_token(BNB)" in e for e in errs_t)

    # Altered URL
    bad_url = good_bn.replace("/detail/s16", "/detail/evil")
    ok_u, errs_u = validate_bn_translation_field(en, bad_url, required_tokens={"BNB"})
    assert ok_u is False and any("url_mismatch" in e for e in errs_u)

    # Profit promise injected
    bad_prom = good_bn + " নিশ্চিত লাভ!"
    ok_pr, errs_pr = validate_bn_translation_field(en, bad_prom, required_tokens={"BNB"})
    assert ok_pr is False and any("forbidden_profit_promise" in e for e in errs_pr)


@pytest.mark.asyncio
async def test_new_events_auto_translate_spot_defi_booster_no_admin_tap_and_join_guide_coexists() -> None:
    """New Spot, DeFi, and Booster events auto-queue & save full BN with ZERO admin tap;
    BN user sees BN card, EN user sees EN card, identical structure, Join Guide BN+EN still works,
    and ZERO duplicate user notifications are sent after translation finishes."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

    gemini_calls: list[dict[str, Any]] = []

    def _mock_gemini(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_text = body["contents"][0]["parts"][0]["text"]
        parsed = json.loads(user_text)
        gemini_calls.append(parsed)
        if "fields" in parsed:
            return _gemini_ok_response({"translations": _fake_bn_translate_payload(parsed["fields"])})
        # Join guide bundle call
        etype = parsed.get("event_type", "")
        if etype == "spot_tournament":
            return _gemini_ok_response(
                {
                    "title_bn": "স্পট ট্রেডিং টুর্নামেন্ট সিজন 16: 400 BNB ভাগ করুন",
                    "short_title_bn": "স্পট সিজন 16",
                    "en": {
                        "what_is_it": "Spot Season 16 trading event for 400 BNB.",
                        "steps": ["Click Join Now before trading.", "Trade 500 USD on ETH/USDC or SIGN/USDT."],
                        "how_reward_works": "Share 400 BNB vouchers.",
                        "warnings": ["Volume before Join Now does not count."],
                    },
                    "bn": {
                        "what_is_it": "400 BNB-এর Spot সিজন 16 ইভেন্ট।",
                        "steps": ["ট্রেডের আগে Join Now ক্লিক করুন।", "ETH/USDC বা SIGN/USDT-এ 500 USD ট্রেড করুন।"],
                        "how_reward_works": "400 BNB ভাউচার ভাগ হবে।",
                        "warnings": ["Join Now-এর আগের volume গণনা হবে না।"],
                    },
                }
            )
        return _gemini_ok_response(
            {
                "title_bn": None,
                "short_title_bn": None,
                "en": {
                    "what_is_it": "Official Binance Web3 event.",
                    "steps": ["Open Binance Wallet and complete the stated requirement."],
                    "how_reward_works": "Eligible users share the stated reward pool.",
                    "warnings": ["Check official page for full rules."],
                },
                "bn": {
                    "what_is_it": "অফিশিয়াল Binance Web3 ইভেন্ট।",
                    "steps": ["Binance Wallet খুলে নির্ধারিত শর্ত পূরণ করুন।"],
                    "how_reward_works": "যোগ্য ব্যবহারকারীরা নির্ধারিত reward পুল ভাগ পাবেন।",
                    "warnings": ["সম্পূর্ণ নিয়মের জন্য official page-এ দেখুন।"],
                },
            }
        )

    gemini = GeminiAdvisor(
        api_key="test-fake-gemini-key-1234567890",
        db=db,
        error_log=ErrorLogService(db=db),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_mock_gemini)),
    )
    bot = FakeBot()
    cache = BotCache()
    notifier = NotificationService(db=db, bot=bot, cache=cache)
    exp_svc = EventExplanationService(db=db, gemini=gemini, cache=cache)
    trans_svc = EventTranslationService(db=db, gemini=gemini, cache=cache)
    ev_svc = EventService(
        db=db,
        notifier=notifier,
        cache=cache,
        explanation_service=exp_svc,
        translation_service=trans_svc,
    )
    try:
        ev_spot, a1 = await ev_svc.ingest_candidate(_spot_candidate(), now_utc=NOW, notify=True)
        ev_defi, a2 = await ev_svc.ingest_candidate(_defi_candidate(), now_utc=NOW, notify=True)
        ev_boost, a3 = await ev_svc.ingest_candidate(_booster_candidate(), now_utc=NOW, notify=True)
        assert (a1, a2, a3) == ("created", "created", "created")

        # 3 new events * 3 opted-in users (owner, USER_EN, USER_BN) = 9 initial notifications
        notif_count_before = len(bot.sent_messages)
        assert notif_count_before == 9

        # Flush auto-queued background translation + join guide tasks (ZERO admin taps!)
        await trans_svc.flush_queued_tasks()
        await exp_svc.flush_queued_tasks()

        # ZERO extra notifications sent after translation/explanation completed!
        assert len(bot.sent_messages) == notif_count_before

        # 1. Spot: BN user sees BN card, EN user sees EN card, identical line count & grouping
        s_en = await db.get_event_detail(ev_spot["id"], "en")
        s_bn = await db.get_event_detail(ev_spot["id"], "bn")
        spot_card_en = render_event_detail(ev_spot, s_en, "en")
        spot_card_bn = render_event_detail(ev_spot, s_bn, "bn")
        assert len(spot_card_en.splitlines()) == len(spot_card_bn.splitlines())
        assert s_bn["title"] == "স্পট ট্রেডিং টুর্নামেন্ট সিজন 16: 400 BNB ভাগ করুন"
        assert "ETH/USDC বা SIGN/USDT-এ কমপক্ষে 500 USD ট্রেড করুন।" in s_bn["how_to_join"]
        assert "2026-12-31 তারিখের মধ্যে 400 BNB টোকেন ভাউচার বিতরণ করা হবে।" in s_bn["reward_text"]
        assert "🎯 সর্বনিম্ন volume: 500 USD" in spot_card_bn
        assert s_bn["extra_json"]["bn_translation_meta"]["status"] == "ready"
        assert s_bn["extra_json"]["bn_translation_pending"] is False
        # Join guide also generated in BOTH EN and BN!
        assert (s_en["extra_json"].get("join_guide_text") or "").strip()
        assert (s_bn["extra_json"].get("join_guide_text") or "").strip()

        # 2. DeFi: ALL non-Spot fields translated into Bengali for BN user, EN untouched for EN user
        d_en = await db.get_event_detail(ev_defi["id"], "en")
        d_bn = await db.get_event_detail(ev_defi["id"], "bn")
        defi_card_en = render_event_detail(ev_defi, d_en, "en")
        defi_card_bn = render_event_detail(ev_defi, d_bn, "bn")
        assert "Plume FALX স্ট্রাকচার্ড ক্রেডিট ফ্যাসিলিটি" in defi_card_bn
        assert "~8.5% APY আনুমানিক" in defi_card_bn
        assert "2027-01-29 পর্যন্ত হোল্ড করুন" in defi_card_bn
        assert "নিয়মিত মাসিক রিডেম্পশনে 45-90 দিন লাগে; তাৎক্ষণিক ফি 0.15%।" in defi_card_bn
        assert "nFXCF মিন্ট করতে কমপক্ষে 100 USDC সাবস্ক্রাইব করুন।" in defi_card_bn
        assert "Regular monthly redemption takes 45-90 days" in defi_card_en
        assert "Regular monthly redemption" not in defi_card_bn

        # 3. Booster: quests (action + verification), vesting, alpha_threshold, unlock_date all in BN!
        b_en = await db.get_event_detail(ev_boost["id"], "en")
        b_bn = await db.get_event_detail(ev_boost["id"], "bn")
        boost_card_en = render_event_detail(ev_boost, b_en, "en")
        boost_card_bn = render_event_detail(ev_boost, b_bn, "bn")
        assert "61 Alpha Points (যাচাই করা হবে, খরচ হবে না)" in boost_card_bn
        assert "BNB চেইনে কমপক্ষে 10 USDC সোয়াপ করুন" in boost_card_bn
        assert "অন-চেইন যাচাই" in boost_card_bn
        assert "TGE পর্যন্ত লক থাকবে; সাপ্তাহিক আনলক সময়সূচী" in boost_card_bn
        assert "BoostFi প্রজেক্ট টিম সিদ্ধান্ত নেবে" in boost_card_bn
        assert "Swap at least 10 USDC on BNB Chain" in boost_card_en
        assert "Swap at least 10 USDC" not in boost_card_bn
        assert gemini.calls_today >= 3
    finally:
        await gemini.close()


@pytest.mark.asyncio
async def test_validation_rejection_retries_once_saves_nothing_and_logs_gemini_error() -> None:
    """Altered numbers in Gemini output fail validation, retry ONCE, save NOTHING, and log reason."""
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    attempts = {"count": 0}

    def _bad_numbers_gemini(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        body = json.loads(request.content.decode("utf-8"))
        parsed = json.loads(body["contents"][0]["parts"][0]["text"])
        bad = {k: f"ভুল সংখ্যা 999999 {v}" for k, v in parsed["fields"].items()}
        return _gemini_ok_response({"translations": bad})

    gemini = GeminiAdvisor(
        api_key="test-fake-gemini-key-1234567890",
        db=db,
        error_log=err_log,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_bad_numbers_gemini)),
    )
    trans_svc = EventTranslationService(db=db, gemini=gemini, error_log=err_log)
    ev_svc = EventService(db=db, translation_service=trans_svc)
    try:
        ev, _ = await ev_svc.ingest_candidate(_defi_candidate("defi-bad-num"), now_utc=NOW, notify=False)
        await trans_svc.flush_queued_tasks()

        # Retried ONCE (attempt 1 + retry attempt 2 = 2 calls total)
        assert attempts["count"] == 2
        det_bn = await db.get_event_detail(ev["id"], "bn")
        # Nothing bad was saved!
        assert "999999" not in det_bn["title"]
        assert "999999" not in det_bn["how_to_join"]
        assert det_bn["extra_json"]["bn_translation_pending"] is True
        meta = det_bn["extra_json"]["bn_translation_meta"]
        assert meta["status"] == "failed"
        assert meta["needs_review_bn"] is True

        # Logged under component="gemini" with exact rejection reason
        rej_logs = [
            e
            for e in db.store.error_logs
            if e["component"] == "gemini" and e["error_type"] == "GeminiTranslationRejected"
        ]
        assert len(rej_logs) == 2
        assert "number_mismatch" in rej_logs[0]["error_message"]
    finally:
        await gemini.close()


@pytest.mark.asyncio
async def test_en_edit_retranslates_unlocked_while_admin_locked_bn_is_preserved_and_cache_works() -> None:
    """EN edit triggers BN re-translation for unlocked fields, NEVER overwrites admin-locked BN,
    and identical source hash is cached with 0 extra Gemini calls."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    calls: list[dict[str, str]] = []

    def _mock_gemini(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        parsed = json.loads(body["contents"][0]["parts"][0]["text"])
        calls.append(dict(parsed["fields"]))
        return _gemini_ok_response({"translations": _fake_bn_translate_payload(parsed["fields"])})

    gemini = GeminiAdvisor(
        api_key="test-fake-gemini-key-1234567890",
        db=db,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_mock_gemini)),
    )
    trans_svc = EventTranslationService(db=db, gemini=gemini)
    ev_svc = EventService(db=db, translation_service=trans_svc)
    try:
        ev, _ = await ev_svc.ingest_candidate(_defi_candidate("defi-lock-cache"), now_utc=NOW, notify=False)
        await trans_svc.flush_queued_tasks()
        assert len(calls) == 1
        assert gemini.calls_today == 1

        # Re-running with SAME source hash hits cache -> ZERO extra Gemini calls!
        res_cached = await trans_svc.translate_for_event(ev["id"], now_utc=NOW)
        assert res_cached["status"] == "cached"
        assert len(calls) == 1
        assert gemini.calls_today == 1

        # Admin locks BN title manually
        ok_lock, _ = await ev_svc.admin_edit_field(
            OWNER_ID, ev["id"], "title", "bn", "অ্যাডমিনের কাস্টম বাংলা শিরোনাম ($50,000 BNB)"
        )
        assert ok_lock is True

        # Admin edits EN redemption_rules -> auto-queues BN re-translation!
        ok_en, _ = await ev_svc.admin_edit_field(
            OWNER_ID,
            ev["id"],
            "redemption_rules",
            "en",
            "Updated redemption takes 30 days with 0.15% instant fee.",
        )
        assert ok_en is True
        await trans_svc.flush_queued_tasks()

        det_bn = await db.get_event_detail(ev["id"], "bn")
        # Locked BN title was NEVER overwritten!
        assert det_bn["title"] == "অ্যাডমিনের কাস্টম বাংলা শিরোনাম ($50,000 BNB)"
        # Updated unlocked EN field WAS translated into BN (and unchanged fields came from field cache)!
        assert "বাংলা: Updated redemption takes 30 days with 0.15% instant fee." == det_bn["extra_json"]["redemption_rules"]
        # Only the 1 changed field had to be sent to Gemini (field-level cache saved all other fields!)
        assert list(calls[-1].keys()) == ["extra.redemption_rules"]
    finally:
        await gemini.close()


@pytest.mark.asyncio
async def test_backfill_rate_limited_no_duplicate_notify_quota_failure_and_admin_ui() -> None:
    """Covers:
    - Backfill queues existing missing-BN events respecting limit=2 with zero duplicate notifications.
    - Gemini 429 Retry-After / failure: event still publishes in EN, retry queued, Admin Stats shows
      missing-BN count & Gemini calls today, Admin Event Actions shows status + Re-translate BN (Reply Keyboard only).
    """
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

    mode = {"quota_429": True}

    def _mock_gemini(request: httpx.Request) -> httpx.Response:
        if mode["quota_429"]:
            return httpx.Response(
                429,
                headers={"Retry-After": "180"},
                json={"error": {"status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}},
            )
        body = json.loads(request.content.decode("utf-8"))
        parsed = json.loads(body["contents"][0]["parts"][0]["text"])
        return _gemini_ok_response({"translations": _fake_bn_translate_payload(parsed["fields"])})

    err_log = ErrorLogService(db=db)
    gemini = GeminiAdvisor(
        api_key="test-fake-gemini-key-1234567890",
        db=db,
        error_log=err_log,
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_mock_gemini)),
    )
    bot = FakeBot()
    cache = BotCache()
    notifier = NotificationService(db=db, bot=bot, cache=cache)
    trans_svc = EventTranslationService(db=db, gemini=gemini, cache=cache, error_log=err_log)
    # Seed 3 events BEFORE translation (simulating existing DB events missing BN)
    ev_svc = EventService(db=db, notifier=notifier, cache=cache, translation_service=trans_svc)
    try:
        ev1, _ = await ev_svc.ingest_candidate(_spot_candidate("spot-bf-1"), now_utc=NOW, notify=True)
        ev2, _ = await ev_svc.ingest_candidate(_defi_candidate("defi-bf-2"), now_utc=NOW, notify=False)
        ev3, _ = await ev_svc.ingest_candidate(_booster_candidate("boost-bf-3"), now_utc=NOW, notify=False)
        await trans_svc.flush_queued_tasks()

        # 1. Event 1 STILL published in EN despite 429 quota failure!
        assert ev1["status"] == "running" and ev1["needs_review"] is False
        assert gemini.rate_limit_backoff_remaining() >= 170.0  # Respected Retry-After: 180!
        assert any(
            e["component"] == "gemini" and e["error_type"] == "GeminiQuotaRateLimit"
            for e in db.store.error_logs
        )
        notifs_after_publish = len(bot.sent_messages)
        assert notifs_after_publish == 2  # owner + USER_BN for ev1

        # 2. Admin Stats shows Events missing BN = 3 & Gemini calls today!
        ctx = FakeContext(
            bot,
            {
                "db": db,
                "cache": cache,
                "gemini": gemini,
                "translation_service": trans_svc,
                "event_service": ev_svc,
                "error_log": err_log,
            },
        )
        u_stats = FakeUpdate(OWNER_ID)
        await admin_handlers._show_admin_stats(u_stats, ctx)
        stats_txt = u_stats.effective_message.replies[-1]["text"]
        assert "Events missing BN: <b>3</b>" in stats_txt
        assert f"Gemini calls today: <b>{gemini.calls_today}</b>" in stats_txt

        # 3. Admin Event Actions shows pending status + Reply-Keyboard-only Re-translate BN button (NO inline!)
        u_ev = FakeUpdate(OWNER_ID)
        await admin_handlers._show_admin_event_actions(u_ev, ctx, ev2["id"])
        ev_reply = u_ev.effective_message.replies[-1]
        assert isinstance(ev_reply["reply_markup"], ReplyKeyboardMarkup)
        assert "BN Translation: <code>pending ⏳</code>" in ev_reply["text"]
        assert "🌐 Re-translate BN" in extract_button_texts(ev_reply["reply_markup"])

        # 4. Quota recovers -> backfill respects rate limit (limit=2) with ZERO duplicate notifications!
        mode["quota_429"] = False
        gemini._rate_limit_backoff_until = 0.0
        bf1 = await trans_svc.process_pending_and_backfill(
            limit=2, now_utc=datetime.now(timezone.utc) + timedelta(hours=1)
        )
        assert bf1["translated"] == 2
        assert len(bot.sent_messages) == notifs_after_publish  # ZERO duplicate notifications!

        counts_mid = await trans_svc.count_missing_bn()
        assert counts_mid["missing_bn"] == 1

        # 5. Admin taps Reply Keyboard "🌐 Re-translate BN" on the remaining event -> translates & shows ready!
        u_ev3 = FakeUpdate(OWNER_ID)
        await admin_handlers._show_admin_event_actions(u_ev3, ctx, ev3["id"])
        r_retrans = await tap_button(OWNER_ID, "🌐 Re-translate BN", ctx)
        assert "Bengali translation updated" in r_retrans["text"]
        assert "BN Translation: <code>ready ✅</code>" in r_retrans["text"]
        assert isinstance(r_retrans["reply_markup"], ReplyKeyboardMarkup)

        counts_end = await trans_svc.count_missing_bn()
        assert counts_end["missing_bn"] == 0
        assert len(bot.sent_messages) == notifs_after_publish
    finally:
        await gemini.close()
