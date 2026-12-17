"""Comprehensive Acceptance Test Suite — Covers ALL 12 criteria in §14 using Reply Keyboards ONLY."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from telegram import ReplyKeyboardMarkup

from bot.checkers.announcements import parse_announcement_to_candidate
from bot.checkers.leaderboard import LeaderboardChecker
from bot.checkers.onchain import (
    TRANSFER_TOPIC,
    ZERO_ADDRESS_TOPIC,
    OnChainChecker,
    decode_mint_log,
)
from bot.config import SecretRedactingFilter, Settings
from bot.formatting import format_utc_dhaka, render_event_detail
from bot.handlers import admin as admin_handlers
from bot.handlers import start as start_handlers
from bot.i18n import LANG_PROMPT
from bot.services.events import (
    EventCandidate,
    EventService,
    sum_rank_table_rewards,
)
from bot.services.notify import NotificationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    InMemoryStore,
    extract_button_texts,
    tap_button,
)

NOW_REF = datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc)
OWNER_ID = 100001


# ------------------------------------------------------------------
# Core Security & Accuracy Engine Tests (§0, §8)
# ------------------------------------------------------------------
def test_config_validates_supabase_transaction_pooler_and_fallbacks() -> None:
    tx_pooler = Settings(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
        owner_telegram_id=OWNER_ID,
        database_url="postgresql://postgres.abc123:SuperSecretPw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require",
    )
    assert tx_pooler.db_connection_mode == "transaction_pooler"
    assert tx_pooler.db_pool_min == 1
    assert tx_pooler.db_pool_max == 5
    assert tx_pooler.db_statement_timeout_ms == 30_000

    sess_pooler = Settings(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
        owner_telegram_id=OWNER_ID,
        database_url="postgres://postgres.abc123:SuperSecretPw@aws-0-ap-southeast-1.pooler.supabase.com:5432/postgres?sslmode=require",
    )
    assert sess_pooler.db_connection_mode == "session_pooler"

    direct = Settings(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
        owner_telegram_id=OWNER_ID,
        database_url="postgres://postgres:SuperSecretPw@db.abc123.supabase.co:5432/postgres?sslmode=require",
    )
    assert direct.db_connection_mode == "direct"

    with pytest.raises(ValueError, match="port 5432"):
        Settings(
            bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
            owner_telegram_id=OWNER_ID,
            database_url="postgres://postgres:SuperSecretPw@db.abc123.supabase.co:6543/postgres?sslmode=require",
        )
    with pytest.raises(ValueError, match="sslmode=require"):
        Settings(
            bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
            owner_telegram_id=OWNER_ID,
            database_url="postgresql://postgres.abc123:SuperSecretPw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres",
        )


def test_secret_redaction_filter_strips_tokens_and_rpc_keys() -> None:
    secret_token = "9999999:AAHfakeTokenValueThatMustNeverLeak12345"
    secret_rpc = "https://eth-mainnet.g.alchemy.com/v2/SUPERSECRETALCHEMYKEY123456"
    flt = SecretRedactingFilter([secret_token, secret_rpc, "SUPERSECRETALCHEMYKEY123456"])
    rec = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=f"Failed calling {secret_rpc} with bot {secret_token}",
        args=(),
        exc_info=None,
    )
    flt.filter(rec)
    assert secret_token not in rec.msg
    assert "SUPERSECRETALCHEMYKEY123456" not in rec.msg
    assert "[REDACTED]" in rec.msg


def test_utc_dhaka_date_formatting() -> None:
    dt_same = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    assert format_utc_dhaka(dt_same) == "2026-12-10 10:00 UTC / 16:00 Dhaka"
    dt_cross = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)
    assert format_utc_dhaka(dt_cross) == "2026-12-10 20:00 UTC / 2026-12-11 02:00 Dhaka"


# ------------------------------------------------------------------
# ACCEPTANCE TEST 1: /start asks language -> বাংলা -> Settings -> English (Reply Keyboard)
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acceptance_01_language_flow() -> None:
    db = InMemoryDatabase()
    ctx = FakeContext(FakeBot(), {"db": db})

    u1 = FakeUpdate(user_id=2001, username="alice", text="/start")
    await start_handlers.start_command(u1, ctx)
    reply = u1.effective_message.replies[0]
    assert isinstance(reply["reply_markup"], ReplyKeyboardMarkup)
    assert LANG_PROMPT in reply["text"]
    assert extract_button_texts(reply["reply_markup"]) == ["বাংলা", "English"]

    # Choose বাংলা via Reply Keyboard button
    bn_reply = await tap_button(2001, "বাংলা", ctx, username="alice")
    assert (await db.get_user(2001))["language"] == "bn"
    assert isinstance(bn_reply["reply_markup"], ReplyKeyboardMarkup)
    assert "বাইন্যান্স ইভেন্ট ট্র্যাকার" in bn_reply["text"]
    bn_btns = extract_button_texts(bn_reply["reply_markup"])
    assert any("বাইন্যান্স ইন্টারনাল" in b for b in bn_btns)
    assert any("প্রোফাইল / সেটিংস" in b for b in bn_btns)

    # Open Settings -> change language -> English
    set_reply = await tap_button(2001, "⚙️ প্রোফাইল / সেটিংস", ctx, username="alice")
    assert "প্রোফাইল / সেটিংস" in set_reply["text"]

    lang_reply = await tap_button(2001, "🌐 ভাষা: বাংলা / English", ctx, username="alice")
    assert LANG_PROMPT in lang_reply["text"]

    en_reply = await tap_button(2001, "English", ctx, username="alice")
    assert (await db.get_user(2001))["language"] == "en"
    assert "Binance Events Tracker" in en_reply["text"]
    en_btns = extract_button_texts(en_reply["reply_markup"])
    assert any("Binance Internal" in b for b in en_btns)
    assert any("Profile / Settings" in b for b in en_btns)


# ------------------------------------------------------------------
# ACCEPTANCE TEST 2: Exact 3-category tree & sub-categories (§3)
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acceptance_02_exact_category_tree() -> None:
    db = InMemoryDatabase()
    await db.upsert_user(2002, "bob")
    await db.set_user_language(2002, "en")
    ctx = FakeContext(FakeBot(), {"db": db})

    u_menu = FakeUpdate(user_id=2002, text="/menu")
    await start_handlers.menu_command(u_menu, ctx)
    btns = extract_button_texts(u_menu.effective_message.replies[0]["reply_markup"])
    assert len(btns) == 9
    assert btns == [
        "🏦 Binance Internal",
        "🌐 Binance Web3",
        "⚡ Binance Alpha",
        "Tools",
        "Alerts",
        "Details",
        "🧮 Reward Calculator",
        "🤖 BME Advisor",
        "⚙️ Profile / Settings",
    ]

    # Internal -> ONLY Spot Trading Tournament
    r_int = await tap_button(2002, "🏦 Binance Internal", ctx)
    int_btns = [
        b
        for b in extract_button_texts(r_int["reply_markup"])
        if b not in ("⬅️ Back", "🏠 Main Menu")
    ]
    assert int_btns == ["📌 Spot Trading Tournament"]
    await tap_button(2002, "🏠 Main Menu", ctx)

    # Web3 -> DeFi Event + Booster Campaign + Pre-TGE (strictly separated)
    r_web3 = await tap_button(2002, "🌐 Binance Web3", ctx)
    web3_btns = [
        b
        for b in extract_button_texts(r_web3["reply_markup"])
        if b not in ("⬅️ Back", "🏠 Main Menu")
    ]
    assert web3_btns == ["📌 DeFi Event", "📌 Booster Campaign", "📌 Pre-TGE"]
    await tap_button(2002, "🏠 Main Menu", ctx)

    # Alpha -> Alpha Points Events + Alpha Trading Competition
    r_alpha = await tap_button(2002, "⚡ Binance Alpha", ctx)
    alpha_btns = [
        b
        for b in extract_button_texts(r_alpha["reply_markup"])
        if b not in ("⬅️ Back", "🏠 Main Menu")
    ]
    assert alpha_btns == ["📌 Alpha Points Events", "📌 Alpha Trading Competition"]


# ------------------------------------------------------------------
# ACCEPTANCE TEST 3: No free-text search -> returns Main Menu
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acceptance_03_no_typed_search_returns_main_menu() -> None:
    db = InMemoryDatabase()
    await db.upsert_user(2003, "charlie")
    await db.set_user_language(2003, "en")
    ctx = FakeContext(FakeBot(), {"db": db})

    reply = await tap_button(2003, "Spot Tournament Season 16", ctx)
    assert "Binance Events Tracker" in reply["text"]
    assert extract_button_texts(reply["reply_markup"]) == [
        "🏦 Binance Internal",
        "🌐 Binance Web3",
        "⚡ Binance Alpha",
        "Tools",
        "Alerts",
        "Details",
        "🧮 Reward Calculator",
        "🤖 BME Advisor",
        "⚙️ Profile / Settings",
    ]


# ------------------------------------------------------------------
# ACCEPTANCE TEST 4: Spot Trading Tournament Season 16 + Sum Reconciliation
# ------------------------------------------------------------------
SEASON_16_ANNOUNCEMENT = """
Binance Spot Trading Tournament Season 16 — Share 400 BNB in Token Vouchers!

