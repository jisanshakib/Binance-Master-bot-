"""Tests for Gemini BN + EN user-friendly 'How to Join & Earn' explanations, validation, backfill & locks."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest

from bot.cache import BotCache
from bot.checkers.announcements import parse_announcement_to_candidate
from bot.formatting import render_event_detail, render_event_join_guide_view
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.handlers import start as start_handlers
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.explanation import EventExplanationService
from bot.services.gemini import (
    GeminiAdvisor,
    _JoinGuideBundleSchema,
    validate_join_guide_bundle,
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
from tests.test_acceptance import NOW_REF, SEASON_16_ANNOUNCEMENT, STRN_ANNOUNCEMENT

OWNER_ID = 940001
USER_EN = 940010
USER_BN = 940011
FAKE_GEMINI_KEY = "AIzaSyTestJoinGuideFakeKey1234567890"


def _gemini_ok_response(payload_dict: dict[str, Any]) -> httpx.Response:
    body = {
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {
                    "parts": [{"text": json.dumps(payload_dict, ensure_ascii=False)}]
                },
            }
        ]
    }
    return httpx.Response(200, json=body)


def _make_mock_gemini(
    responder: Any,
    *,
    db: Any = None,
    error_log: Any = None,
    daily_quota_limit: int = 200,
) -> tuple[GeminiAdvisor, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        req_json = json.loads(request.content.decode("utf-8"))
        calls.append({"url": str(request.url), "body": req_json})
        return responder(req_json, len(calls))

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    adv = GeminiAdvisor(
        api_key=FAKE_GEMINI_KEY,
        model="gemini-2.5-flash",
        db=db,
        error_log=error_log,
        http_client=client,
        max_retries=0,
        daily_quota_limit=daily_quota_limit,
    )
    return adv, calls


def _valid_spot_s16_payload() -> dict[str, Any]:
    return {
        "title_bn": "বাইন্যান্স স্পট ট্রেডিং টুর্নামেন্ট সিজন 16 (400 BNB)",
        "short_title_bn": "স্পট টুর্নামেন্ট S16",
        "en": {
            "what_is_it": "A Binance Spot trading contest where eligible traders share 400 BNB.",
            "steps": [
                "Open the Binance Spot Tournament landing page and tap Join Now first.",
                "Trade ETH/USDC or SIGN/USDT on Binance Spot (volume = total buy + sell).",
                "Reach at least 500 USD equivalent trading volume during the event.",
            ],
            "how_reward_works": "Top 1,000 ranks receive fixed tier vouchers; remaining eligible users share 80 BNB proportionally (capped at 0.1 BNB each).",
            "warnings": [
                "Trades made before tapping Join Now do not count.",
                "Zero-fee pairs are excluded; check official page for eligibility.",
            ],
        },
        "bn": {
            "what_is_it": "এটি বাইন্যান্স স্পট ট্রেডিং প্রতিযোগিতা যেখানে যোগ্য ট্রেডাররা 400 BNB ভাগ করে নেবেন।",
            "steps": [
                "প্রথমে বাইন্যান্স স্পট পেজে গিয়ে Join Now বাটনে ট্যাপ করুন।",
                "ETH/USDC বা SIGN/USDT পেয়ারে স্পট ট্রেড করুন (volume = মোট কেনা+বেচার পরিমাণ)।",
                "ইভেন্ট চলাকালীন কমপক্ষে 500 USD সমমূল্যের ট্রেড সম্পন্ন করুন।",
            ],
            "how_reward_works": "শীর্ষ 1,000 জন নির্ধারিত ভাউচার পাবেন; বাকিরা তাদের ভলিউম অনুযায়ী 80 BNB ভাগ পাবেন (প্রতি জনে সর্বোচ্চ 0.1 BNB)।",
            "warnings": [
                "Join Now চাপার আগের কোনো ট্রেড গণনা হবে না।",
                "জিরো-ফি পেয়ার বাদ যাবে; বিস্তারিত official page-এ দেখুন।",
            ],
        },
    }


def _category_fixtures() -> list[tuple[str, EventCandidate, dict[str, Any]]]:
    spot_cand = parse_announcement_to_candidate(
        "spot-cat-s16",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    assert spot_cand is not None

    alpha_trade_cand = parse_announcement_to_candidate(
        "alpha-cat-strn",
        "Binance Alpha STRN Trading Competition",
        STRN_ANNOUNCEMENT,
    )
    assert alpha_trade_cand is not None

    alpha_points_cand = EventCandidate(
        source="binance_alpha",
        source_event_id="ap-cat-cys",
        event_type="alpha_points",
        start_at=NOW_REF - timedelta(hours=1),
        end_at=NOW_REF + timedelta(hours=12),
        prize_pool_text="60 CYS",
        prize_pool_amount=Decimal("60"),
        prize_token="CYS",
        official_url="https://www.binance.com/en/support/announcement/detail/ap-cat-cys",
        detail_en={
            "title": "CYS Alpha Points Airdrop",
            "short_title": "CYS Airdrop",
            "how_to_join": "Check Alpha Points and confirm claim within 24 hours.",
            "extra_json": {
                "token": "CYS",
                "event_kind": "Airdrop",
                "threshold": 245,
                "cost_points": 15,
                "allocation": "60 CYS",
                "confirm_window": "24 hours",
            },
        },
    )
    alpha_points_payload = {
        "title_bn": "CYS আলফা পয়েন্টস এয়ারড্রপ",
        "short_title_bn": "CYS এয়ারড্রপ",
        "en": {
            "what_is_it": "Claim 60 CYS using your Binance Alpha Points.",
            "steps": [
                "Earn Alpha Points from balance and Alpha token purchases (daily 23:59:59 UTC snapshot).",
                "Check if you meet the 245 Alpha Points threshold on the Alpha Events page.",
                "Confirm your claim within 24 hours (spends 15 points).",
            ],
            "how_reward_works": "Each confirmed claim receives a fixed 60 CYS allocation.",
            "warnings": ["Points expire 15 days after being earned; unclaimed rewards expire after 24 hours."],
        },
        "bn": {
            "what_is_it": "আপনার বাইন্যান্স আলফা পয়েন্ট দিয়ে 60 CYS ক্লেইম করার ইভেন্ট।",
            "steps": [
                "ব্যালেন্স ও আলফা টোকেন কেনা থেকে আলফা পয়েন্ট জমা করুন (প্রতিদিন 23:59:59 UTC স্ন্যাপশট)।",
                "আলফা ইভেন্ট পেজে আপনার 245 পয়েন্ট হয়েছে কিনা দেখুন।",
                "24 ঘণ্টার মধ্যে ক্লেইম কনফার্ম করুন (15 পয়েন্ট খরচ হবে)।",
            ],
            "how_reward_works": "প্রতিটি কনফার্ম ক্লেইমে নির্দিষ্ট 60 CYS পাওয়া যাবে।",
            "warnings": ["পয়েন্ট অর্জনের 15 দিন পর মেয়াদ শেষ হয় এবং 24 ঘণ্টার মধ্যে কনফার্ম করতে হবে।"],
        },
    }

    defi_cand = EventCandidate(
        source="binance_web3_defi",
        source_event_id="defi-cat-nfxcf",
        event_type="defi",
        start_at=NOW_REF - timedelta(days=1),
        end_at=NOW_REF + timedelta(days=30),
        prize_pool_text="50,000 BNB",
        prize_pool_amount=Decimal("50000"),
        prize_token="BNB",
        official_url="https://web3.binance.com/en/earn/defi-cat-nfxcf",
        detail_en={
            "title": "Plume nFXCF RWA Earn Vault",
            "short_title": "Plume nFXCF",
            "how_to_join": "Deposit at least 100 USDC via Binance Wallet > Discover > DeFi.",
            "extra_json": {
                "vault_name": "Plume nFXCF",
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "apy": "~11% APY",
                "lock_period": "60 days",
                "redemption_rules": "Monthly redemption takes 45-90 days.",
            },
        },
    )
    defi_payload = {
        "title_bn": "Plume nFXCF RWA আর্ন ভল্ট",
        "short_title_bn": "Plume nFXCF",
        "en": {
            "what_is_it": "Deposit USDC into the Plume nFXCF vault via Binance Wallet to earn APY and share 50,000 BNB.",
            "steps": [
                "Open Binance Wallet > Discover > DeFi and select Plume nFXCF.",
                "Deposit at least 100 USDC to receive nFXCF receipt tokens.",
                "Hold the receipt token for the 60 days period.",
            ],
            "how_reward_works": "Earn variable ~11% APY plus a share of the 50,000 BNB reward pool.",
            "warnings": [
                "Redemption is monthly and may take 45-90 days.",
                "Principal is NOT protected; market and smart-contract risks apply.",
            ],
        },
        "bn": {
            "what_is_it": "বাইন্যান্স ওয়ালেটের Plume nFXCF ভল্টে USDC জমা রেখে APY ও 50,000 BNB পুলের অংশ পাওয়ার ইভেন্ট।",
            "steps": [
                "Binance Wallet > Discover > DeFi-তে গিয়ে Plume nFXCF খুলুন।",
                "কমপক্ষে 100 USDC জমা দিন এবং nFXCF রিসিপ্ট টোকেন নিন।",
                "60 দিন রিসিপ্ট টোকেন ধরে রাখুন।",
            ],
            "how_reward_works": "পরিবর্তনশীল ~11% APY এবং 50,000 BNB রিওয়ার্ড পুলের অংশ পাবেন।",
            "warnings": [
                "টাকা তুলতে মাসে একবার রিডেম্পশন হয় এবং 45-90 দিন লাগতে পারে।",
                "মূলধন সুরক্ষিত নয়; ক্ষতির ঝুঁকি আছে।",
            ],
        },
    }

    booster_cand = EventCandidate(
        source="binance_web3_booster",
        source_event_id="booster-cat-demo",
        event_type="booster",
        start_at=NOW_REF - timedelta(days=1),
        end_at=NOW_REF + timedelta(days=14),
        prize_pool_text="2,000,000 TKN",
        prize_pool_amount=Decimal("2000000"),
        prize_token="TKN",
        official_url="https://web3.binance.com/en/booster/demo",
        detail_en={
            "title": "Demo Pre-TGE Booster Campaign",
            "short_title": "Demo Booster",
            "how_to_join": "Complete quests in Binance Wallet > Discover > Booster and claim manually after unlock.",
            "extra_json": {
                "project": "Demo",
                "token": "TKN",
                "alpha_threshold": "61 Alpha Points (checked, not spent)",
                "quests": [{"action": "Swap 50 USDT on BNB Chain", "verification": "on-chain"}],
                "vesting": "Locked until project unlock after TGE.",
            },
        },
    )
    booster_payload = {
        "title_bn": "Demo প্রি-TGE বুস্টার ক্যাম্পেইন",
        "short_title_bn": "Demo বুস্টার",
        "en": {
            "what_is_it": "A Pre-TGE Binance Wallet quest campaign sharing 2,000,000 TKN.",
            "steps": [
                "Open Binance Wallet > Discover > Booster and check your 61 Alpha Points (checked, not spent).",
                "Complete the quest: Swap 50 USDT on BNB Chain.",
                "After project unlock/TGE, claim TKN manually in Binance Wallet (small BNB gas needed).",
            ],
            "how_reward_works": "Eligible quest completers share 2,000,000 TKN under the project vesting schedule.",
            "warnings": ["Rewards stay locked until the project unlocks them after TGE."],
        },
        "bn": {
            "what_is_it": "বাইন্যান্স ওয়ালেটের প্রি-TGE কোয়েস্ট ক্যাম্পেইন যেখানে 2,000,000 TKN ভাগ হবে।",
            "steps": [
                "Binance Wallet > Discover > Booster খুলে 61 আলফা পয়েন্ট যাচাই করুন (পয়েন্ট কাটা হবে না)।",
                "BNB চেইনে 50 USDT সোয়াপ কোয়েস্ট সম্পন্ন করুন।",
                "TGE ও আনলকের পর বাইন্যান্স ওয়ালেটে নিজে ক্লেইম করুন (অল্প BNB গ্যাস লাগবে)।",
            ],
            "how_reward_works": "কোয়েস্ট সম্পন্নকারীরা ভেস্টিং অনুযায়ী 2,000,000 TKN-এর অংশ পাবেন।",
            "warnings": ["প্রজেক্ট আনলক না করা পর্যন্ত রিওয়ার্ড লক থাকবে।"],
        },
    }

    alpha_trade_payload = {
        "title_bn": "বাইন্যান্স আলফা STRN ট্রেডিং কম্পিটিশন",
        "short_title_bn": "আলফা STRN প্রতিযোগিতা",
        "en": {
            "what_is_it": "Buy STRN on Binance Wallet or Binance Alpha to share 1,000,000 STRN per round.",
            "steps": [
                "Open Binance Wallet (Keyless) or Binance Alpha and tap Join first.",
                "Buy STRN only during Round 1 or Round 2 (selling does not count).",
                "Claim your 500 STRN reward within 14 days once claimable.",
            ],
            "how_reward_works": "Top 2,000 buyers per round share 1,000,000 STRN equally (500 STRN each).",
            "warnings": [
                "Only purchases count; third-party dApps and bridging are excluded.",
                "Binance does not publish the Top 2,000 cutoff volume.",
            ],
        },
        "bn": {
            "what_is_it": "বাইন্যান্স ওয়ালেট বা আলফায় STRN কিনে প্রতি রাউন্ডে 1,000,000 STRN ভাগ করে নেওয়ার প্রতিযোগিতা।",
            "steps": [
                "Binance Wallet (Keyless) বা Binance Alpha খুলে প্রথমে Join চাপুন।",
                "শুধু STRN কিনুন (বিক্রি গণনা হবে না)।",
                "ক্লেইম চালু হলে 14 দিনের মধ্যে 500 STRN ক্লেইম করুন।",
            ],
            "how_reward_works": "প্রতি রাউন্ডে শীর্ষ 2,000 ক্রেতা সমানভাবে 500 STRN করে পাবেন।",
            "warnings": [
                "শুধু ক্রয় গণনা হবে; থার্ড-পার্টি dApp ও ব্রিজিং বাদ।",
                "বাইন্যান্স শীর্ষ 2,000 কাটঅফ ভলিউম প্রকাশ করে না।",
            ],
        },
    }

    return [
        ("spot_tournament", spot_cand, _valid_spot_s16_payload()),
        ("alpha_trading", alpha_trade_cand, alpha_trade_payload),
        ("alpha_points", alpha_points_cand, alpha_points_payload),
        ("defi", defi_cand, defi_payload),
        ("booster", booster_cand, booster_payload),
    ]


@pytest.mark.asyncio
async def test_new_event_auto_generates_bn_en_explanation_all_5_categories_and_spot_stays_short() -> None:
    """New events auto-generate BN+EN explanations (1 call/event), BN sees BN, EN sees EN,
    Spot short card stays short while Join Guide button view shows compact BN/EN guide, ZERO dup notify."""
    db = InMemoryDatabase()
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")
    bot = FakeBot()
    cache = BotCache()
    notifier = NotificationService(db=db, bot=bot, cache=cache)

    fixtures = _category_fixtures()
    payload_by_idx = {idx + 1: p for idx, (_, _, p) in enumerate(fixtures)}
    gemini, calls = _make_mock_gemini(
        lambda _req, n: _gemini_ok_response(payload_by_idx[n]),
        db=db,
    )
    exp_svc = EventExplanationService(db=db, gemini=gemini, cache=cache)
    svc = EventService(db=db, notifier=notifier, cache=cache, explanation_service=exp_svc)

    created_events: dict[str, dict[str, Any]] = {}
    for etype, cand, _payload in fixtures:
        ev, action = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=True)
        assert action == "created" and ev is not None
        created_events[etype] = ev

    # Flush queued background tasks -> 1 batched call per event (5 total), ZERO extra user notifications!
    await exp_svc.flush_queued_tasks()
    assert len(calls) == 5
    # Only the 5 initial new-event notifications (2 users * 5 = 10), ZERO duplicate explanation notifications!
    assert len(bot.sent_messages) == 10

    # Verify Spot short card stays STRICTLY short (no bloated join-guide inline!),
    # while "📘 How to Join & Earn" / "📘 কীভাবে অংশ নেবেন ও আয় করবেন" view shows compact BN/EN guide!
    spot_ev = created_events["spot_tournament"]
    spot_en = await db.get_event_detail(spot_ev["id"], "en")
    spot_bn = await db.get_event_detail(spot_ev["id"], "bn")
    spot_card_en = render_event_detail(spot_ev, spot_en, "en")
    assert "🪜 How to join:" not in spot_card_en  # Spot card stays short!
    assert "ETH/USDC · SIGN/USDT" in spot_card_en

    ctx = FakeContext(bot, {"db": db, "cache": cache})
    u_en = FakeUpdate(USER_EN)
    await browse_handlers.show_event_detail(u_en, ctx, spot_ev["id"])
    assert "📘 How to Join & Earn" in extract_button_texts(u_en.effective_message.replies[-1]["reply_markup"])
    r_guide_en = await tap_button(USER_EN, "📘 How to Join & Earn", ctx)
    assert "How to Join &amp; Earn" in r_guide_en["text"]
    assert "ETH/USDC or SIGN/USDT" in r_guide_en["text"]
    assert "500 USD" in r_guide_en["text"]
    assert "Deadline:" in r_guide_en["text"]
    assert "Official Binance Link" in r_guide_en["text"]

    u_bn = FakeUpdate(USER_BN)
    await browse_handlers.show_event_detail(u_bn, ctx, spot_ev["id"])
    assert "📘 কীভাবে অংশ নেবেন ও আয় করবেন" in extract_button_texts(u_bn.effective_message.replies[-1]["reply_markup"])
    r_guide_bn = await tap_button(USER_BN, "📘 কীভাবে অংশ নেবেন ও আয় করবেন", ctx)
    assert "volume = মোট কেনা+বেচার পরিমাণ" in r_guide_bn["text"]
    assert "500 USD" in r_guide_bn["text"]
    assert "শেষ সময়:" in r_guide_bn["text"]
    assert "অফিসিয়াল Binance লিংক" in r_guide_bn["text"]

    # Non-Spot categories ALSO have compact BN/EN guides stored and rendered cleanly
    for etype in ("alpha_trading", "alpha_points", "defi", "booster"):
        ev_c = created_events[etype]
        d_en = await db.get_event_detail(ev_c["id"], "en")
        d_bn = await db.get_event_detail(ev_c["id"], "bn")
        assert d_en["extra_json"]["join_guide_meta"]["status"] == "ready"
        assert d_bn["extra_json"]["join_guide_meta"]["status"] == "ready"
        g_en = render_event_join_guide_view(ev_c, d_en, "en")
        g_bn = render_event_join_guide_view(ev_c, d_bn, "bn")
        assert len(g_en) <= 1800 and len(g_bn) <= 1800
        assert "📘" in g_en and "📘" in g_bn


@pytest.mark.asyncio
async def test_validation_rejects_altered_number_invented_step_and_guaranteed_profit() -> None:
    """Altered numbers, invented pairs, invented referral/futures steps, and 'guaranteed profit'
    in EN or BN are strictly rejected and logged to Error Logs."""
    cand = parse_announcement_to_candidate(
        "spot-val-s16",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    ev = {
        "id": "00000000-0000-0000-0000-000000000111",
        "event_type": "spot_tournament",
        "status": "running",
        "start_at": cand.start_at,
        "end_at": cand.end_at,
        "prize_pool_text": cand.prize_pool_text,
    }
    det_en = cand.detail_en

    # 1. Valid passes
    ok_base, reasons_base = validate_join_guide_bundle(
        _JoinGuideBundleSchema.model_validate(_valid_spot_s16_payload()), ev, det_en
    )
    assert ok_base and reasons_base == []

    # 2. Altered number (500 -> 999) rejected
    bad_num = _valid_spot_s16_payload()
    bad_num["en"]["steps"][2] = "Reach at least 999 USD trading volume."
    ok_num, r_num = validate_join_guide_bundle(_JoinGuideBundleSchema.model_validate(bad_num), ev, det_en)
    assert not ok_num and any("unverified_numbers" in r for r in r_num)

    # 3. Altered Bengali numeral (৫০০ -> ৯৯৯) rejected
    bad_bn_num = _valid_spot_s16_payload()
    bad_bn_num["bn"]["steps"][2] = "কমপক্ষে ৯৯৯ USD ট্রেড করুন।"
    ok_bn_num, r_bn_num = validate_join_guide_bundle(_JoinGuideBundleSchema.model_validate(bad_bn_num), ev, det_en)
    assert not ok_bn_num and any("unverified_numbers" in r for r in r_bn_num)

    # 4. Invented step (refer a friend) rejected
    bad_step = _valid_spot_s16_payload()
    bad_step["en"]["steps"].append("Refer a friend to double your reward.")
    ok_step, r_step = validate_join_guide_bundle(_JoinGuideBundleSchema.model_validate(bad_step), ev, det_en)
    assert not ok_step and any("invented_referral" in r for r in r_step)

    # 5. Forbidden promise ("guaranteed profit" / "নিশ্চিত লাভ") rejected
    bad_prom_en = _valid_spot_s16_payload()
    bad_prom_en["en"]["how_reward_works"] = "Join now for guaranteed profit from the 400 BNB pool."
    ok_pe, r_pe = validate_join_guide_bundle(_JoinGuideBundleSchema.model_validate(bad_prom_en), ev, det_en)
    assert not ok_pe and any("forbidden_promise" in r for r in r_pe)

    bad_prom_bn = _valid_spot_s16_payload()
    bad_prom_bn["bn"]["how_reward_works"] = "400 BNB পুল থেকে নিশ্চিত লাভ পাবেন।"
    ok_pb, r_pb = validate_join_guide_bundle(_JoinGuideBundleSchema.model_validate(bad_prom_bn), ev, det_en)
    assert not ok_pb and any("forbidden_promise" in r for r in r_pb)

    # 6. End-to-end through GeminiAdvisor -> returns None and logs GeminiExplanationRejected to Error Logs
    db = InMemoryDatabase()
    err_svc = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=OWNER_ID, secrets=())
    gemini, _ = _make_mock_gemini(lambda _req, _n: _gemini_ok_response(bad_prom_en), db=db, error_log=err_svc)
    res = await gemini.generate_join_guide_bundle(ev, det_en)
    assert res is None
    assert any(e["error_type"] == "GeminiExplanationRejected" and e["component"] == "gemini" for e in db.store.error_logs)


@pytest.mark.asyncio
async def test_en_change_regenerates_unlocked_while_admin_locked_explanation_is_preserved() -> None:
    """When EN details change, unlocked guides regenerate automatically while admin-locked BN guide is preserved."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    cache = BotCache()

    version = {"n": 1}

    def _responder(_req: dict[str, Any], _call_idx: int) -> httpx.Response:
        p = _valid_spot_s16_payload()
        if version["n"] == 2:
            p["en"]["what_is_it"] = "Updated v2: Binance Spot contest sharing 400 BNB."
            p["bn"]["what_is_it"] = "আপডেট v2: 400 BNB স্পট প্রতিযোগিতা।"
        return _gemini_ok_response(p)

    gemini, calls = _make_mock_gemini(_responder, db=db)
    exp_svc = EventExplanationService(db=db, gemini=gemini, cache=cache)
    svc = EventService(db=db, cache=cache, explanation_service=exp_svc)

    cand = parse_announcement_to_candidate(
        "spot-lock-s16",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    await exp_svc.flush_queued_tasks()
    assert len(calls) == 1

    # Source hash cache: calling generate_for_event again without EN changes makes ZERO Gemini calls!
    cached_res = await exp_svc.generate_for_event(ev["id"])
    assert cached_res["status"] == "cached"
    assert len(calls) == 1

    # Admin edits BN join guide -> locked ("bn.join_guide")!
    ok, _ = await svc.admin_edit_field(
        OWNER_ID, ev["id"], "join_guide", "bn", "অ্যাডমিনের নিজস্ব সহজ বাংলা গাইড (লক করা)।"
    )
    assert ok
    ev_locked = await db.get_event(ev["id"])
    assert "bn.join_guide" in ev_locked["locked_fields"]

    # EN detail changes -> auto-regenerates EN ONLY, preserves admin-locked BN!
    version["n"] = 2
    ok_en_edit, _ = await svc.admin_edit_field(
        OWNER_ID, ev["id"], "how_to_join", "en", "1. Tap Join Now\n2. Trade ETH/USDC or SIGN/USDT (500 USD min)."
    )
    assert ok_en_edit
    await exp_svc.flush_queued_tasks()
    assert len(calls) == 2

    det_en_after = await db.get_event_detail(ev["id"], "en")
    det_bn_after = await db.get_event_detail(ev["id"], "bn")
    assert "Updated v2" in det_en_after["extra_json"]["join_guide_text"]
    assert det_bn_after["extra_json"]["join_guide_text"] == "অ্যাডমিনের নিজস্ব সহজ বাংলা গাইড (লক করা)।"

    # Admin Join Guide view + Regenerate UI works cleanly
    ctx = FakeContext(
        FakeBot(),
        {
            "db": db,
            "cache": cache,
            "event_service": svc,
            "explanation_service": exp_svc,
            "gemini": gemini,
        },
    )
    u_view = FakeUpdate(OWNER_ID)
    await admin_handlers._show_admin_join_guide_view(u_view, ctx, ev["id"])
    view_txt = u_view.effective_message.replies[-1]["text"]
    assert "🔒" in view_txt and "Updated v2" in view_txt
    view_btns = extract_button_texts(u_view.effective_message.replies[-1]["reply_markup"])
    assert "✏️ Edit BN Guide" in view_btns
    assert "✏️ Edit EN Guide" in view_btns
    assert "🔄 Regenerate Guide" in view_btns


@pytest.mark.asyncio
async def test_backfill_existing_events_and_failure_pending_retry_without_crash_or_dup_notify() -> None:
    """Existing events backfill automatically; Gemini 429 failure leaves event published, sets pending
    + retry backoff + logs error + increments pending counts, and recovers cleanly on retry."""
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")

    bot = FakeBot()
    cache = BotCache()
    err_svc = ErrorLogService(db=db, bot=bot, owner_telegram_id=OWNER_ID, secrets=())
    notifier = NotificationService(db=db, bot=bot, cache=cache, error_log=err_svc)

    # 1. Seed existing event BEFORE Gemini/explanation service was enabled (simulates backfill)
    svc_plain = EventService(db=db, notifier=notifier, cache=cache)
    cand = parse_announcement_to_candidate(
        "spot-backfill-s16",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, action = await svc_plain.ingest_candidate(cand, now_utc=NOW_REF, notify=True)
    assert action == "created"
    initial_sent_count = len(bot.sent_messages)
    assert initial_sent_count == 2  # Initial new-event broadcast to OWNER_ID + USER_EN

    # 2. First backfill fails with HTTP 429 -> event stays live, explanation marked pending with next_retry_at
    mode = {"fail_429": True}

    def _responder(_req: dict[str, Any], _n: int) -> httpx.Response:
        if mode["fail_429"]:
            return httpx.Response(
                429, json={"error": {"status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded"}}
            )
        return _gemini_ok_response(_valid_spot_s16_payload())

    gemini, calls = _make_mock_gemini(_responder, db=db, error_log=err_svc)
    exp_svc = EventExplanationService(db=db, gemini=gemini, cache=cache, error_log=err_svc)

    stats_fail = await exp_svc.process_pending_and_backfill(limit=5, now_utc=NOW_REF)
    assert stats_fail["pending"] == 1
    assert gemini.rate_limit_backoff_remaining() > 0
    assert any(e["component"] == "gemini" and e["error_type"] == "GeminiQuotaRateLimit" for e in db.store.error_logs)

    pending_counts = await exp_svc.count_pending_explanations()
    assert pending_counts["pending_bn"] == 1 and pending_counts["pending_en"] == 1

    # Immediate backfill during 429 backoff makes 0 Gemini calls!
    calls_before = len(calls)
    stats_skip = await exp_svc.process_pending_and_backfill(limit=5, now_utc=NOW_REF + timedelta(seconds=10))
    assert stats_skip["skipped_backoff"] == 1
    assert len(calls) == calls_before

    # 3. After backoff expires and Gemini recovers -> backfill succeeds, pending drops to 0, ZERO dup user notify!
    mode["fail_429"] = False
    gemini._rate_limit_backoff_until = 0.0
    stats_ok = await exp_svc.process_pending_and_backfill(limit=5, now_utc=NOW_REF + timedelta(minutes=10))
    assert stats_ok["generated"] == 1
    assert (await exp_svc.count_pending_explanations())["pending_events"] == 0
    assert len(bot.sent_messages) == initial_sent_count  # ZERO duplicate user notifications!

    # Admin Stats shows Join guides pending: BN=0 | EN=0
    ctx = FakeContext(bot, {"db": db, "cache": cache, "explanation_service": exp_svc})
    u_stats = FakeUpdate(OWNER_ID)
    await admin_handlers._show_admin_stats(u_stats, ctx)
    assert "Join guides pending: BN=<b>0</b> | EN=<b>0</b>" in u_stats.effective_message.replies[-1]["text"]
