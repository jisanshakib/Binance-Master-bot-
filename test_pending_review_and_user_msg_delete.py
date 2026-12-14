"""Verification suite for v1.18.0:
Pending Review — Categorized Admin Queue + Delete User Navigation/Input Messages & Protected Notifications.

Covers all 12 locked specification test cases:
1. Each of the 6 flagging causes sets needs_review + specific review_reason naming all failures.
2. Pending Review button count & per-category counts match DB; 0-count categories still render.
3. Review card shows reason + hyperlink (no raw URL); BN and EN; legacy backfill reason handled.
4. Complete & Publish blocked while checklist fails; succeeds once fixed, notifies users, leaves queue.
5. Hide/Delete from review remove it from queue; deleted events stay tombstoned and never re-detect.
6. Admin notification sent once on first flagging, not on unchanged re-checks; material reason change re-notifies once; public users get nothing.
7. Non-admin typing the button text gets Main Menu, no data.
8. Hidden category: pending still visible to admins; publish sends no public notification while hidden (suppressed logged).
9. Button press -> user message deleted, bot screen replaced, no leftover copies after 5 rapid navigations.
10. Notification message sent (new-event/leaderboard/pending-review), then user navigates 5 times -> notification untouched.
11. Delete failure (>=48h / API error) -> navigation still works, logged at INFO, no crash/error shown to user.
12. Calculator: invalid volume kept for correction; valid typed volume deleted after result screen shows; result screen replaced on next navigation; SINGLE_SCREEN_ENABLED=false disables both.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.cache import BotCache
from bot.config import BOT_VERSION, Settings
from bot.handlers import admin as admin_handlers
from bot.handlers import start as start_handlers
from bot.health import HealthState
from bot.i18n import t
from bot.security import RateLimiter
from bot.services.events import (
    EventCandidate,
    EventService,
    LEGACY_REVIEW_REASON_BN,
    LEGACY_REVIEW_REASON_EN,
    format_review_reason,
)
from bot.services.notify import NotificationService
from bot.ui import is_protected_notification_message, show_screen
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
NOW_REF = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
OWNER_ID = 99001
ADMIN_ID = 99002
PUBLIC_ID = 50001
FAKE_TOKEN = "123456789:AAFakeSecretTelegramToken_9876543210"
FAKE_DB_URL = (
    "postgresql://postgres.projref:pw@aws-0-ap-southeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
)


def _cand(
    source_event_id: str,
    *,
    event_type: str = "spot_tournament",
    title: str = "Test Event",
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    prize_pool_text: str = "400 BNB",
    prize_pool_amount: Decimal | None = Decimal("400"),
    prize_token: str | None = "BNB",
    official_url: str = "https://www.binance.com/en/support/announcement/detail/test-1",
    rank_table: list[dict[str, Any]] | None = None,
    extra_json: dict[str, Any] | None = None,
) -> EventCandidate:
    return EventCandidate(
        source="binance_announcement",
        source_event_id=source_event_id,
        event_type=event_type,
        start_at=start_at,
        end_at=end_at,
        prize_pool_text=prize_pool_text,
        prize_pool_amount=prize_pool_amount,
        prize_token=prize_token,
        official_url=official_url,
        detail_en={
            "title": title,
            "short_title": title[:26],
            "how_to_join": "Join and participate.",
            "reward_text": prize_pool_text,
            "rank_table_json": rank_table if rank_table is not None else [],
            "extra_json": dict(extra_json or {}),
        },
        detail_bn={
            "title": f"বাংলা {title}",
            "short_title": f"বাংলা {title[:18]}",
            "how_to_join": "জয়েন করে অংশগ্রহণ করুন।",
            "reward_text": prize_pool_text,
            "rank_table_json": rank_table if rank_table is not None else [],
            "extra_json": dict(extra_json or {}),
        },
    )


# ---------------------------------------------------------------------------
# Test 1: All 6 flagging causes set needs_review + specific review_reason
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_1_all_six_flagging_causes_set_needs_review_and_specific_reason() -> None:
    db = InMemoryDatabase()
    svc = EventService(db=db)
    s_ok = NOW_REF - timedelta(hours=1)
    e_ok = NOW_REF + timedelta(days=5)

    # Cause 1: Rank-table sum mismatch
    ev1, act1 = await svc.ingest_candidate(
        _cand(
            "c1-rank-sum",
            event_type="spot_tournament",
            title="Spot Rank Mismatch",
            start_at=s_ok,
            end_at=e_ok,
            official_url="https://www.binance.com/en/support/announcement/detail/c1",
            rank_table=[{"rank_range": "1st", "reward": "100 BNB", "amount": "100", "token": "BNB"}],
            extra_json={"pairs": ["BNB/USDT"], "min_volume": "500 USD"},
        ),
        now_utc=NOW_REF,
    )
    assert act1 == "needs_review" and ev1 is not None and ev1["needs_review"] is True
    assert "reconcile" in (ev1["review_reason"] or "").lower()

    # Cause 2 & 3: Half-parsed RWA DeFi announcement missing dates, deposit_token, min_deposit, lock rules
    ev2, act2 = await svc.ingest_candidate(
        _cand(
            "c2-defi-missing",
            event_type="defi",
            title="RWA Earn DeFi Half Parsed",
            start_at=None,
            end_at=None,
            prize_pool_text="50,000 USDC",
            prize_pool_amount=Decimal("50000"),
            prize_token="USDC",
            official_url="https://web3.binance.com/en/earn/c2",
            extra_json={"dates_missing": True},
        ),
        now_utc=NOW_REF,
    )
    assert act2 == "needs_review" and ev2 is not None
    r2 = (ev2["review_reason"] or "").lower()
    assert "start and end timestamps" in r2
    assert "deposit_token" in r2
    assert "min_deposit" in r2
    assert "lock/redemption" in r2

    # Cause 4: start >= end
    ev4, act4 = await svc.ingest_candidate(
        _cand(
            "c4-bad-dates",
            event_type="booster",
            title="Booster Bad Dates",
            start_at=e_ok,
            end_at=s_ok,
            prize_pool_text="10,000 XYZ",
            prize_pool_amount=Decimal("10000"),
            prize_token="XYZ",
            official_url="https://web3.binance.com/en/booster/c4",
            extra_json={"quests": [{"action": "Swap $10", "verification": "Wallet"}]},
        ),
        now_utc=NOW_REF,
    )
    assert act4 == "needs_review" and ev4 is not None
    assert "strictly before" in (ev4["review_reason"] or "").lower()

    # Cause 5: Invalid official Binance link
    ev5, act5 = await svc.ingest_candidate(
        _cand(
            "c5-bad-link",
            event_type="booster",
            title="Booster Bad Link",
            start_at=s_ok,
            end_at=e_ok,
            prize_pool_text="10,000 XYZ",
            prize_pool_amount=Decimal("10000"),
            prize_token="XYZ",
            official_url="https://evil-phishing.example.com/promo",
            extra_json={"quests": [{"action": "Swap $10", "verification": "Wallet"}]},
        ),
        now_utc=NOW_REF,
    )
    assert act5 == "needs_review" and ev5 is not None
    assert "official binance link" in (ev5["review_reason"] or "").lower()

    # Cause 6: Type-specific required fields missing across Spot, Alpha Trading, Alpha Points, Booster
    ev6_spot, _ = await svc.ingest_candidate(
        _cand(
            "c6-spot",
            event_type="spot_tournament",
            start_at=s_ok,
            end_at=e_ok,
            official_url="https://www.binance.com/en/support/announcement/detail/c6-spot",
            rank_table=[{"rank_range": "1st", "reward": "400 BNB", "amount": "400", "token": "BNB"}],
            extra_json={},  # missing pairs & min_volume
        ),
        now_utc=NOW_REF,
    )
    assert "trading pairs" in (ev6_spot["review_reason"] or "").lower()
    assert "minimum volume" in (ev6_spot["review_reason"] or "").lower()

    ev6_at, _ = await svc.ingest_candidate(
        _cand(
            "c6-at",
            event_type="alpha_trading",
            start_at=s_ok,
            end_at=e_ok,
            official_url="https://www.binance.com/en/support/announcement/detail/c6-at",
            extra_json={},  # missing rounds, pool_per_round, per_winner
        ),
        now_utc=NOW_REF,
    )
    r_at = (ev6_at["review_reason"] or "").lower()
    assert "rounds" in r_at and "pool_per_round" in r_at and "per_winner" in r_at

    ev6_ap, _ = await svc.ingest_candidate(
        _cand(
            "c6-ap",
            event_type="alpha_points",
            start_at=s_ok,
            end_at=e_ok,
            official_url="https://www.binance.com/en/support/announcement/detail/c6-ap",
            extra_json={},  # missing threshold & cost_points
        ),
        now_utc=NOW_REF,
    )
    r_ap = (ev6_ap["review_reason"] or "").lower()
    assert "threshold" in r_ap and "cost in points" in r_ap

    ev6_b, _ = await svc.ingest_candidate(
        _cand(
            "c6-booster",
            event_type="booster",
            start_at=s_ok,
            end_at=e_ok,
            official_url="https://web3.binance.com/en/booster/c6-b",
            extra_json={"quests": []},  # missing quest
        ),
        now_utc=NOW_REF,
    )
    assert "at least 1 quest" in (ev6_b["review_reason"] or "").lower()

    # Legacy backfill reason formatting in EN & BN
    assert format_review_reason(None, "en") == LEGACY_REVIEW_REASON_EN
    assert format_review_reason("", "bn") == LEGACY_REVIEW_REASON_BN
    assert format_review_reason(LEGACY_REVIEW_REASON_EN, "bn") == LEGACY_REVIEW_REASON_BN


# ---------------------------------------------------------------------------
# Tests 2, 3, 4, 5: Categorized Queue UI, Review Card (BN+EN), Complete & Publish, Hide & Delete Tombstone
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_2_3_4_5_categorized_queue_review_card_complete_publish_hide_and_delete_tombstone() -> None:
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(PUBLIC_ID, "pub_user")
    await db.set_user_language(PUBLIC_ID, "en")

    notifier = NotificationService(db=db, bot=bot, cache=cache, owner_telegram_id=OWNER_ID)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    s_ok = NOW_REF - timedelta(hours=1)
    e_ok = NOW_REF + timedelta(days=5)

    # Seed 2 pending events in Web3 (sharing a title to test disambiguation!) and 1 in Internal; 0 in Alpha
    ev_spot, _ = await svc.ingest_candidate(
        _cand(
            "rev-spot-1",
            event_type="spot_tournament",
            title="Spot Missing Pairs",
            start_at=s_ok,
            end_at=e_ok,
            official_url="https://www.binance.com/en/support/announcement/detail/rev-spot-1",
            rank_table=[{"rank_range": "1st", "reward": "400 BNB", "amount": "400", "token": "BNB"}],
            extra_json={"min_volume": "500 USD"},  # missing pairs only!
        ),
        now_utc=NOW_REF,
    )
    ev_defi1, _ = await svc.ingest_candidate(
        _cand(
            "rev-defi-1",
            event_type="defi",
            title="RWA Yield Vault",
            start_at=s_ok,
            end_at=e_ok,
            prize_pool_text="50,000 USDC",
            prize_pool_amount=Decimal("50000"),
            prize_token="USDC",
            official_url="https://web3.binance.com/en/earn/rev-defi-1",
            extra_json={},  # missing deposit_token, min_deposit, lock_period
        ),
        now_utc=NOW_REF,
    )
    ev_defi2, _ = await svc.ingest_candidate(
        _cand(
            "rev-defi-2",
            event_type="defi",
            title="RWA Yield Vault",  # duplicate title!
            start_at=s_ok,
            end_at=e_ok + timedelta(days=2),
            prize_pool_text="20,000 USDC",
            prize_pool_amount=Decimal("20000"),
            prize_token="USDC",
            official_url="https://web3.binance.com/en/earn/rev-defi-2",
            extra_json={},
        ),
        now_utc=NOW_REF,
    )
    assert ev_spot and ev_defi1 and ev_defi2

    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "event_service": svc,
            "notifier": notifier,
            "rate_limiter": RateLimiter(max_actions=100, window_seconds=60.0),
        },
    )

    # Test 2: Admin Panel shows "⏳ Pending Review (3)" & tapping shows all 3 categories (including 0-count Alpha!)
    u_adm = FakeUpdate(OWNER_ID, username="owner", text="/admin")
    await admin_handlers.admin_command(u_adm, ctx)
    home_btns = extract_button_texts(u_adm.effective_message.replies[-1]["reply_markup"])
    assert "⏳ Pending Review (3)" in home_btns

    r_cats = await tap_button(OWNER_ID, "⏳ Pending Review (3)", ctx, username="owner")
    cat_btns = extract_button_texts(r_cats["reply_markup"])
    assert "🏦 Binance Internal (1)" in cat_btns
    assert "🌐 Binance Web3 (2)" in cat_btns
    assert "⭐ Binance Alpha (0)" in cat_btns
    assert "⬅️ Back" in cat_btns

    # Verify duplicate titles in Web3 are disambiguated
    r_w3 = await tap_button(OWNER_ID, "🌐 Binance Web3 (2)", ctx, username="owner")
    w3_btns = extract_button_texts(r_w3["reply_markup"])
    ev_w3_btns = [b for b in w3_btns if b.startswith("⚠️")]
    assert len(ev_w3_btns) == 2 and len(set(ev_w3_btns)) == 2

    # Test 3: Review card shows reason + HTML hyperlink (NO raw URL in visible text!), EN + BN
    r_card_en = await tap_button(OWNER_ID, ev_w3_btns[0], ctx, username="owner")
    card_en = r_card_en["text"]
    assert "⚠️" in card_en
    assert "Category:" in card_en and "Type:" in card_en and "Reason:" in card_en
    assert "deposit_token" in card_en
    assert '<a href="https://web3.binance.com/en/earn/' in card_en
    # No raw visible URL outside href="..."
    visible_no_href = re.sub(r'href="[^"]+"', "", card_en)
    assert "https://web3.binance.com" not in visible_no_href
    card_btns_en = extract_button_texts(r_card_en["reply_markup"])
    assert card_btns_en == ["✏️ Complete info & Publish", "👁️ Hide", "🗑️ Delete", "⬅️ Back"]

    # Check BN review card as well
    await db.set_user_language(OWNER_ID, "bn")
    await admin_handlers._show_pending_review_card(
        FakeUpdate(OWNER_ID, username="owner", text="bn-card"),
        ctx,
        str(ev_defi1["id"]),
        category_key="binance_web3",
    )
    sess_bn = await db.get_user_session(OWNER_ID)
    assert sess_bn is not None
    bn_btns = [b for row in sess_bn["keyboard_rows"] for b in row]
    assert "✏️ তথ্য সম্পূর্ণ ও পাবলিশ" in bn_btns and "👁️ লুকান" in bn_btns and "🗑️ ডিলিট" in bn_btns
    await db.set_user_language(OWNER_ID, "en")
    await admin_handlers._show_pending_review_card(
        FakeUpdate(OWNER_ID, username="owner", text="en-card"),
        ctx,
        str(ev_defi1["id"]),
        category_key="binance_web3",
    )

    # Test 5A: Hide from review removes event from queue
    r_after_hide = await tap_button(OWNER_ID, "👁️ Hide", ctx, username="owner")
    assert "hidden" in r_after_hide["text"].lower()
    # Now only 1 Web3 pending event remains
    counts_after_hide = await db.count_pending_review_by_category()
    assert counts_after_hide["binance_web3"] == 1

    # Test 5B: Delete from review removes event from queue AND tombstones it so checkers never re-detect!
    w3_btns2 = extract_button_texts(r_after_hide["reply_markup"])
    rem_w3_btn = next(b for b in w3_btns2 if b.startswith("⚠️"))
    await tap_button(OWNER_ID, rem_w3_btn, ctx, username="owner")
    r_del_ask = await tap_button(OWNER_ID, "🗑️ Delete", ctx, username="owner")
    yes_del = t("en", "btn_yes_delete")
    r_del_done = await tap_button(OWNER_ID, yes_del, ctx, username="owner")
    assert "deleted" in r_del_done["text"].lower()
    assert (await db.count_pending_review_by_category())["binance_web3"] == 0

    # Verify deleted event is tombstoned and rejected by ingest_candidate (never re-detected!)
    deleted_src_id = (
        ev_defi1["source_event_id"]
        if (await db.get_event(ev_defi1["id"]))["status"] == "deleted"
        else ev_defi2["source_event_id"]
    )
    assert await db.is_event_tombstoned("binance_announcement", deleted_src_id) is True
    res_ev, res_act = await svc.ingest_candidate(
        _cand(
            deleted_src_id,
            event_type="defi",
            start_at=s_ok,
            end_at=e_ok,
            prize_pool_text="50,000 USDC",
            prize_pool_amount=Decimal("50000"),
            prize_token="USDC",
            official_url=f"https://web3.binance.com/en/earn/{deleted_src_id}",
            extra_json={"deposit_token": "USDC", "min_deposit": "10 USDC", "lock_period": "7 days"},
        ),
        now_utc=NOW_REF,
    )
    assert res_ev is None and res_act == "skipped_tombstoned"

    # Test 4: Complete & Publish BLOCKED while checklist fails; SUCCEEDS once fixed, notifies public user, leaves queue!
    await tap_button(OWNER_ID, "⬅️ Back", ctx, username="owner")  # back to categories
    await tap_button(OWNER_ID, "🏦 Binance Internal (1)", ctx, username="owner")
    sess_int = await db.get_user_session(OWNER_ID)
    assert sess_int is not None
    spot_btn = next(k for k in sess_int["button_map"] if k.startswith("⚠️"))
    await tap_button(OWNER_ID, spot_btn, ctx, username="owner")
    await tap_button(OWNER_ID, "✏️ Complete info & Publish", ctx, username="owner")

    bot.sent_messages.clear()
    # Try publishing while pairs are still missing -> MUST BE BLOCKED!
    r_blocked = await tap_button(OWNER_ID, "✅ Publish Now", ctx, username="owner")
    assert "Cannot publish yet" in r_blocked["text"]
    assert "trading pairs" in r_blocked["text"].lower()
    assert (await db.get_event(ev_spot["id"]))["needs_review"] is True
    assert not any(m["chat_id"] == PUBLIC_ID for m in bot.sent_messages)

    # Now fill in the missing Eligible Pairs via guided Complete flow and publish!
    await tap_button(OWNER_ID, "✏️ Eligible Pairs", ctx, username="owner")
    r_fixed = await tap_button(OWNER_ID, "BNB/USDT, ETH/USDT", ctx, username="owner")
    assert "Pre-publish checklist passed" in r_fixed["text"]

    r_pub = await tap_button(OWNER_ID, "✅ Publish Now", ctx, username="owner")
    assert "published" in r_pub["text"].lower()
    ev_after = await db.get_event(ev_spot["id"])
    assert ev_after is not None and ev_after["needs_review"] is False and ev_after["review_reason"] is None
    assert (await db.count_events_by_state())["review_events"] == 0
    assert any(m["chat_id"] == PUBLIC_ID for m in bot.sent_messages)

    # Admin Panel home still shows "⏳ Pending Review (0)" when N = 0
    u_zero = FakeUpdate(OWNER_ID, username="owner", text="/admin")
    await admin_handlers.admin_command(u_zero, ctx)
    assert "⏳ Pending Review (0)" in extract_button_texts(u_zero.effective_message.replies[-1]["reply_markup"])


# ---------------------------------------------------------------------------
# Tests 6, 7, 8: Admin Pending-Review Notification Dedupe, Non-Admin Auth Block, Hidden Category Publish
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_6_7_8_admin_notification_dedupe_non_admin_blocked_and_hidden_category() -> None:
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.add_admin(OWNER_ID, ADMIN_ID, "appointed_adm")
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(ADMIN_ID, "appointed_adm")
    await db.set_user_language(ADMIN_ID, "bn")
    await db.upsert_user(PUBLIC_ID, "regular_user")
    await db.set_user_language(PUBLIC_ID, "en")
    # Even if admin disabled public notifications, admin pending-review alert MUST still deliver!
    await db.set_user_notifications(ADMIN_ID, False)

    notifier = NotificationService(db=db, bot=bot, cache=cache, owner_telegram_id=OWNER_ID)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    s_ok = NOW_REF - timedelta(hours=1)
    e_ok = NOW_REF + timedelta(days=5)

    # Test 6: First flagging notifies owner (EN) + appointed admin (BN), NEVER public user!
    bad_cand = _cand(
        "notif-rev-1",
        event_type="alpha_points",
        title="Alpha Missing Cost",
        start_at=s_ok,
        end_at=e_ok,
        prize_pool_text="500 ABC",
        prize_pool_amount=Decimal("500"),
        prize_token="ABC",
        official_url="https://www.binance.com/en/support/announcement/detail/notif-rev-1",
        extra_json={"threshold": 240},  # missing cost_points
    )
    ev, act = await svc.ingest_candidate(bad_cand, now_utc=NOW_REF)
    assert act == "needs_review" and ev is not None

    owner_msgs = [m for m in bot.sent_messages if m["chat_id"] == OWNER_ID]
    admin_msgs = [m for m in bot.sent_messages if m["chat_id"] == ADMIN_ID]
    pub_msgs = [m for m in bot.sent_messages if m["chat_id"] == PUBLIC_ID]
    assert len(owner_msgs) == 1 and "New event pending review" in owner_msgs[0]["text"]
    assert len(admin_msgs) == 1 and "রিভিউয়ের জন্য নতুন ইভেন্ট" in admin_msgs[0]["text"]
    assert pub_msgs == []
    # Admin notification messages are protected from single-screen deletion!
    assert is_protected_notification_message(OWNER_ID, owner_msgs[0]["message_id"]) is True
    assert is_protected_notification_message(ADMIN_ID, admin_msgs[0]["message_id"]) is True

    # Unchanged re-check MUST NOT re-notify!
    bot.sent_messages.clear()
    await svc.ingest_candidate(bad_cand, now_utc=NOW_REF)
    assert bot.sent_messages == []

    # Materially changed reason ALLOWS one new admin notification!
    changed_cand = _cand(
        "notif-rev-1",
        event_type="alpha_points",
        title="Alpha Missing Both",
        start_at=s_ok,
        end_at=e_ok,
        prize_pool_text="500 ABC",
        prize_pool_amount=Decimal("500"),
        prize_token="ABC",
        official_url="https://www.binance.com/en/support/announcement/detail/notif-rev-1",
        extra_json={},  # now missing BOTH threshold AND cost_points
    )
    await svc.ingest_candidate(changed_cand, now_utc=NOW_REF)
    assert len([m for m in bot.sent_messages if m["chat_id"] == OWNER_ID]) == 1
    assert len([m for m in bot.sent_messages if m["chat_id"] == ADMIN_ID]) == 1
    assert [m for m in bot.sent_messages if m["chat_id"] == PUBLIC_ID] == []

    # Test 7: Non-admin typing the Pending Review button text gets Main Menu, ZERO admin data!
    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "event_service": svc,
            "notifier": notifier,
            "rate_limiter": RateLimiter(max_actions=100, window_seconds=60.0),
        },
    )
    for spoof_txt in ("⏳ Pending Review (1)", "⏳ রিভিউ বাকি (1)", "🔍 Review: Alpha Missing Cost"):
        u_pub = FakeUpdate(PUBLIC_ID, username="regular_user", text=spoof_txt)
        await start_handlers.dispatch_text_message(u_pub, ctx)
        txt = u_pub.effective_message.replies[-1]["text"]
        assert "Pending Review" not in txt and "Alpha Missing" not in txt
        sess_p = await db.get_user_session(PUBLIC_ID)
        assert sess_p is not None and sess_p["screen"] == "main_menu"

    # Test 8: Hidden category -> pending still visible to admins; publish sends NO public notification & logs suppressed!
    alpha_cat = await db.get_category_by_key("binance_alpha")
    assert alpha_cat is not None
    await db.set_category_visibility(int(alpha_cat["id"]), False)

    # Admin still sees the Alpha pending event
    assert (await db.count_pending_review_by_category())["binance_alpha"] == 1
    u_o = FakeUpdate(OWNER_ID, username="owner", text="/admin")
    await admin_handlers.admin_command(u_o, ctx)
    await tap_button(OWNER_ID, "⏳ Pending Review (1)", ctx, username="owner")
    r_al = await tap_button(OWNER_ID, "⭐ Binance Alpha (1)", ctx, username="owner")
    al_btn = next(b for b in extract_button_texts(r_al["reply_markup"]) if b.startswith("⚠️"))
    await tap_button(OWNER_ID, al_btn, ctx, username="owner")
    await tap_button(OWNER_ID, "✏️ Complete info & Publish", ctx, username="owner")
    await tap_button(OWNER_ID, "✏️ Threshold", ctx, username="owner")
    await tap_button(OWNER_ID, "240", ctx, username="owner")
    await tap_button(OWNER_ID, "✏️ Cost in Points", ctx, username="owner")
    await tap_button(OWNER_ID, "15", ctx, username="owner")

    bot.sent_messages.clear()
    r_pub_hid = await tap_button(OWNER_ID, "✅ Publish Now", ctx, username="owner")
    assert "published" in r_pub_hid["text"].lower()
    # Public user received ZERO notifications while category is hidden, and suppressed log recorded!
    assert [m for m in bot.sent_messages if m["chat_id"] == PUBLIC_ID] == []
    assert any(
        n.get("suppressed") is True
        and str(n.get("suppressed_reason") or "").startswith("category_hidden")
        for n in db.store.notifications_log
    )


# ---------------------------------------------------------------------------
# Tests 9, 10, 11, 12: User Message Deletion, Protected Notifications, 48h/API Failure, Calculator & Kill-Switch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_9_10_11_12_user_msg_delete_protected_notifs_48h_failure_calculator_and_kill_switch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="bot.ui")
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(PUBLIC_ID, "clean_user")
    await db.set_user_language(PUBLIC_ID, "en")

    notifier = NotificationService(db=db, bot=bot, cache=cache, owner_telegram_id=OWNER_ID)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    ev, _ = await svc.ingest_candidate(
        _cand(
            "calc-clean-1",
            event_type="spot_tournament",
            title="BNB Clean Spot",
            start_at=NOW_REF - timedelta(hours=2),
            end_at=NOW_REF + timedelta(days=4),
            official_url="https://www.binance.com/en/support/announcement/detail/calc-clean-1",
            rank_table=[
                {"rank_range": "1-1000", "reward": "320 BNB", "amount": "320", "token": "BNB"},
                {
                    "rank_range": "1001+",
                    "reward": "80 BNB",
                    "amount": "80",
                    "token": "BNB",
                    "note": "Proportional, capped at 0.5 BNB per user",
                },
            ],
            extra_json={
                "pairs": ["BNB/USDT"],
                "min_volume": "500 USD",
                "proportional_pool_amount": "80",
                "proportional_pool_token": "BNB",
                "proportional_cap_per_user": "0.5",
                "leaderboard_after_1000": {
                    "after_1000_count": 200,
                    "after_1000_total_volume": "100000",
                    "reward_per_1000_usd": "0.8",
                    "proportional_pool": "80",
                    "cap_per_user": "0.5",
                },
            },
        ),
        now_utc=NOW_REF,
        notify=True,
    )
    assert ev is not None
    await db.insert_leaderboard_snapshot(
        str(ev["id"]),
        "snap-calc-1",
        [{"rank": 1, "user_masked": "a***1", "volume": "5000", "reward": ""}],
        1200,
        Decimal("200000"),
    )

    # Test 10: Capture protected notification message ID sent to PUBLIC_ID
    notif_ids = {m["message_id"] for m in bot.sent_messages if m["chat_id"] == PUBLIC_ID}
    assert len(notif_ids) == 1
    notif_mid = next(iter(notif_ids))
    assert is_protected_notification_message(PUBLIC_ID, notif_mid) is True

    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "event_service": svc,
            "notifier": notifier,
            "rate_limiter": RateLimiter(max_actions=100, window_seconds=60.0),
        },
    )

    # Test 9: 5 rapid navigations -> EVERY user button message deleted & EVERY previous bot screen replaced!
    user_mids: list[int] = []
    bot_mids: list[int] = []

    u0 = FakeUpdate(PUBLIC_ID, username="clean_user", text="/start")
    user_mids.append(u0.effective_message.message_id)
    await start_handlers.start_command(u0, ctx)
    bot_mids.append(u0.effective_message.replies[-1]["message_id"])

    nav_steps = [
        lambda bmap: next(k for k, v in bmap.items() if v.get("action") == "settings_open"),
        lambda bmap: next(k for k, v in bmap.items() if v.get("action") == "settings_subs"),
        lambda bmap: next(k for k, v in bmap.items() if v.get("action") == "settings_open"),
        lambda bmap: next(k for k, v in bmap.items() if v.get("action") == "main_menu"),
        lambda bmap: next(k for k, v in bmap.items() if v.get("action") == "cat"),
    ]
    for pick in nav_steps:
        sess = await db.get_user_session(PUBLIC_ID)
        assert sess is not None
        lbl = pick(sess["button_map"])
        u_step = FakeUpdate(PUBLIC_ID, username="clean_user", text=lbl)
        user_mids.append(u_step.effective_message.message_id)
        await start_handlers.dispatch_text_message(u_step, ctx)
        bot_mids.append(u_step.effective_message.replies[-1]["message_id"])

    deleted_ids = {mid for cid, mid in bot.deleted_messages if cid == PUBLIC_ID}
    assert set(user_mids).issubset(deleted_ids)  # ALL 6 user messages deleted!
    assert set(bot_mids[:-1]).issubset(deleted_ids)  # ALL 5 prior bot screens deleted!
    assert bot_mids[-1] not in deleted_ids  # Current bot screen remains visible!
    assert notif_mid not in deleted_ids  # Test 10: Notification untouched after 5 navigations!

    # Even if a protected notification ID were somehow set as previous screen_message_id, cleanup MUST skip it!
    await db.update_user_session_screen_message(PUBLIC_ID, screen_message_id=notif_mid, screen_message_sent_at=NOW_REF)
    cache.invalidate_session(PUBLIC_ID)
    u_prot = FakeUpdate(PUBLIC_ID, username="clean_user", text="/menu")
    await start_handlers.menu_command(u_prot, ctx)
    assert notif_mid not in {mid for _, mid in bot.deleted_messages}

    # Test 11: Delete failure (>=48h user message & API error) -> navigation works, logged at INFO, zero crash!
    caplog.clear()
    u_old_user_msg = FakeUpdate(
        PUBLIC_ID,
        username="clean_user",
        text="/menu",
        message_date=NOW_REF - timedelta(hours=49),
    )
    old_um_id = u_old_user_msg.effective_message.message_id
    await show_screen(
        u_old_user_msg,
        ctx,
        screen="main_menu",
        text="Nav after >48h user msg",
        rows=[["A"]],
        button_map={"A": {"action": "main_menu"}},
        lang="en",
        now_utc=NOW_REF,
    )
    assert old_um_id not in {mid for _, mid in bot.deleted_messages}
    assert any(">=48h" in r.getMessage() and r.levelno == logging.INFO for r in caplog.records)

    u_api_fail = FakeUpdate(PUBLIC_ID, username="clean_user", text="A")
    bot.undeletable_ids.add(u_api_fail.effective_message.message_id)
    caplog.clear()
    sent_ok = await show_screen(
        u_api_fail,
        ctx,
        screen="settings",
        text="Nav after delete API error",
        rows=[["B"]],
        button_map={"B": {"action": "main_menu"}},
        lang="en",
        now_utc=NOW_REF,
    )
    assert sent_ok is not None
    assert any("Skipped user_nav delete" in r.getMessage() and r.levelno == logging.INFO for r in caplog.records)

    # Test 12: Calculator invalid input kept for correction; valid typed volume deleted after result; result replaced on next nav!
    u_m = FakeUpdate(PUBLIC_ID, username="clean_user", text="/menu")
    await start_handlers.menu_command(u_m, ctx)
    sess_m = await db.get_user_session(PUBLIC_ID)
    assert sess_m is not None
    calc_btn = next(k for k, v in sess_m["button_map"].items() if v.get("action") == "calc_home")
    await tap_button(PUBLIC_ID, calc_btn, ctx, username="clean_user")
    sess_ch = await db.get_user_session(PUBLIC_ID)
    assert sess_ch is not None
    ev_calc_btn = next(k for k, v in sess_ch["button_map"].items() if v.get("action") == "ev_calc")
    await tap_button(PUBLIC_ID, ev_calc_btn, ctx, username="clean_user")

    # Invalid input ("abc") -> user message NOT deleted (kept for correction!)
    u_bad_vol = FakeUpdate(PUBLIC_ID, username="clean_user", text="abc")
    bad_vol_mid = u_bad_vol.effective_message.message_id
    await start_handlers.dispatch_text_message(u_bad_vol, ctx)
    assert bad_vol_mid not in {mid for _, mid in bot.deleted_messages}

    # Valid typed volume ("10000") -> user message DELETED after result screen shows!
    u_good_vol = FakeUpdate(PUBLIC_ID, username="clean_user", text="10000")
    good_vol_mid = u_good_vol.effective_message.message_id
    await start_handlers.dispatch_text_message(u_good_vol, ctx)
    result_bot_mid = u_good_vol.effective_message.replies[-1]["message_id"]
    assert (PUBLIC_ID, good_vol_mid) in bot.deleted_messages

    # Next navigation replaces the result screen itself!
    await tap_button(PUBLIC_ID, t("en", "btn_main_menu"), ctx, username="clean_user")
    assert (PUBLIC_ID, result_bot_mid) in bot.deleted_messages

    # SINGLE_SCREEN_ENABLED=false disables BOTH bot-screen replacement AND user-message deletion!
    bot.deleted_messages.clear()
    s_off = Settings(
        bot_token=FAKE_TOKEN,
        owner_telegram_id=OWNER_ID,
        database_url=FAKE_DB_URL,
        single_screen_enabled=False,
    )
    ctx_off = FakeContext(bot, {"db": db, "cache": BotCache(), "settings": s_off, "rate_limiter": RateLimiter()})
    u_off = FakeUpdate(PUBLIC_ID, username="clean_user", text="/menu")
    await start_handlers.menu_command(u_off, ctx_off)
    assert bot.deleted_messages == []

    # Version 1.18.0 & single db/schema.sql check
    assert BOT_VERSION == "1.18.0"
    assert HealthState().build_payload()["version"] == "1.18.0"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 1.18.0" in raw_sql[:400]
    assert "'pending_review'" in raw_sql
    assert "idx_events_needs_review_subcat_created" in raw_sql
    assert "flagged before reason tracking" in raw_sql