Promotion Period: 2026-12-10 10:00 UTC to 2026-12-17 10:00 UTC
Eligible Spot Trading Pairs: ETH/USDC, SIGN/USDT
Minimum trading volume: 500 USD equivalent in eligible pairs (zero-fee pairs excluded).
Eligible users: Verified new and regular users, VIP 1-3.

Total Prize Pool: 400 BNB in token vouchers.

Main Rank Table:
1st: 4 BNB
2nd: 3.2 BNB
3rd: 2 BNB
4th: 1.6 BNB
5th: 1.2 BNB
6-20: equal split of 16 BNB
21-50: equal split of 24 BNB
51-200: equal split of 96 BNB
201-1000: equal split of 160 BNB
All remaining eligible: proportional share of 80 BNB, capped at 0.1 BNB each

Your allocation = (Your volume / Total volume of all eligible participants ranked after 1000th) x Proportional pool.

Sprint Reward:
Sprint Round 1 (2026-12-10 to 2026-12-12): Top 5 share 6 BNB
Sprint Round 2 (2026-12-12 to 2026-12-14): Top 5 share 6 BNB

Reward Distribution: Token vouchers will be distributed by 2026-12-31 and expire 21 days after distribution.
"""


@pytest.mark.asyncio
async def test_acceptance_04_spot_season_16_and_rank_reconciliation() -> None:
    db = InMemoryDatabase()
    svc = EventService(db=db, notifier=None)

    cand = parse_announcement_to_candidate(
        article_code="spot-tournament-s16",
        title="Binance Spot Trading Tournament Season 16",
        body=SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    assert cand.event_type == "spot_tournament"
    assert cand.prize_pool_amount == Decimal("400")
    assert cand.prize_token == "BNB"
    assert sorted(cand.detail_en["extra_json"]["pairs"]) == ["ETH/USDC", "SIGN/USDT"]

    rank_sum, errs = sum_rank_table_rewards(
        cand.detail_en["rank_table_json"],
        expected_token="BNB",
        sprint_rounds=cand.detail_en["extra_json"]["sprint_rounds"],
    )
    assert errs == []
    assert rank_sum == Decimal("400")
    assert len(cand.detail_en["rank_table_json"]) == 10
    assert len(cand.detail_en["extra_json"]["sprint_rounds"]) == 2

    ev, action = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert action == "created"
    assert ev["needs_review"] is False

    det = await db.get_event_detail(ev["id"], "en")
    # Full parsed data stays stored in DB for admin/calculations
    assert len(det["rank_table_json"]) == 10
    assert len(det["extra_json"]["sprint_rounds"]) == 2

    # User-facing Spot card is the locked Style 1 version
    rendered = render_event_detail(ev, det, "en")
    assert "🏆 <b>Spot Season 16</b>" in rendered
    assert "💰 Prize: 400 BNB" in rendered
    assert "ETH/USDC · SIGN/USDT" in rendered
    assert "Minimum volume: 500 USD" in rendered
    assert "🟢 Running · Ends in " in rendered
    assert "Ends: 17 Dec 16:00 Dhaka" in rendered
    assert "👥 After Top 1,000: not published yet" in rendered
    assert "Main Rank Table" not in rendered
    assert "Sprint Rounds" not in rendered
    assert 'href="https://www.binance.com/en/support/announcement/detail/spot-tournament-s16"' in rendered
    assert ">Official Binance Link</a>" in rendered

    broken_body = SEASON_16_ANNOUNCEMENT.replace(
        "201-1000: equal split of 160 BNB", "201-1000: equal split of 100 BNB"
    )
    broken_cand = parse_announcement_to_candidate(
        article_code="spot-tournament-broken",
        title="Binance Spot Trading Tournament Broken",
        body=broken_body,
    )
    assert broken_cand is not None
    broken_ev, broken_action = await svc.ingest_candidate(
        broken_cand, now_utc=NOW_REF, notify=False
    )
    assert broken_action == "needs_review"
    assert broken_ev["needs_review"] is True
    visible = await db.list_visible_events_for_subcategory(1, "en", now_utc=NOW_REF)
    assert all(e["id"] != broken_ev["id"] for e, _ in visible)


# ------------------------------------------------------------------
# ACCEPTANCE TEST 5: Alpha Trading Competition STRN + Early Bird table
# ------------------------------------------------------------------
STRN_ANNOUNCEMENT = """
Binance Alpha STRN Trading Competition — Share 1,000,000 STRN Per Round!

