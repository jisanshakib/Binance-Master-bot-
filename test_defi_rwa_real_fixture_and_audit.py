"""Regression tests for v1.18.0 — DeFi parser & RWA Earn Pending Review fix (owner report 2026-12-14).

Covers Acceptance Criteria A-E:
  A. Real captured RWA Earn CMS hub announcement (a083ee130bf34f3cb36d00364a8e3351)
     + real Binance Wallet DeFi RWA Season Campaign Round 1 text (rwa-season-defi).
  B. Multi-session vs single-session DeFi validation + zero duplicate error lines.
  C. Honest dead/WAF-blocked source reporting (failed != 0) + false-positive exclusion (LoL).
  D. In-place repair of existing pending RWA Earn row (same event_id, zero duplicates,
     zero spam, garbage lock/redemption scrubbed, DeFi list shows single-session equal share).
  E. Clean BN + EN card rendering (⭐ ONLY on Plume FALX), v1.18.0 version & schema check.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.checkers.announcements import (
    AnnouncementChecker,
    _extract_body_text,
    _extract_landing_url,
    _is_garbage_redemption_or_lock,
    classify_announcement,
    detect_defi_reward_mechanic,
    parse_announcement_to_candidate,
)
from bot.checkers.http_client import FetchError
from bot.checkers.web3 import Web3Checker
from bot.config import BOT_VERSION
from bot.formatting import (
    format_utc_dhaka,
    render_event_button_label,
    render_event_detail,
)
from bot.health import HealthState
from bot.services.events import (
    EventCandidate,
    EventService,
    validate_event_candidate,
)
from bot.services.notify import NotificationService
from bot.services.scanner import FullScanService, format_scan_summary
from tests.conftest import FakeBot, InMemoryDatabase

REPO_ROOT = Path(__file__).resolve().parents[1]
OWNER_ID = 981801
NOW_AUDIT = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)

# Exact live-captured CMS article a083ee130bf34f3cb36d00364a8e3351 structure (2026-12-14)
REAL_RWA_CMS_CODE = "a083ee130bf34f3cb36d00364a8e3351"
REAL_RWA_CMS_TITLE = "Introducing RWA Earn: Explore Real-World Asset Yield Opportunities in Binance Wallet"
REAL_RWA_CAMPAIGN_URL = "https://www.binance.com/en/events/rwa-season-defi"

REAL_RWA_CMS_AST = {
    "node": "root",
    "child": [
        {
            "node": "element",
            "tag": "p",
            "child": [
                {
                    "node": "text",
                    "text": (
                        "Binance Wallet is introducing RWA Earn, a dedicated hub within Binance Wallet DeFi "
                        "that brings together various institutional-grade tokenized real-world asset (RWA) products in one place."
                    ),
                }
            ],
        },
        {
            "node": "element",
            "tag": "p",
            "child": [
                {
                    "node": "text",
                    "text": (
                        "Users can access detailed information for each product, including its underlying assets, "
                        "yield sources, fees, redemption rules, and risk disclosures."
                    ),
                }
            ],
        },
        {
            "node": "element",
            "tag": "p",
            "child": [
                {
                    "node": "text",
                    "text": (
                        "Users can also submit redemption requests according to each pool's terms. "
                        "Review the product details, including the underlying assets, expected APY, fees, risks, and redemption rules."
                    ),
                }
            ],
        },
        {
            "node": "element",
            "tag": "p",
            "child": [
                {
                    "node": "text",
                    "text": (
                        "Following the RWA Earn launch, an RWA Season campaign with a total of $1,000,000 worth of rewards "
                        "with Bitwise, Ember, Plume, Unitas will be accessible on Binance Wallet. Please see the "
                    ),
                },
                {
                    "node": "element",
                    "tag": "a",
                    "attr": {"href": "https://www.%suffixOrigin%/%locale%/events/rwa-season-defi"},
                    "child": [{"node": "text", "text": "campaign page"}],
                },
                {"node": "text", "text": " for more details."},
            ],
        },
        {
            "node": "element",
            "tag": "p",
            "child": [
                {
                    "node": "text",
                    "text": (
                        "Flexible products may still have redemption processing periods. "
                        "Redemptions are subject to the terms of each pool."
                    ),
                }
            ],
        },
    ],
}

REAL_RWA_CMS_DETAIL = {
    "code": REAL_RWA_CMS_CODE,
    "title": REAL_RWA_CMS_TITLE,
    "body": json.dumps(REAL_RWA_CMS_AST),
}

# Exact live-verified Binance Wallet DeFi RWA Season Campaign Round 1 content (https://www.binance.com/en/events/rwa-season-defi)
REAL_RWA_SEASON_CAMPAIGN_HTML = """
<html><head><title>Binance Wallet DeFi RWA Season Campaign</title></head><body>
<h1>Binance Wallet DeFi RWA Season Campaign</h1>
<p>Total of $1,000,000 total worth of rewards across RWA Earn vaults on Binance Wallet.</p>
<p>Round 1 Activity Period: 2026-12-01 00:00:00 to 2027-01-29 23:59:59 (UTC)</p>