1st Round: 2026-12-10 13:00 UTC to 2026-12-17 13:00 UTC
2nd Round: 2026-12-17 13:00 UTC to 2026-12-24 13:00 UTC

Prize pool of 1,000,000 STRN per round. Top 2,000 buyers share equally = 500 STRN each.

Early Bird Boost Multiplier:
Day 1-2: 2.0x
Day 3-4: 1.8x
Day 5: 1.5x
Day 6: 1.3x
Day 7: 1.0x

Rising Trader Boost: Users with fewer than 3 previous Alpha competition wins get an extra 1.2x on actual volume up to 5,000 USDT.
Claim deadline: Claimable within 14 days after rewards become available.
"""


@pytest.mark.asyncio
async def test_acceptance_05_alpha_trading_strn() -> None:
    db = InMemoryDatabase()
    svc = EventService(db=db, notifier=None)

    cand = parse_announcement_to_candidate(
        article_code="alpha-strn-comp",
        title="Binance Alpha STRN Trading Competition",
        body=STRN_ANNOUNCEMENT,
    )
    assert cand is not None
    assert cand.event_type == "alpha_trading"
    assert cand.start_at == datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc)
    assert cand.end_at == datetime(2026, 12, 24, 13, 0, tzinfo=timezone.utc)

    eb = cand.detail_en["extra_json"]["early_bird_multipliers"]
    assert eb == [
        {"day": "Day 1-2", "multiplier": "2.0x"},
        {"day": "Day 3-4", "multiplier": "1.8x"},
        {"day": "Day 5", "multiplier": "1.5x"},
        {"day": "Day 6", "multiplier": "1.3x"},
        {"day": "Day 7", "multiplier": "1.0x"},
    ]
    assert cand.detail_en["extra_json"]["per_winner"] == "500 STRN"
    assert cand.detail_en["extra_json"]["winners_count"] == "Top 2,000"

    ev, action = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert action == "created"
    det = await db.get_event_detail(ev["id"], "en")
    rendered = render_event_detail(ev, det, "en", now_utc=NOW_REF)
    assert "🔺 <b>Alpha Trading — STRN</b>" in rendered
    assert "1,000,000 STRN" in rendered
    assert "500 STRN each" in rendered
    assert "⚖️ Volume count multiplier:" in rendered
    assert "2.0x" in rendered and "1.0x" in rendered
    assert "Finish in Top 2,000 to win" in rendered
    assert "cutoff" not in rendered.lower()


# ------------------------------------------------------------------
# ACCEPTANCE TEST 6: DeFi / On-Chain nFXCF Backfill & Deduplication
# ------------------------------------------------------------------
class FakeNfxcfRpcPool:
    def __init__(self) -> None:
        self.calls: list[tuple[int, int]] = []
        self.latest_block = 26598352  # safe_head = 26598340 (-12 blocks)
        self._logs: list[dict[str, Any]] = [
            {
                "transactionHash": "0xdc0680d96dde7278442ebcbb693c36ca9e5eb52a353a360e41075d691f01d583",
                "logIndex": "0x5",
                "blockNumber": hex(26598215),
                "topics": [
                    TRANSFER_TOPIC,
                    ZERO_ADDRESS_TOPIC,
                    "0x0000000000000000000000009b391c655e847033ee163a95d441b975ed23c553",
                ],
                "data": hex(96_825_099),
            }
        ]
        for i in range(1, 2976):
            addr = f"{i:040x}"
            blk = 26531542 + (i * 20)
            self._logs.append(
                {
                    "transactionHash": f"0x{i:064x}",
                    "logIndex": "0x1",
                    "blockNumber": hex(blk),
                    "topics": [
                        TRANSFER_TOPIC,
                        ZERO_ADDRESS_TOPIC,
                        "0x" + ("0" * 24) + addr,
                    ],
                    "data": hex(97_000_000),
                }
            )
        for j in range(1, 8):
            addr = f"{j:040x}"
            self._logs.append(
                {
                    "transactionHash": f"0x{(100000 + j):064x}",
                    "logIndex": "0x2",
                    "blockNumber": hex(26590000 + j),
                    "topics": [
                        TRANSFER_TOPIC,
                        ZERO_ADDRESS_TOPIC,
                        "0x" + ("0" * 24) + addr,
                    ],
                    "data": hex(98_000_000),
                }
            )

    async def get_latest_block(self, chain_id: int) -> int:
        assert chain_id == 1
        return self.latest_block

    async def get_mint_logs(
        self, chain_id: int, token_address: str, from_block: int, to_block: int
    ) -> list[dict[str, Any]]:
        assert to_block - from_block + 1 <= 5_000
        assert token_address.lower() == "0x066d10e240999aea6798b2e2ca0bdac2923cbdff"
        self.calls.append((from_block, to_block))
        return [
            lg
            for lg in self._logs
            if from_block <= int(lg["blockNumber"], 16) <= to_block
        ]


@pytest.mark.asyncio
async def test_acceptance_06_defi_nfxcf_onchain_backfill_and_no_double_count() -> None:
    db = InMemoryDatabase()
    svc = EventService(db=db, notifier=None)
    cand = EventCandidate(
        source="binance_web3_defi",
        source_event_id="rwa-earn-plume-nfxcf",
        event_type="defi",
        start_at=datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        end_at=datetime(2027, 1, 29, 23, 59, tzinfo=timezone.utc),
        prize_pool_text="50,000 BNB",
        prize_pool_amount=Decimal("50000"),
        prize_token="BNB",
        official_url="https://web3.binance.com/en/earn/rwa-plume-nfxcf",
        detail_en={
            "title": "RWA Earn — Plume FALX Structured Credit Facility (nFXCF)",
            "short_title": "Plume nFXCF Vault",
            "how_to_join": "1. Open Binance Wallet > Discover > DeFi.\n2. Subscribe >= 100 USDC.",
            "reward_text": "$50,000 in BNB equally shared by 100+ USDC subscribers",
            "rank_table_json": [],
            "extra_json": {
                "vault_name": "Nest FalconX CLO (nFXCF)",
                "protocol": "Plume",
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "apy": "~10% APY",
                "lock_period": "2026-12-01 to 2027-01-29",
                "redemption_rules": "Regular redemption monthly (45-90 days); instant redemption 0.15% fee.",
                "receipt_token_symbol": "nFXCF",
            },
        },
        defi_vault={
            "chain_id": 1,
            "receipt_token": "0x066d10e240999aea6798b2e2ca0bdac2923cbdff",
            "receipt_decimals": 6,
            "deposit_token": "USDC",
            "min_deposit": Decimal("100"),
            "start_block": 26531542,
            "last_scanned_block": 0,
            "prize_pool_usd": Decimal("50000"),
            "share_rule": "equal",
        },
    )
    ev, action = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert action == "created"

    rpc = FakeNfxcfRpcPool()
    checker = OnChainChecker(rpc_pool=rpc, db=db)

    stats1 = await checker.scan_event_by_id(ev["id"])
    assert stats1["unique_participants"] >= 2976
    assert stats1["mint_events"] >= 2983
    assert stats1["last_scanned_block"] == 26598340

    ref_key = (
        ev["id"],
        "0xdc0680d96dde7278442ebcbb693c36ca9e5eb52a353a360e41075d691f01d583",
        5,
    )
    assert ref_key in db.store.defi_mints
    ref_row = db.store.defi_mints[ref_key]
    assert ref_row["recipient"] == "0x9b391c655e847033ee163a95d441b975ed23c553"
    assert ref_row["amount_raw"] / Decimal(10**6) == Decimal("96.825099")

    prev_calls = len(rpc.calls)
    stats2 = await checker.scan_event_by_id(ev["id"])
    assert len(rpc.calls) == prev_calls
    assert stats2["mint_events"] == stats1["mint_events"]
    assert stats2["unique_participants"] == stats1["unique_participants"]

    dup_inserted = await db.insert_defi_mints_batch(
        ev["id"], [decode_mint_log(rpc._logs[0])]
    )
    assert dup_inserted == 0

    vault = await db.get_defi_vault(ev["id"])
    for lang, expected_disclaimer in (
        ("en", "On-chain estimate, not Binance's official number"),
        ("bn", "অন-চেইন অনুমান, বাইন্যান্সের অফিসিয়াল সংখ্যা নয়"),
    ):
        det = await db.get_event_detail(ev["id"], lang)
        rendered = render_event_detail(ev, det, lang, vault=vault, onchain_stats=stats2)
        assert expected_disclaimer in rendered
        assert "2,976" in rendered


# ------------------------------------------------------------------
# ACCEPTANCE TEST 7: Leaderboard Update -> Detail Updates + ONE Notification
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acceptance_07_leaderboard_change_notifies_once_per_hash() -> None:
    db = InMemoryDatabase()
    bot = FakeBot()
    for uid, lang in ((3001, "en"), (3002, "bn")):
        await db.upsert_user(uid, f"u{uid}")
        await db.set_user_language(uid, lang)

    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)
    cand = parse_announcement_to_candidate(
        "spot-s16-lb",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    lb_checker = LeaderboardChecker(http_client=None, db=db, notifier=notifier)

    snap_v1 = [
        {"rank": 1, "user_masked": "al***1", "volume": "$1,250,000", "reward": "4 BNB"},
        {"rank": 2, "user_masked": "bo***2", "volume": "$980,000", "reward": "3.2 BNB"},
    ]
    assert await lb_checker.process_snapshot(ev, snap_v1, total_participants=412) is True
    assert len(bot.sent_messages) == 2
    assert all(isinstance(m["reply_markup"], ReplyKeyboardMarkup) for m in bot.sent_messages)
    # Revised short card: NO Top 1 name, concise (<=7 lines with time clarity + link), short season name + official hyperlink
    assert all("al***1" not in m["text"] for m in bot.sent_messages)
    assert all(len(m["text"].splitlines()) <= 7 for m in bot.sent_messages)

    snap_count_before = len(db.store.leaderboard_snapshots)
    assert await lb_checker.process_snapshot(ev, snap_v1, total_participants=412) is False
    assert len(db.store.leaderboard_snapshots) == snap_count_before
    assert len(bot.sent_messages) == 2

    snap_v2 = [
        {"rank": 1, "user_masked": "ch***9", "volume": "$1,600,000", "reward": "4 BNB"},
        {"rank": 2, "user_masked": "al***1", "volume": "$1,250,000", "reward": "3.2 BNB"},
    ]
    assert (
        await lb_checker.process_snapshot(
            ev,
            snap_v2,
            total_participants=1430,
            after_1000_count=430,
            after_1000_total_volume=Decimal("200000"),
        )
        is True
    )
    assert len(bot.sent_messages) == 4

    latest = await db.get_latest_leaderboard(ev["id"])
    det = await db.get_event_detail(ev["id"], "en")
    rendered = render_event_detail(ev, det, "en", snapshot=latest)
    # Short Spot card hides Top-10 names and shows After Top 1,000 stats
    assert "ch***9" not in rendered
    assert "430 users" in rendered
    assert "$200,000" in rendered
    assert "~0.4 BNB" in rendered


# ------------------------------------------------------------------
# ACCEPTANCE TEST 8: Admin Hide/Unhide/Delete + Bengali-Only Edit & Field Lock
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acceptance_08_admin_hide_unhide_delete_and_bn_lock() -> None:
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")

    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)
    ctx = FakeContext(bot, {"db": db, "event_service": svc, "notifier": notifier})

    cand = parse_announcement_to_candidate(
        "spot-s16-adm",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    ev_id = ev["id"]

    # Open /admin -> All Events -> Running -> select event -> Hide
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "📋 All Events", ctx)
    r_list = await tap_button(OWNER_ID, "🟢 Running", ctx)
    ev_btn = extract_button_texts(r_list["reply_markup"])[0]
    await tap_button(OWNER_ID, ev_btn, ctx)
    await tap_button(OWNER_ID, "👁️ Hide", ctx)

    assert await db.list_visible_events_for_subcategory(1, "en", now_utc=NOW_REF) == []

    # Unhide -> visible again
    await tap_button(OWNER_ID, "👁️ Unhide", ctx)
    assert len(await db.list_visible_events_for_subcategory(1, "en", now_utc=NOW_REF)) == 1

    # Edit Bengali title ONLY -> English unchanged + locked against auto-checker overwrite!
    custom_bn_title = "স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬ (ভেরিফায়েড)"
    await tap_button(OWNER_ID, "✏️ Edit Details", ctx)
    await tap_button(OWNER_ID, "Title", ctx)
    await tap_button(OWNER_ID, "বাংলা (BN)", ctx)
    await tap_button(OWNER_ID, custom_bn_title, ctx)

    assert (await db.get_event_detail(ev_id, "bn"))["title"] == custom_bn_title
    assert (await db.get_event_detail(ev_id, "en"))["title"] == "Binance Spot Trading Tournament Season 16"

    cand_updated = parse_announcement_to_candidate(
        "spot-s16-adm",
        "Binance Spot Trading Tournament Season 16 — Updated",
        SEASON_16_ANNOUNCEMENT,
    )
    _, act = await svc.ingest_candidate(cand_updated, now_utc=NOW_REF, notify=False)
    assert act == "updated"
    assert (await db.get_event_detail(ev_id, "bn"))["title"] == custom_bn_title  # LOCKED!
    assert (await db.get_event_detail(ev_id, "en"))["title"] == "Binance Spot Trading Tournament Season 16 — Updated"

    # Delete via confirmation screen (✅ Yes)
    await tap_button(OWNER_ID, "🗑️ Delete", ctx)
    await tap_button(OWNER_ID, "✅ Yes", ctx)
    assert await db.list_visible_events_for_subcategory(1, "en", now_utc=NOW_REF) == []
    assert (await db.get_event(ev_id))["status"] == "deleted"
    assert any(a["action"] == "delete_event" for a in db.store.audit_log)


# ------------------------------------------------------------------
# ACCEPTANCE TEST 9: Appoint Admin by @username & Numeric ID + Role Enforcement
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acceptance_09_appoint_admins_and_permissions() -> None:
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")

    await db.upsert_user(5001, "mod_alice")
    await db.set_user_language(5001, "en")

    bot = FakeBot()
    svc = EventService(db=db, notifier=None)
    ctx = FakeContext(bot, {"db": db, "event_service": svc})

    # 1. Appoint by @username
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "👥 Manage Admins", ctx)
    await tap_button(OWNER_ID, "➕ Add Admin", ctx)
    r_conf = await tap_button(OWNER_ID, "@mod_alice", ctx)
    assert "5001" in r_conf["text"]
    await tap_button(OWNER_ID, "✅ Yes", ctx)
    assert await db.is_admin(5001)
    assert not await db.is_owner(5001)
    assert any(
        m["chat_id"] == 5001 and "You are now an admin of this bot." in m["text"]
        for m in bot.sent_messages
    )

    # 2. Appoint user who hasn't started by @username -> helpful message, then numeric ID
    await tap_button(OWNER_ID, "➕ Add Admin", ctx)
    r_miss = await tap_button(OWNER_ID, "@never_started", ctx)
    assert "has not started the bot yet" in r_miss["text"]
    await tap_button(OWNER_ID, "5002", ctx)
    await tap_button(OWNER_ID, "✅ Yes", ctx)
    assert await db.is_admin(5002)

    # 3. Appointed admin CAN hide an event, CANNOT manage/appoint admins!
    cand = parse_announcement_to_candidate(
        "spot-perm-test",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    u_adm = FakeUpdate(5001, text="/admin")
    await admin_handlers.admin_command(u_adm, ctx)
    adm_menu_btns = extract_button_texts(u_adm.effective_message.replies[0]["reply_markup"])
    assert "👥 Manage Admins" not in adm_menu_btns

    await tap_button(5001, "📋 All Events", ctx)
    r_l = await tap_button(5001, "🟢 Running", ctx)
    await tap_button(5001, extract_button_texts(r_l["reply_markup"])[0], ctx)
    await tap_button(5001, "👁️ Hide", ctx)
    assert (await db.get_event(ev["id"]))["is_hidden"] is True

    with pytest.raises(PermissionError, match="Only the owner can do that."):
        await db.add_admin(5001, 9999, "hacker")

    # 4. Regular non-admin sending /admin -> gets Main Menu silently
    await db.upsert_user(7777, "regular_user")
    await db.set_user_language(7777, "en")
    u_reg = FakeUpdate(7777, text="/admin")
    await admin_handlers.admin_command(u_reg, ctx)
    reply_txt = u_reg.effective_message.replies[0]["text"]
    assert "Binance Events Tracker" in reply_txt
    assert "Admin Panel" not in reply_txt


# ------------------------------------------------------------------
# ACCEPTANCE TEST 10: Complete 13-Step Manual Add Wizard (Reply Keyboard) -> Notify & Open
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acceptance_10_manual_add_wizard_publishes_and_notifies() -> None:
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(6001, "subscriber_bn")
    await db.set_user_language(6001, "bn")

    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)
    ctx = FakeContext(bot, {"db": db, "event_service": svc, "notifier": notifier})

    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "➕ Add Event Manually", ctx)
    await tap_button(OWNER_ID, "Binance Internal", ctx)
    await tap_button(OWNER_ID, "Spot Trading Tournament", ctx)
    await tap_button(OWNER_ID, "Spot Trading Tournament", ctx)
    await tap_button(OWNER_ID, "টেস্ট স্পট টুর্নামেন্ট", ctx)
    await tap_button(OWNER_ID, "Test Spot Tournament", ctx)

    # Bad date rejected, valid date accepted
    r_bad_dt = await tap_button(OWNER_ID, "bad-date", ctx)
    assert "Invalid date format" in r_bad_dt["text"]
    await tap_button(OWNER_ID, "2026-12-10 10:00 UTC", ctx)
    await tap_button(OWNER_ID, "2026-12-25 10:00 UTC", ctx)
    await tap_button(OWNER_ID, "100 BNB", ctx)
    await tap_button(
        OWNER_ID,
        "pairs: BTC/USDT, ETH/USDT\nmin_volume: 500 USD\nranks:\n1st | 40 BNB\n2nd-10th | 60 BNB",
        ctx,
    )
    await tap_button(OWNER_ID, "১. Join Now ক্লিক করুন", ctx)
    await tap_button(OWNER_ID, "1. Click Join Now", ctx)

    # Non-Binance URL rejected, official URL accepted
    r_bad_url = await tap_button(OWNER_ID, "https://evil.example.com/fake", ctx)
    assert "Invalid link" in r_bad_url["text"]
    await tap_button(
        OWNER_ID,
        "https://www.binance.com/en/support/announcement/detail/test-manual-spot",
        ctx,
    )
    # Publish via confirmation button (✅ Yes)
    await tap_button(OWNER_ID, "✅ Yes", ctx)

    # Subscriber received notification in BN and can open the event via Reply Keyboard menu!
    assert len(bot.sent_messages) == 2
    bn_msg = next(m for m in bot.sent_messages if m["chat_id"] == 6001)
    assert "টেস্ট স্পট টুর্নামেন্ট" in bn_msg["text"]
    assert isinstance(bn_msg["reply_markup"], ReplyKeyboardMarkup)

    await start_handlers.menu_command(FakeUpdate(6001, text="/menu"), ctx)
    await tap_button(6001, "🏦 বাইন্যান্স ইন্টারনাল", ctx)
    r_sub = await tap_button(6001, "📌 স্পট ট্রেডিং টুর্নামেন্ট", ctx)
    ev_btn = extract_button_texts(r_sub["reply_markup"])[0]
    r_det = await tap_button(6001, ev_btn, ctx)
    assert "টেস্ট স্পট টুর্নামেন্ট" in r_det["text"]
    assert "100 BNB" in r_det["text"]


# ------------------------------------------------------------------
# ACCEPTANCE TEST 11: Restart Persistence — No Loss, No Dup Notify, No Rescan from 0
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acceptance_11_restart_resumes_from_db_without_dups_or_rescan() -> None:
    persisted_store = InMemoryStore()

    db1 = InMemoryDatabase(store=persisted_store)
    bot1 = FakeBot()
    await db1.upsert_user(8001, "user1")
    await db1.set_user_language(8001, "en")
    notifier1 = NotificationService(db=db1, bot=bot1)
    svc1 = EventService(db=db1, notifier=notifier1)

    cand = parse_announcement_to_candidate(
        "spot-restart-test",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    ev1, act1 = await svc1.ingest_candidate(cand, now_utc=NOW_REF, notify=True)
    assert act1 == "created"
    assert len(bot1.sent_messages) == 1

    defi_cand = EventCandidate(
        source="binance_web3_defi",
        source_event_id="nfxcf-restart",
        event_type="defi",
        start_at=datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        end_at=datetime(2027, 1, 29, 23, 59, tzinfo=timezone.utc),
        prize_pool_text="50,000 BNB",
        official_url="https://web3.binance.com/en/earn/nfxcf",
        detail_en={
            "title": "Plume nFXCF",
            "short_title": "nFXCF",
            "how_to_join": "Subscribe 100 USDC",
            "extra_json": {
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "lock_period": "60 days",
            },
        },
        defi_vault={
            "chain_id": 1,
            "receipt_token": "0x066d10e240999aea6798b2e2ca0bdac2923cbdff",
            "receipt_decimals": 6,
            "deposit_token": "USDC",
            "min_deposit": Decimal("100"),
            "start_block": 26531542,
            "last_scanned_block": 0,
            "prize_pool_usd": Decimal("50000"),
            "share_rule": "equal",
        },
    )
    defi_ev, _ = await svc1.ingest_candidate(defi_cand, now_utc=NOW_REF, notify=False)
    rpc1 = FakeNfxcfRpcPool()
    await OnChainChecker(rpc_pool=rpc1, db=db1).scan_event_by_id(defi_ev["id"])

    # --- Worker Boot #2 ---
    db2 = InMemoryDatabase(store=persisted_store)
    bot2 = FakeBot()
    notifier2 = NotificationService(db=db2, bot=bot2)
    svc2 = EventService(db=db2, notifier=notifier2)

    _, act2 = await svc2.ingest_candidate(cand, now_utc=NOW_REF, notify=True)
    assert act2 == "unchanged"
    assert len(bot2.sent_messages) == 0

    assert await notifier2.notify_new_event(ev1) == (0, 0)
    assert len(bot2.sent_messages) == 0

    rpc2 = FakeNfxcfRpcPool()
    rpc2.latest_block = 26598512
    await OnChainChecker(rpc_pool=rpc2, db=db2).scan_event_by_id(defi_ev["id"])
    assert rpc2.calls == [(26598341, 26598500)]


# ------------------------------------------------------------------
# ACCEPTANCE TEST 12: Broadcast with Blocked User (403) + Rate-Limit Retry (429)
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_acceptance_12_broadcast_handles_blocked_user_and_429_without_crash() -> None:
    db = InMemoryDatabase()
    for uid, lang in ((9001, "en"), (9002, "bn"), (9003, "en")):
        await db.upsert_user(uid, f"user_{uid}")
        await db.set_user_language(uid, lang)

    bot = FakeBot(blocked_user_ids={9002}, retry_once_user_ids={9003})
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)

    cand = parse_announcement_to_candidate(
        "spot-broadcast-test",
        "Binance Spot Trading Tournament Season 16",
        SEASON_16_ANNOUNCEMENT,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=True)

    delivered_to = {m["chat_id"] for m in bot.sent_messages}
    assert delivered_to == {9001, 9003}
    blocked_user = await db.get_user(9002)
    assert blocked_user["is_blocked"] is True
    assert blocked_user["notifications_on"] is False

    log_row = db.store.notifications_log[-1]
    assert log_row["event_id"] == ev["id"]
    assert log_row["sent_count"] == 2
    assert log_row["failed_count"] == 1


# ------------------------------------------------------------------
# Additional Coverage: Remaining Templates, 7-Day Ended Cutoff, Lifecycle, App Wiring
# ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_all_remaining_templates_and_7day_ended_rule() -> None:
    from bot.main import build_application

    db = InMemoryDatabase()
    svc = EventService(db=db, notifier=None)

    team_cand = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-team-1",
        event_type="spot_tournament",
        start_at=NOW_REF - timedelta(days=1),
        end_at=NOW_REF + timedelta(days=5),
        prize_pool_text="650,000 USDC",
        prize_pool_amount=Decimal("650000"),
        prize_token="USDC",
        official_url="https://www.binance.com/en/support/announcement/detail/spot-team-1",
        detail_en={
            "title": "Binance Team Trading Tournament",
            "short_title": "Team Tournament",
            "how_to_join": "1. Join a team.\n2. Trade Spot/Futures.",
            "extra_json": {
                "variant": "team",
                "pairs": ["BTC/USDC", "ETH/USDC"],
                "min_volume": "500 USD",
                "team_split": "Leader 15%, Top 20 members 30%, rest 55% proportionally (cap $500)",
                "volume_multipliers": "Spot/bStocks x10, Futures/TradFi x1",
            },
        },
    )
    team_ev, act = await svc.ingest_candidate(team_cand, now_utc=NOW_REF, notify=False)
    assert act == "created"
    team_det = await db.get_event_detail(team_ev["id"], "en")
    assert "Leader 15%" in team_det["extra_json"]["team_split"]
    team_text = render_event_detail(team_ev, team_det, "en")
    assert "650,000 USDC" in team_text
    assert "BTC/USDC · ETH/USDC" in team_text
    assert "👥 After Top 1,000: not published yet" in team_text

    ap_cand = EventCandidate(
        source="binance_alpha",
        source_event_id="alpha-cys-1",
        event_type="alpha_points",
        start_at=NOW_REF - timedelta(hours=1),
        end_at=NOW_REF + timedelta(hours=20),
        prize_pool_text="60 CYS",
        prize_pool_amount=Decimal("60"),
        prize_token="CYS",
        official_url="https://www.binance.com/en/support/announcement/detail/alpha-cys-1",
        detail_en={
            "title": "CYS Alpha Points Airdrop",
            "short_title": "CYS Airdrop",
            "how_to_join": "1. Open Alpha Events.\n2. Claim within 24h.",
            "extra_json": {
                "token": "CYS",
                "event_kind": "Airdrop",
                "threshold": 245,
                "current_threshold": 240,
                "cost_points": 15,
                "allocation": "60 CYS",
                "confirm_window": "24 hours",
                "threshold_drop_rule": "-5 points every 5 minutes",
            },
        },
    )
    ap_ev, act = await svc.ingest_candidate(ap_cand, now_utc=NOW_REF, notify=False)
    assert act == "created"
    ap_text = render_event_detail(ap_ev, await db.get_event_detail(ap_ev["id"], "en"), "en")
    assert "Alpha Points Airdrop — CYS" in ap_text
    assert "240+ points" in ap_text

    booster_cand = EventCandidate(
        source="binance_web3_booster",
        source_event_id="booster-proj-1",
        event_type="booster",
        start_at=NOW_REF - timedelta(days=1),
        end_at=NOW_REF + timedelta(days=14),
        prize_pool_text="500,000 PROJ",
        prize_pool_amount=Decimal("500000"),
        prize_token="PROJ",
        official_url="https://web3.binance.com/en/booster/proj-1",
        detail_en={
            "title": "Project X Booster Campaign",
            "short_title": "Project X Booster",
            "how_to_join": "1. Open Wallet > Discover > Booster.\n2. Complete quests.",
            "extra_json": {
                "project": "Project X",
                "token": "PROJ",
                "stages": "Week 1 of 4",
                "alpha_threshold": "61 Alpha Points (checked, not spent)",
                "quests": [{"action": "Swap $50 on BSC", "verification": "On-chain"}],
                "vesting": "Locked until project unlock",
                "unlock_date": None,
            },
        },
    )
    b_ev, act = await svc.ingest_candidate(booster_cand, now_utc=NOW_REF, notify=False)
    assert act == "created"
    b_text = render_event_detail(b_ev, await db.get_event_detail(b_ev["id"], "en"), "en")
    assert "Booster Campaign — Project X Booster Campaign" in b_text
    assert "Swap $50 on BSC" in b_text
    assert "Personal progress in Binance Wallet only" in b_text

    defi_novault = EventCandidate(
        source="binance_web3_defi",
        source_event_id="defi-no-vault",
        event_type="defi",
        start_at=NOW_REF - timedelta(days=1),
        end_at=NOW_REF + timedelta(days=10),
        prize_pool_text="100,000 USDC",
        official_url="https://web3.binance.com/en/earn/concrete",
        detail_en={
            "title": "Concrete USDT Vault",
            "short_title": "Concrete USDT",
            "how_to_join": "Subscribe >= 100 USDT",
            "extra_json": {
                "deposit_token": "USDT",
                "min_deposit": "100 USDT",
                "lock_period": "7-day redemption",
            },
        },
    )
    d_ev, act = await svc.ingest_candidate(defi_novault, now_utc=NOW_REF, notify=False)
    assert act == "created"
    d_text = render_event_detail(d_ev, await db.get_event_detail(d_ev["id"], "en"), "en")
    assert "Concrete USDT" in d_text
    assert "Principal is NOT protected" in d_text
    assert "Not published" not in d_text

    old_ended = EventCandidate(
        source="binance_web3_defi",
        source_event_id="defi-old-ended",
        event_type="defi",
        start_at=NOW_REF - timedelta(days=35),
        end_at=NOW_REF - timedelta(days=21),
        prize_pool_text="50,000 USDC",
        official_url="https://web3.binance.com/en/earn/old",
        detail_en={
            "title": "Old Ended Vault",
            "short_title": "Old Vault",
            "how_to_join": "Ended",
            "extra_json": {
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "lock_period": "30 days",
            },
        },
    )
    old_ev, _ = await svc.ingest_candidate(old_ended, now_utc=NOW_REF, allow_ended=True, notify=False)
    visible_defi = await db.list_visible_events_for_subcategory(2, "en", now_utc=NOW_REF)
    assert all(e["id"] != old_ev["id"] for e, _ in visible_defi)

    await db.upsert_user(9991, "lifecycle_user")
    await db.set_user_language(9991, "en")
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    await notifier.process_lifecycle_notifications(now_utc=NOW_REF)
    assert len([m for m in bot.sent_messages if "Claim is LIVE now" in m["text"]]) == 1
    await notifier.process_lifecycle_notifications(now_utc=NOW_REF)
    assert len([m for m in bot.sent_messages if "Claim is LIVE now" in m["text"]]) == 1

    await notifier.process_lifecycle_notifications(now_utc=NOW_REF + timedelta(hours=25))
    assert (await db.get_event(ap_ev["id"]))["status"] == "ended"
    assert len([m for m in bot.sent_messages if "Has Ended" in m["text"]]) == 1

    cfg = Settings(
        bot_token="123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
        owner_telegram_id=OWNER_ID,
        database_url="postgres://postgres:secret@db.abc.supabase.co:5432/postgres?sslmode=require",
    )
    app = build_application(cfg)
    assert app is not None