<h2>Promotion A — Ember Bitwise Premium+ Vault</h2>
<p>Network: Ethereum (PPLUS). Min deposit: 100 USDC, cap 1,000,000 USDC. Max duration: 60 days.</p>
<p>Reward pool: 300,000 USDC total pool in boosted APR (5,000 USDC daily, proportional to deposit size).</p>

<h2>Promotion B — Plume BlackOpal Liquidstone II Vault</h2>
<p>Network: BSC (nOPAL). Min deposit: 100 USDT, cap 100,000,000 USDT. Max duration: 60 days.</p>
<p>Reward pool: $350,000 in BNB total pool in boosted APR ($5,833.33 daily, proportional).</p>

<h2>Promotion C — Plume FALX Structure Credit Facility Vault</h2>
<p>Network: Ethereum (nFXCF). Min deposit: 100 USDC. Eligible users will equally share $50,000 in BNB.</p>

<h3>Terms &amp; Conditions</h3>
<p>Hold receipt tokens for at least 1 hour in a backed-up Binance Keyless Wallet. Rewards distributed within 6 weeks.</p>
</body></html>
"""


# ---------------------------------------------------------------------------
# A. Real Captured RWA Earn Fixture & Full Parser Verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_real_rwa_earn_fixture_parses_dates_pool_3_sessions_no_garbage() -> None:
    # 1. CMS hub announcement alone: extracts landing_url AND zero garbage lock/redemption!
    hub_body = _extract_body_text(REAL_RWA_CMS_DETAIL)
    landing_url = _extract_landing_url(REAL_RWA_CMS_DETAIL, hub_body)
    assert landing_url == REAL_RWA_CAMPAIGN_URL

    hub_cand = parse_announcement_to_candidate(
        REAL_RWA_CMS_CODE, REAL_RWA_CMS_TITLE, hub_body, landing_url=landing_url
    )
    assert hub_cand is not None
    assert hub_cand.event_type == "defi"
    hub_extra = hub_cand.detail_en["extra_json"]
    assert hub_extra["landing_url"] == REAL_RWA_CAMPAIGN_URL
    assert hub_extra["redemption_rules"] is None
    assert hub_extra["lock_period"] is None
    assert _is_garbage_redemption_or_lock("redemption rules, and risk disclosures.") is True
    assert _is_garbage_redemption_or_lock("according to each pool's terms.") is True
    assert _is_garbage_redemption_or_lock("7-day redemption") is False

    # 2. Enriched with live official campaign page text via AnnouncementChecker
    class _FakeHttp200:
        async def get_text_with_status(self, url: str, **kwargs: Any) -> tuple[int, str]:
            assert url == REAL_RWA_CAMPAIGN_URL
            return 200, REAL_RWA_SEASON_CAMPAIGN_HTML

    db = InMemoryDatabase()
    svc = EventService(db=db)
    checker = AnnouncementChecker(http_client=_FakeHttp200(), event_service=svc, db=db)

    enriched = await checker._enrich_defi_candidate_from_landing(
        REAL_RWA_CMS_CODE, REAL_RWA_CMS_TITLE, hub_body, landing_url, hub_cand
    )
    assert enriched is not None

    # Exact dates (UTC + Dhaka)
    assert enriched.start_at == datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert enriched.end_at == datetime(2027, 1, 29, 23, 59, 59, tzinfo=timezone.utc)
    assert "2026-12-01 00:00 UTC / 06:00 Dhaka" == format_utc_dhaka(enriched.start_at, "en")
    assert "2027-01-29 23:59 UTC / 2027-01-30 05:59 Dhaka" == format_utc_dhaka(enriched.end_at, "en")

    # Total reward pool $1,000,000
    assert enriched.prize_pool_amount == Decimal("1000000")
    assert enriched.prize_token == "USD"
    assert enriched.official_url == f"https://www.binance.com/en/support/announcement/detail/{REAL_RWA_CMS_CODE}"

    extra = enriched.detail_en["extra_json"]
    assert extra["dates_missing"] is False
    assert extra["landing_url"] == REAL_RWA_CAMPAIGN_URL
    assert extra["redemption_rules"] is None
    assert "redemption rules, and risk disclosures" not in str(extra)

    # 3 Round 1 sessions with exact tokens, minimums, mechanics, pools, and ⭐ ONLY on FALX
    sessions = extra["sessions"]
    assert len(sessions) == 3

    s1, s2, s3 = sessions
    assert "Ember" in s1["name"] and "Bitwise" in s1["name"]
    assert s1["deposit_token"] == "USDC"
    assert s1["min_deposit"] == "100 USDC"
    assert s1["reward_mechanic"] == "apr_boost"
    assert s1["reward_pool"] == "300,000 USDC"
    assert s1["is_equal_share"] is False

    assert "Plume" in s2["name"] and "BlackOpal" in s2["name"]
    assert s2["deposit_token"] == "USDT"
    assert s2["min_deposit"] == "100 USDT"
    assert s2["reward_mechanic"] == "apr_boost"
    assert s2["reward_pool"] == "$350,000 BNB"
    assert s2["is_equal_share"] is False

    assert "Plume" in s3["name"] and "FALX" in s3["name"]
    assert s3["deposit_token"] == "USDC"
    assert s3["min_deposit"] == "100 USDC"
    assert s3["reward_mechanic"] == "equal_share"
    assert s3["reward_pool"] == "$50,000 BNB"
    assert s3["is_equal_share"] is True

    # Equal share scope is partial (FALX only), NEVER whole-event!
    assert extra["equal_share_scope"] == "partial"
    assert extra["is_equal_share"] is False

    # Verify reward mechanic precedence directly: boosted APR + proportional => apr_boost
    assert detect_defi_reward_mechanic("300,000 USDC in boosted APR (5,000 USDC daily, proportional)") == (
        False,
        "apr_boost",
    )

    # Validation passes cleanly with global deposit_token=None, min_deposit=None!
    assert extra["deposit_token"] is None
    assert extra["min_deposit"] is None
    val = validate_event_candidate(
        EventCandidate(
            source=enriched.source,
            source_event_id=enriched.source_event_id,
            event_type=enriched.event_type,
            start_at=enriched.start_at,
            end_at=enriched.end_at,
            prize_pool_text=enriched.prize_pool_text,
            prize_pool_amount=enriched.prize_pool_amount,
            prize_token=enriched.prize_token,
            official_url=enriched.official_url,
            detail_en=enriched.detail_en,
            detail_bn=enriched.detail_en,
        ),
        now_utc=NOW_AUDIT,
    )
    assert val.ok is True, val.errors


# ---------------------------------------------------------------------------
# B. Multi-Session vs Single-Session Validation & Zero Duplicate Error Lines
# ---------------------------------------------------------------------------


def test_b_validation_multi_vs_single_session_and_zero_duplicate_errors() -> None:
    base_url = "https://www.binance.com/en/support/announcement/detail/val-test"

    # 1. Multi-session DeFi with global deposit_token/min_deposit/lock_period all None -> PASSES!
    multi_ok = EventCandidate(
        source="binance_announcement",
        source_event_id="multi-ok",
        event_type="defi",
        start_at=datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        end_at=datetime(2027, 1, 29, 23, 59, tzinfo=timezone.utc),
        prize_pool_text="1,000,000 USD",
        prize_pool_amount=Decimal("1000000"),
        prize_token="USD",
        official_url=base_url,
        detail_en={
            "title": "RWA Earn Multi-Session",
            "extra_json": {
                "deposit_token": None,
                "min_deposit": None,
                "lock_period": None,
                "redemption_rules": None,
                "sessions": [
                    {"name": "Session 1: Ember", "deposit_token": "USDC", "min_deposit": "100 USDC", "reward_pool": "300,000 USDC"},
                    {"name": "Session 2: Plume", "deposit_token": "USDT", "min_deposit": "100 USDT", "reward_pool": "$350,000 BNB"},
                ],
            },
        },
        detail_bn={"title": "RWA Earn Multi-Session"},
    )
    res_ok = validate_event_candidate(multi_ok, now_utc=NOW_AUDIT)
    assert res_ok.ok is True, res_ok.errors

    # 2. Multi-session DeFi where Session 2 is missing min_deposit -> FAILS cleanly naming Session 2!
    multi_bad = EventCandidate(
        source="binance_announcement",
        source_event_id="multi-bad",
        event_type="defi",
        start_at=datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        end_at=datetime(2027, 1, 29, 23, 59, tzinfo=timezone.utc),
        prize_pool_text="1,000,000 USD",
        prize_pool_amount=Decimal("1000000"),
        prize_token="USD",
        official_url=base_url,
        detail_en={
            "title": "RWA Earn Incomplete Session",
            "extra_json": {
                "sessions": [
                    {"name": "Session 1: Ember", "deposit_token": "USDC", "min_deposit": "100 USDC"},
                    {"name": "Session 2: Plume", "deposit_token": "USDT", "min_deposit": None},
                ],
            },
        },
        detail_bn={"title": "RWA Earn Incomplete Session"},
    )
    res_bad = validate_event_candidate(multi_bad, now_utc=NOW_AUDIT)
    assert res_bad.ok is False
    assert any("Session 2: Plume" in e for e in res_bad.errors)

    # 3. Single-session DeFi still requires global deposit_token, min_deposit, AND real (non-garbage) lock/redemption!
    single_garbage = EventCandidate(
        source="binance_announcement",
        source_event_id="single-garbage",
        event_type="defi",
        start_at=datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        end_at=datetime(2027, 1, 29, 23, 59, tzinfo=timezone.utc),
        prize_pool_text="100,000 USDC",
        prize_pool_amount=Decimal("100000"),
        prize_token="USDC",
        official_url=base_url,
        detail_en={
            "title": "Single Vault With Garbage Redemption",
            "extra_json": {
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "redemption_rules": "redemption rules, and risk disclosures.",
            },
        },
        detail_bn={"title": "Single Vault With Garbage Redemption"},
    )
    res_sg = validate_event_candidate(single_garbage, now_utc=NOW_AUDIT)
    assert res_sg.ok is False
    assert "DeFi event requires lock/redemption period" in res_sg.errors

    # 4. Missing-date DeFi produces ZERO duplicate timestamp error lines!
    missing_ts = EventCandidate(
        source="binance_announcement",
        source_event_id="missing-ts",
        event_type="defi",
        start_at=None,
        end_at=None,
        prize_pool_text="1,000,000 USD",
        prize_pool_amount=Decimal("1000000"),
        prize_token="USD",
        official_url=base_url,
        detail_en={
            "title": "RWA Earn Pending",
            "extra_json": {"dates_missing": True},
        },
        detail_bn={"title": "RWA Earn Pending"},
    )
    res_ts = validate_event_candidate(missing_ts, now_utc=NOW_AUDIT)
    assert res_ts.ok is False
    ts_errs = [e for e in res_ts.errors if "start and end timestamps" in e.lower()]
    assert len(ts_errs) == 1, f"Duplicate timestamp errors found: {res_ts.errors}"
    assert len(res_ts.errors) == len(set(res_ts.errors))


# ---------------------------------------------------------------------------
# C. Honest Dead/WAF Source Reporting (failed != 0) & False-Positive Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c_honest_waf_202_and_404_source_reporting_and_lol_exclusion() -> None:
    # 1. LoL Esports prediction article must NOT false-positive as DeFi
    assert (
        classify_announcement(
            "S16: Legends Assemble — Predict LoL World Championship to Share 100,000 USDC",
            "Use Binance Wallet to deposit and predict winners for yield rewards.",
        )
        is None
    )

    db = InMemoryDatabase()
    svc = EventService(db=db)

    # 2. Linked campaign page returning HTTP 202 (AWS WAF) is NOT bypassed and reports failed != 0!
    class _FakeHttpWaf202:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            if "article/list/query" in url:
                if params and params.get("catalogId") == 49 and params.get("pageNo") == 1:
                    return {
                        "data": {
                            "catalogs": [
                                {"articles": [{"code": REAL_RWA_CMS_CODE, "title": REAL_RWA_CMS_TITLE}]}
                            ]
                        }
                    }
                return {"data": {"catalogs": [{"articles": []}]}}
            if "article/detail/query" in url:
                return {"data": REAL_RWA_CMS_DETAIL}
            raise FetchError("HTTP 404 Not Found from web3.binance.com", status_code=404)

        async def get_text_with_status(self, url: str, **kwargs: Any) -> tuple[int, str]:
            raise FetchError("HTTP 202 from www.binance.com:/en/events/rwa-season-defi", status_code=202)

    http = _FakeHttpWaf202()
    ann = AnnouncementChecker(http_client=http, event_service=svc, db=db)
    web3 = Web3Checker(http_client=http, event_service=svc, db=db)

    scanner = FullScanService(
        db=db,
        event_service=svc,
        checkers={"announcements": ann, "web3": web3},
        cooldown_seconds=0.0,
    )
    rep = await scanner.run_full_scan(owner_id=OWNER_ID, now_utc=NOW_AUDIT)

    # Honest reporting: BOTH WAF 202 linked page AND HTTP 404 legacy Web3 DeFi API show in failed_sources!
    assert len(rep.failed_sources) >= 2
    summary_en = format_scan_summary(rep, "en")
    assert "202" in summary_en and "WAF" in summary_en
    assert "404" in summary_en


# ---------------------------------------------------------------------------
# D. In-Place Repair of Existing Pending RWA Row (Zero Duplicates, Zero Spam)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_d_in_place_repair_existing_pending_rwa_row_auto_publishes_cleanly() -> None:
    db = InMemoryDatabase()
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    await db.upsert_user(9001, "owner_bn")
    await db.set_user_language(9001, "bn")
    await db.upsert_user(9002, "user_en")
    await db.set_user_language(9002, "en")

    sub = await db.get_subcategory_by_key("defi_event")
    assert sub is not None

    # Seed the exact stuck Pending Review RWA Earn row from owner report (2026-12-14)
    stuck_row = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": REAL_RWA_CMS_CODE,
            "subcategory_id": sub["id"],
            "event_type": "defi",
            "status": "upcoming",
            "is_hidden": False,
            "is_manual": False,
            "start_at": NOW_AUDIT,
            "end_at": NOW_AUDIT,
            "prize_pool_text": "1,000,000 USD",
            "prize_pool_amount": Decimal("1000000"),
            "prize_token": "USD",
            "official_url": f"https://www.binance.com/en/support/announcement/detail/{REAL_RWA_CMS_CODE}",
            "source_hash": "stuck-pending-hash",
            "locked_fields": [],
            "needs_review": True,
            "review_reason": (
                "Start and end timestamps are required (dates not found in announcement); "
                "Start and end timestamps are required; "
                "DeFi event requires deposit_token; DeFi event requires min_deposit"
            ),
            "notify_on_change": False,
            "leaderboard_url": None,
        },
        {
            "title": REAL_RWA_CMS_TITLE,
            "short_title": "RWA Earn",
            "how_to_join": "Open Binance Wallet > DeFi > RWA Earn",
            "reward_text": "1,000,000 USD",
            "rank_table_json": [],
            "extra_json": {
                "dates_missing": True,
                "redemption_rules": "redemption rules, and risk disclosures.",
            },
        },
        {
            "title": REAL_RWA_CMS_TITLE,
            "short_title": "RWA Earn",
            "how_to_join": "Open Binance Wallet > DeFi > RWA Earn",
            "reward_text": "1,000,000 USD",
            "rank_table_json": [],
            "extra_json": {
                "dates_missing": True,
                "redemption_rules": "redemption rules, and risk disclosures.",
            },
        },
    )
    orig_id = stuck_row["id"]
    assert EventService.is_broken_defi_row(stuck_row, await db.get_event_detail(orig_id, "en")) is True

    class _FakeHttpRepair:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            if "article/detail/query" in url:
                return {"data": REAL_RWA_CMS_DETAIL}
            return {}

        async def get_text_with_status(self, url: str, **kwargs: Any) -> tuple[int, str]:
            assert url == REAL_RWA_CAMPAIGN_URL
            return 200, REAL_RWA_SEASON_CAMPAIGN_HTML

    svc = EventService(db=db, notifier=notifier)
    ann = AnnouncementChecker(http_client=_FakeHttpRepair(), event_service=svc, db=db)

    summary = await svc.repair_broken_defi_events(ann_checker=ann, now_utc=NOW_AUDIT)
    assert summary["checked"] == 1
    assert summary["repaired"] == 1
    assert summary["failed"] == 0

    # Same event_id, zero duplicates, auto-published, zero notification spam!
    assert len(db.store.events) == 1
    assert len(bot.sent_messages) == 0

    repaired = await db.get_event(orig_id)
    assert repaired is not None
    assert repaired["needs_review"] is False
    assert repaired["review_reason"] is None
    assert repaired["status"] == "running"
    assert repaired["start_at"] == datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    assert repaired["end_at"] == datetime(2027, 1, 29, 23, 59, 59, tzinfo=timezone.utc)

    det_en = await db.get_event_detail(orig_id, "en")
    det_bn = await db.get_event_detail(orig_id, "bn")
    assert det_en is not None and det_bn is not None
    assert det_en["extra_json"].get("redemption_rules") is None
    assert det_bn["extra_json"].get("redemption_rules") is None
    assert "redemption rules, and risk disclosures" not in str(det_en)
    assert "redemption rules, and risk disclosures" not in str(det_bn)

    # DeFi list button shows single-session equal-share label (BN + EN)
    lbl_bn = render_event_button_label(repaired, det_bn, "bn")
    lbl_en = render_event_button_label(repaired, det_en, "en")
    assert lbl_bn.startswith("⭐ ") and "একটি session-এ সমান ভাগ" in lbl_bn
    assert lbl_en.startswith("⭐ ") and "Equal share in one session" in lbl_en

    # E. Card rendering check (BN + EN): ⭐ ONLY on FALX, Boosted APR on Ember & BlackOpal, zero garbage
    card_bn = render_event_detail(repaired, det_bn, "bn", now_utc=NOW_AUDIT)
    card_en = render_event_detail(repaired, det_en, "en", now_utc=NOW_AUDIT)

    for card in (card_bn, card_en):
        assert card.count("⭐") == 1
        assert "Ember Bitwise" in card
        assert "Plume BlackOpal" in card
        assert "Plume FALX" in card
        assert "300,000 USDC" in card
        assert "$350,000 BNB" in card
        assert "$50,000 BNB" in card
        assert "Boosted APR" in card
        assert "redemption rules, and risk disclosures" not in card
        assert "Not published" not in card
        assert "প্রকাশিত হয়নি" not in card

    assert "একটি session-এ সমান ভাগ" in card_bn
    assert "সবার জন্য সমান ভাগ!" in card_bn
    assert "Equal share in one session" in card_en
    assert "Equal Share for Everyone!" in card_en


@pytest.mark.asyncio
async def test_d2_pending_rwa_scrubs_garbage_and_dedupes_reason_even_if_waf_blocked() -> None:
    """When linked campaign page is WAF 202, repair STILL scrubs garbage text and deduplicates review_reason with 0 spam."""
    db = InMemoryDatabase()
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    sub = await db.get_subcategory_by_key("defi_event")
    assert sub is not None

    stuck_row = await db.insert_event_with_details(
        {
            "source": "binance_announcement",
            "source_event_id": REAL_RWA_CMS_CODE,
            "subcategory_id": sub["id"],
            "event_type": "defi",
            "status": "upcoming",
            "is_hidden": False,
            "is_manual": False,
            "start_at": NOW_AUDIT,
            "end_at": NOW_AUDIT,
            "prize_pool_text": "1,000,000 USD",
            "prize_pool_amount": Decimal("1000000"),
            "prize_token": "USD",
            "official_url": f"https://www.binance.com/en/support/announcement/detail/{REAL_RWA_CMS_CODE}",
            "source_hash": "stuck-waf-hash",
            "locked_fields": [],
            "needs_review": True,
            "review_reason": (
                "Start and end timestamps are required (dates not found in announcement); "
                "Start and end timestamps are required"
            ),
            "notify_on_change": False,
            "leaderboard_url": None,
        },
        {
            "title": REAL_RWA_CMS_TITLE,
            "short_title": "RWA Earn",
            "how_to_join": "Open Binance Wallet",
            "reward_text": "1,000,000 USD",
            "rank_table_json": [],
            "extra_json": {
                "dates_missing": True,
                "redemption_rules": "redemption rules, and risk disclosures.",
            },
        },
        {
            "title": REAL_RWA_CMS_TITLE,
            "short_title": "RWA Earn",
            "how_to_join": "Open Binance Wallet",
            "reward_text": "1,000,000 USD",
            "rank_table_json": [],
            "extra_json": {
                "dates_missing": True,
                "redemption_rules": "redemption rules, and risk disclosures.",
            },
        },
    )

    class _FakeHttpWaf:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            return {"data": REAL_RWA_CMS_DETAIL}

        async def get_text_with_status(self, url: str, **kwargs: Any) -> tuple[int, str]:
            raise FetchError("HTTP 202 AWS WAF", status_code=202)

    svc = EventService(db=db, notifier=notifier)
    ann = AnnouncementChecker(http_client=_FakeHttpWaf(), event_service=svc, db=db)

    await svc.repair_broken_defi_events(ann_checker=ann, now_utc=NOW_AUDIT)
    ev_after = await db.get_event(stuck_row["id"])
    assert ev_after is not None and ev_after["needs_review"] is True
    reasons = [r.strip() for r in (ev_after["review_reason"] or "").split(";") if r.strip()]
    assert len(reasons) == len(set(reasons)), f"Duplicate reasons: {reasons}"
    assert sum("start and end timestamps" in r.lower() for r in reasons) == 1

    det_en = await db.get_event_detail(stuck_row["id"], "en")
    det_bn = await db.get_event_detail(stuck_row["id"], "bn")
    assert det_en is not None and det_bn is not None
    assert det_en["extra_json"].get("redemption_rules") is None
    assert det_bn["extra_json"].get("redemption_rules") is None
    assert len(bot.sent_messages) == 0


# ---------------------------------------------------------------------------
# E. Version Bump (v1.18.0) & Single Idempotent db/schema.sql
# ---------------------------------------------------------------------------


def test_e_version_bump_1180_and_single_schema_sql() -> None:
    assert BOT_VERSION == "1.18.0"
    assert HealthState().build_payload()["version"] == "1.18.0"
    sql_files = list((REPO_ROOT / "db").glob("*.sql"))
    assert len(sql_files) == 1 and sql_files[0].name == "schema.sql"
    raw_sql = sql_files[0].read_text(encoding="utf-8")
    assert "Schema Version : 1.18.0" in raw_sql[:400]
