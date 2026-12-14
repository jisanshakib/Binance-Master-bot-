"""Tests for v1.4.5 locked designs:
- Spot Detail Card — Style 1 (exact BN + EN)
- Leaderboard Update Notification — Style A (exact BN + EN)
- Status variants (🟢 running, 🟡 upcoming, ⚪ ended)
- Unavailable / under-1,000 / stablecoin / stale-price variants (≈ $ ONLY when fresh)
- HTML escaping & plain-text fallback without raw URL
- Admin preview parity with user view (live card preview + manual-add wizard preview)
- Visual consistency across Alpha Trading, Alpha Points, DeFi, and Booster templates
- BOT_VERSION == 1.4.5
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from telegram.constants import ParseMode
from telegram.error import BadRequest

from bot.checkers.leaderboard import LeaderboardChecker, clear_after_1000_cache
from bot.config import BOT_VERSION
from bot.formatting import (
    render_event_detail,
    render_leaderboard_notification_short,
    strip_html_to_plain_text,
)
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from bot.services.prices import TokenPriceQuote, TokenPriceService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeMessage,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)

OWNER_ID = 945001
USER_EN = 945010
USER_BN = 945011
S15_URL = "https://www.binance.com/en/support/announcement/detail/spot-season-15-sent"
SCI_RE = re.compile(r"\b\d+(?:\.\d+)?[eE][+-]\d+\b")
RAW_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def _season15_fixture(
    *,
    status: str = "running",
    official_url: str = S15_URL,
    pairs: list[str] | str | None = None,
    min_volume: str = "500 USD",
    prize_pool_text: str = "8,000,000 SENT",
    prize_pool_amount: Decimal = Decimal("8000000"),
    prize_token: str = "SENT",
    prop_pool: str = "1600000",
    prop_cap: str = "2000",
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    # End: 2026-12-16 10:00 UTC == 16 Dec, 16:00 Dhaka == 16 Dec, বিকাল ৪:০০
    end_utc = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    start_utc = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
    extra = {
        "season": "Season 15",
        "pairs": pairs if pairs is not None else ["ALGO/USDC", "SENT/USDT", "STRK/USDT"],
        "min_volume": min_volume,
        "proportional_pool_amount": prop_pool,
        "proportional_pool_token": prize_token,
        "proportional_cap_per_user": prop_cap,
    }
    ranks = [
        {"rank_range": "1st-1000th", "reward": f"6,400,000 {prize_token}"},
        {
            "rank_range": "All Remaining Eligible Participants",
            "reward": f"Proportional share of {prop_pool} {prize_token}, capped at {prop_cap} {prize_token} per user",
        },
    ]
    ev = {
        "id": "00000000-0000-0000-0000-000000001515",
        "event_type": "spot_tournament",
        "status": status,
        "start_at": start_utc,
        "end_at": end_utc,
        "prize_pool_text": prize_pool_text,
        "prize_pool_amount": prize_pool_amount,
        "prize_token": prize_token,
        "official_url": official_url,
        "updated_at": datetime(2026, 12, 13, 4, 0, tzinfo=timezone.utc),
    }
    det_en = {
        "title": "Spot Trading Tournament Season 15: Trade to Share 8,000,000 SENT",
        "short_title": "Spot Season 15",
        "how_to_join": "1. Join\n2. Trade",
        "rank_table_json": ranks,
        "extra_json": dict(extra),
    }
    det_bn = {
        "title": "স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৫",
        "short_title": "Spot Season 15",
        "how_to_join": "১. যোগ দিন\n২. ট্রেড করুন",
        "rank_table_json": ranks,
        "extra_json": dict(extra),
    }
    return ev, det_en, det_bn


def _season15_snapshot() -> dict[str, Any]:
    # 03:59 UTC == 09:59 Dhaka == সকাল ৯:৫৯
    lb_utc = datetime(2026, 12, 13, 3, 59, tzinfo=timezone.utc)
    return {
        "snapshot_hash": "hash-locked-s15-598",
        "top_10_json": [{"rank": 1, "user_masked": "wh***1", "volume": "$5,000,000", "reward": "80,000 SENT"}],
        "total_participants": 1598,
        "after_1000_count": 598,
        "after_1000_total_volume": Decimal("317472"),
        "binance_updated_at": lb_utc,
        "fetched_at": lb_utc,
    }


def _sent_price_quote(*, is_stale: bool = False) -> TokenPriceQuote:
    # 05:38 UTC == 11:38 Dhaka == সকাল ১১:৩৮
    # (1,600,000 / 317,472) * 1,000 = 5,039.8145348... -> rounds to 5,040 SENT
    # 5,039.8145348... * 0.02653 = 133.70627... -> $133.71
    # 2,000 * 0.02653 = 53.06 -> $53.06
    return TokenPriceQuote(
        token="SENT",
        symbol="SENTUSDT",
        price_usdt=Decimal("0.02653"),
        fetched_at=datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc),
        is_stable=False,
        is_stale=is_stale,
        source="okx",
    )


def test_exact_locked_spot_card_style1_bn_and_en() -> None:
    """Character-for-character verification of locked Spot Detail Card Style 1 (BN + EN)."""
    clear_after_1000_cache()
    ev, det_en, det_bn = _season15_fixture()
    snap = _season15_snapshot()
    quote = _sent_price_quote(is_stale=False)

    now_ref = datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc)
    bn_html = render_event_detail(
        ev, det_bn, "bn", snapshot=snap, price_quote=quote, now_utc=now_ref
    )
    expected_bn = (
        "🏆 <b>Spot Season 15</b>\n"
        "💰 Prize: 8,000,000 SENT\n"
        "🟢 চলছে · শেষ হতে বাকি ৩ দিন ৪ ঘণ্টা ২২ মিনিট\n"
        "শেষ: ১৬ ডিসেম্বর বিকাল ৪:০০ Dhaka\n"
        "\n"
        "📊 Pair: ALGO/USDC · SENT/USDT · STRK/USDT\n"
        "🎯 সর্বনিম্ন volume: 500 USD\n"
        "\n"
        "👥 Top 1,000-এর পরে: <b>৫৯৮ জন</b>\n"
        "📈 মোট volume: <b>$317,472</b>\n"
        "🎁 প্রতি 1,000 volume-এ: <b>~5,040 SENT ≈ $133.71</b>\n"
        "🔒 Cap: 2,000 SENT ≈ $53.06\n"
        "\n"
        "🕐 Binance data: 09:59 Dhaka · Update পেয়েছি 09:59-এ\n"
        "💱 দাম: সকাল ১১:৩৮\n"
        f'📢 <a href="{S15_URL}">অফিসিয়াল Binance লিংক</a>'
    )
    assert bn_html == expected_bn

    en_html = render_event_detail(
        ev, det_en, "en", snapshot=snap, price_quote=quote, now_utc=now_ref
    )
    expected_en = (
        "🏆 <b>Spot Season 15</b>\n"
        "💰 Prize: 8,000,000 SENT\n"
        "🟢 Running · Ends in 3d 4h 22m\n"
        "Ends: 16 Dec 16:00 Dhaka\n"
        "\n"
        "📊 Pairs: ALGO/USDC · SENT/USDT · STRK/USDT\n"
        "🎯 Minimum volume: 500 USD\n"
        "\n"
        "👥 After Top 1,000: <b>598 users</b>\n"
        "📈 Total volume: <b>$317,472</b>\n"
        "🎁 Per 1,000 volume: <b>~5,040 SENT ≈ $133.71</b>\n"
        "🔒 Cap: 2,000 SENT ≈ $53.06\n"
        "\n"
        "🕐 Binance data: 09:59 Dhaka · Received 09:59\n"
        "💱 Price: 11:38 Dhaka\n"
        f'📢 <a href="{S15_URL}">Official Binance Link</a>'
    )
    assert en_html == expected_en

    # Zero raw URL in visible text, zero scientific notation
    assert not RAW_URL_RE.search(strip_html_to_plain_text(bn_html))
    assert not RAW_URL_RE.search(strip_html_to_plain_text(en_html))
    assert not SCI_RE.search(bn_html)
    assert not SCI_RE.search(en_html)


def test_exact_locked_leaderboard_notification_style_a_bn_and_en() -> None:
    """Character-for-character verification of locked Leaderboard Notification Style A (BN + EN)."""
    clear_after_1000_cache()
    ev, det_en, det_bn = _season15_fixture()
    snap = _season15_snapshot()
    quote = _sent_price_quote(is_stale=False)

    now_ref = datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc)
    bn_notif = render_leaderboard_notification_short(
        ev, det_bn, "bn", snapshot=snap, price_quote=quote, now_utc=now_ref
    )
    expected_bn = (
        "🏆 <b>Season 15 লিডারবোর্ড আপডেট</b>\n"
        "🟢 শেষ হতে বাকি ৩ দিন ৪ ঘণ্টা ২২ মিনিট · শেষ ১৬ ডিসেম্বর বিকাল ৪:০০\n"
        "\n"
        "👥 Top 1,000-এর পরে: <b>৫৯৮ জন</b>\n"
        "📈 মোট volume: <b>$317,472</b>\n"
        "🎁 প্রতি 1,000 volume-এ: <b>~5,040 SENT ≈ $133.71</b>\n"
        "🔒 Cap: 2,000 SENT ≈ $53.06\n"
        "\n"
        "🕐 Binance data: 09:59 Dhaka · Update পেয়েছি 09:59-এ\n"
        f'📢 <a href="{S15_URL}">অফিসিয়াল লিংক</a>'
    )
    assert bn_notif == expected_bn

    en_notif = render_leaderboard_notification_short(
        ev, det_en, "en", snapshot=snap, price_quote=quote, now_utc=now_ref
    )
    expected_en = (
        "🏆 <b>Season 15 Leaderboard Updated</b>\n"
        "🟢 Ends in 3d 4h 22m · Ends 16 Dec 16:00\n"
        "\n"
        "👥 After Top 1,000: <b>598 users</b>\n"
        "📈 Total volume: <b>$317,472</b>\n"
        "🎁 Per 1,000 volume: <b>~5,040 SENT ≈ $133.71</b>\n"
        "🔒 Cap: 2,000 SENT ≈ $53.06\n"
        "\n"
        "🕐 Binance data: 09:59 Dhaka · Received 09:59\n"
        f'📢 <a href="{S15_URL}">Official Link</a>'
    )
    assert en_notif == expected_en
    assert not RAW_URL_RE.search(strip_html_to_plain_text(bn_notif))
    assert not RAW_URL_RE.search(strip_html_to_plain_text(en_notif))


def test_status_variants_running_upcoming_ended_bn_and_en() -> None:
    """Status emoji & label reflect exact event state: 🟢 running, 🟡 upcoming, ⚪ ended."""
    clear_after_1000_cache()
    now_running = datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc)
    now_upcoming = datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)
    cases = [
        ("running", now_running, "🟢 Running · Ends in 3d 4h 22m\nEnds: 16 Dec 16:00 Dhaka", "🟢 চলছে · শেষ হতে বাকি ৩ দিন ৪ ঘণ্টা ২২ মিনিট\nশেষ: ১৬ ডিসেম্বর বিকাল ৪:০০ Dhaka"),
        ("upcoming", now_upcoming, "🟡 Upcoming · Starts in 1d 5h 0m\nStarts: 9 Dec 16:00 Dhaka", "🟡 আসন্ন · শুরু হতে বাকি ১ দিন ৫ ঘণ্টা ০ মিনিট\nশুরু: ৯ ডিসেম্বর বিকাল ৪:০০ Dhaka"),
        ("ended", now_running, "⚪ Ended\nEnds: 16 Dec 16:00 Dhaka", "⚪ শেষ হয়ে গেছে\nশেষ: ১৬ ডিসেম্বর বিকাল ৪:০০ Dhaka"),
    ]
    for status, now_dt, exp_en, exp_bn in cases:
        ev, det_en, det_bn = _season15_fixture(status=status)
        en_card = render_event_detail(ev, det_en, "en", snapshot=None, now_utc=now_dt)
        bn_card = render_event_detail(ev, det_bn, "bn", snapshot=None, now_utc=now_dt)
        assert exp_en in en_card
        assert exp_bn in bn_card


def test_stale_price_hides_usd_and_drops_price_time_in_card_and_notification() -> None:
    """When price_quote.is_stale is True (or None): show token only, NO ≈ $, drop price-time."""
    clear_after_1000_cache()
    ev, det_en, det_bn = _season15_fixture()
    snap = _season15_snapshot()

    now_ref = datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc)
    for pq in (_sent_price_quote(is_stale=True), None):
        en_card = render_event_detail(ev, det_en, "en", snapshot=snap, price_quote=pq, now_utc=now_ref)
        bn_card = render_event_detail(ev, det_bn, "bn", snapshot=snap, price_quote=pq, now_utc=now_ref)

        assert "🎁 Per 1,000 volume: <b>~5,040 SENT</b>" in en_card
        assert "🔒 Cap: 2,000 SENT\n" in en_card
        assert "≈ $" not in en_card
        assert "Price:" not in en_card
        assert "🕐 Binance data: 09:59 Dhaka · Received 09:59\n" in en_card

        assert "🎁 প্রতি 1,000 volume-এ: <b>~5,040 SENT</b>" in bn_card
        assert "🔒 Cap: 2,000 SENT\n" in bn_card
        assert "≈ $" not in bn_card
        assert "দাম:" not in bn_card
        assert "🕐 Binance data: 09:59 Dhaka · Update পেয়েছি 09:59-এ\n" in bn_card

        en_notif = render_leaderboard_notification_short(ev, det_en, "en", snapshot=snap, price_quote=pq)
        bn_notif = render_leaderboard_notification_short(ev, det_bn, "bn", snapshot=snap, price_quote=pq)
        assert "🎁 Per 1,000 volume: <b>~5,040 SENT</b>" in en_notif
        assert "🔒 Cap: 2,000 SENT\n" in en_notif
        assert "≈ $" not in en_notif
        assert "🎁 প্রতি 1,000 volume-এ: <b>~5,040 SENT</b>" in bn_notif
        assert "🔒 Cap: 2,000 SENT\n" in bn_notif
        assert "≈ $" not in bn_notif


def test_stablecoin_and_unavailable_variants_bn_and_en() -> None:
    """Stablecoin reward shows $ only (no price-time); unavailable replaces stat block with 1 honest line."""
    clear_after_1000_cache()
    # 1. Stablecoin (USDC): pool 52,000 USDC / 10,000,000 vol * 1,000 = $5.20, cap $500
    ev_st, det_en_st, det_bn_st = _season15_fixture(
        prize_pool_text="100,000 USDC",
        prize_pool_amount=Decimal("100000"),
        prize_token="USDC",
        prop_pool="52000",
        prop_cap="500",
        pairs="ETH/USDC, BTC/USDC",  # comma string must still become dot-separated!
    )
    snap_st = {
        **_season15_snapshot(),
        "snapshot_hash": "hash-locked-usdc-stable",
        "after_1000_count": 1000,
        "after_1000_total_volume": Decimal("10000000"),
    }
    usdc_q = TokenPriceService(http_client=None).get_cached_quote("USDC")

    now_ref = datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc)
    en_st = render_event_detail(ev_st, det_en_st, "en", snapshot=snap_st, price_quote=usdc_q, now_utc=now_ref)
    bn_st = render_event_detail(ev_st, det_bn_st, "bn", snapshot=snap_st, price_quote=usdc_q, now_utc=now_ref)
    assert "📊 Pairs: ETH/USDC · BTC/USDC" in en_st
    assert "🎁 Per 1,000 volume: <b>~$5.20</b>" in en_st
    assert "🔒 Cap: $500\n" in en_st
    assert "≈" not in en_st and "Price:" not in en_st
    assert "🕐 Binance data: 09:59 Dhaka · Received 09:59\n" in en_st

    assert "📊 Pair: ETH/USDC · BTC/USDC" in bn_st
    assert "🎁 প্রতি 1,000 volume-এ: <b>~$5.20</b>" in bn_st
    assert "🔒 Cap: $500\n" in bn_st
    assert "≈" not in bn_st and "দাম:" not in bn_st

    en_st_n = render_leaderboard_notification_short(ev_st, det_en_st, "en", snapshot=snap_st, price_quote=usdc_q)
    assert "🎁 Per 1,000 volume: <b>~$5.20</b>" in en_st_n
    assert "🔒 Cap: $500\n" in en_st_n
    assert "≈" not in en_st_n

    # 2. Unavailable after-1,000 -> replaces 4-line block with 1 honest line, no 🕐 fake time
    ev_na, det_en_na, det_bn_na = _season15_fixture()
    en_na = render_event_detail(ev_na, det_en_na, "en", snapshot=None)
    bn_na = render_event_detail(ev_na, det_bn_na, "bn", snapshot=None)
    assert "\n\n👥 After Top 1,000: not published yet\n\n📢 " in en_na
    assert "\n\n👥 Top 1,000-এর পরে: এখনো প্রকাশিত হয়নি\n\n📢 " in bn_na
    assert "📈" not in en_na and "🎁" not in en_na and "🔒" not in en_na and "🕐" not in en_na


@pytest.mark.asyncio
async def test_escaping_fallback_and_admin_preview_matches_user_view_with_price() -> None:
    """Admin live preview & manual wizard preview match user Style 1 card byte-for-byte; HTML fallback hides raw URL."""
    clear_after_1000_cache()
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")

    price_svc = TokenPriceService(http_client=None, ttl_seconds=7 * 86400, max_stale_seconds=7 * 86400)
    price_svc.set_quote(
        "SENT",
        Decimal("0.02653"),
        fetched_at=datetime(2026, 12, 13, 5, 38, tzinfo=timezone.utc),
        source="okx",
    )

    bot = FakeBot()
    err_log = ErrorLogService(db=db)
    notifier = NotificationService(db=db, bot=bot, error_log=err_log, price_service=price_svc)
    svc = EventService(db=db, notifier=notifier)

    ev_tpl, det_en, det_bn = _season15_fixture(pairs=["A&B/USDT", "C<D>/USDC"])
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s15-preview-parity",
        event_type="spot_tournament",
        start_at=ev_tpl["start_at"],
        end_at=ev_tpl["end_at"],
        prize_pool_text="8,000,000 SENT",
        prize_pool_amount=Decimal("8000000"),
        prize_token="SENT",
        official_url=S15_URL,
        detail_en=det_en,
        detail_bn=det_bn,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=datetime(2026, 12, 13, 4, 0, tzinfo=timezone.utc), notify=False)
    lb = LeaderboardChecker(http_client=None, db=db, notifier=None, price_service=price_svc)
    await lb.process_snapshot(
        ev,
        top_10=[{"rank": 1, "user_masked": "wh***1", "volume": "$5,000,000", "reward": "80,000 SENT"}],
        total_participants=1598,
        after_1000_count=598,
        after_1000_total_volume=Decimal("317472"),
        binance_updated_at=datetime(2026, 12, 13, 3, 59, tzinfo=timezone.utc),
    )

    ctx = FakeContext(
        bot,
        {
            "db": db,
            "event_service": svc,
            "notifier": notifier,
            "price_service": price_svc,
            "error_log": err_log,
        },
    )

    # User views (EN + BN)
    u_en = FakeUpdate(USER_EN, text="open")
    await browse_handlers.show_event_detail(u_en, ctx, str(ev["id"]))
    user_en_card = u_en.effective_message.replies[0]["text"]
    assert "📊 Pairs: A&amp;B/USDT · C&lt;D&gt;/USDC" in user_en_card
    assert "🎁 Per 1,000 volume: <b>~5,040 SENT ≈ $133.71</b>" in user_en_card

    u_bn = FakeUpdate(USER_BN, text="open")
    await browse_handlers.show_event_detail(u_bn, ctx, str(ev["id"]))
    user_bn_card = u_bn.effective_message.replies[0]["text"]

    # Admin live preview (EN + BN) MUST match user view byte-for-byte
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "📋 All Events", ctx)
    r_list = await tap_button(OWNER_ID, "🟢 Running", ctx)
    ev_btn = extract_button_texts(r_list["reply_markup"])[0]
    await tap_button(OWNER_ID, ev_btn, ctx)
    r_prev_en = await tap_button(OWNER_ID, "👁️ Preview User Card", ctx)
    assert r_prev_en["text"] == user_en_card
    r_prev_bn = await tap_button(OWNER_ID, "🇧🇩 Preview Bengali", ctx)
    assert r_prev_bn["text"] == user_bn_card

    # Plain-text fallback on HTML entity error strips tags and NEVER leaks raw URL
    class _FailHtmlMsg(FakeMessage):
        def __init__(self) -> None:
            super().__init__("open")
            self.failed_once = False

        async def reply_text(
            self,
            text: str,
            parse_mode: str | None = None,
            reply_markup: Any = None,
            disable_web_page_preview: bool = False,
        ) -> dict[str, Any]:
            if parse_mode == ParseMode.HTML and not self.failed_once:
                self.failed_once = True
                raise BadRequest("Can't parse entities: bad tag")
            return await super().reply_text(
                text=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                disable_web_page_preview=disable_web_page_preview,
            )

    upd_fb = FakeUpdate(USER_EN, text="open")
    upd_fb.effective_message = _FailHtmlMsg()
    await browse_handlers.show_event_detail(upd_fb, ctx, str(ev["id"]))
    fb = upd_fb.effective_message.replies[0]
    assert fb["parse_mode"] is None
    assert fb["disable_web_page_preview"] is True
    assert "https://" not in fb["text"]
    assert "Official Binance Link" in fb["text"]
    assert "5,040 SENT ≈ $133.71" in fb["text"]


def test_other_four_event_templates_share_consistent_visual_language_and_version_145() -> None:
    """Alpha Trading, Alpha Points, DeFi, and Booster templates use consistent emoji + bold values + grouping."""
    assert BOT_VERSION == "1.17.0"
    assert HealthState().build_payload()["version"] == "1.17.0"

    now = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)
    base = {
        "status": "running",
        "start_at": now - timedelta(days=1),
        "end_at": now + timedelta(days=5),
        "official_url": "https://www.binance.com/en/support/announcement/detail/test-ev",
        "updated_at": now,
    }

    # Alpha Trading
    at_text = render_event_detail(
        {**base, "event_type": "alpha_trading", "prize_pool_text": "1,000,000 STRN", "prize_token": "STRN"},
        {
            "title": "STRN Alpha Trading Competition",
            "how_to_join": "1. Join\n2. Buy STRN",
            "extra_json": {
                "token": "STRN",
                "rounds": "2 rounds",
                "pool_per_round": "1,000,000 STRN",
                "per_winner": "500 STRN",
                "winners_count": "Top 2,000",
                "early_bird_multipliers": [{"day": "Day 1", "multiplier": "2.0x"}],
            },
        },
        "en",
    )
    assert "\n\n" in at_text
    assert "🔺 <b>Alpha Trading — STRN</b>" in at_text
    assert "💰 Prize: 1,000,000 STRN · 500 STRN each" in at_text
    assert "🟢 Running · Ends" in at_text
    assert "⚖️ Volume count multiplier:" in at_text
    assert "Day 1: 2.0x" in at_text or "Day 1: <b>2.0x</b>" in at_text
    assert "🏆 Finish in Top 2,000 to win" in at_text

    # Alpha Points
    ap_text = render_event_detail(
        {**base, "event_type": "alpha_points", "prize_pool_text": "60 CYS", "prize_token": "CYS"},
        {
            "title": "CYS Alpha Points Airdrop",
            "how_to_join": "1. Open Alpha Events\n2. Confirm",
            "extra_json": {
                "token": "CYS",
                "event_kind": "Airdrop",
                "threshold": "245 points",
                "cost_points": "15 points",
                "allocation": "60 CYS",
            },
        },
        "en",
    )
    assert "🔺 <b>Alpha Points Airdrop — CYS</b>" in ap_text
    assert "🎁 You get: 60 CYS" in ap_text
    assert "🎯 Needed: <b>245+ points</b> · Cost 15 points" in ap_text
    assert "⚠️ Binance does not publish remaining slots — check in the App" in ap_text

    # DeFi Event
    defi_text = render_event_detail(
        {**base, "event_type": "defi", "prize_pool_text": "$50,000 BNB"},
        {
            "title": "Plume nFXCF Vault",
            "how_to_join": "1. Open DeFi\n2. Subscribe",
            "reward_text": "$50,000 BNB equal share",
            "extra_json": {
                "vault_name": "Plume nFXCF",
                "protocol": "Plume",
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "apy": "~8.5% APY",
                "lock_period": "30 days",
                "redemption_rules": "Monthly redemption",
            },
        },
        "en",
    )
    assert "\n\n" in defi_text
    assert "🏦 <b>Plume nFXCF</b>" in defi_text
    assert "📈 APY: <b>~8.5% APY</b>" in defi_text
    assert "🔒 Hold / Lock Period: <b>30 days</b>" in defi_text
    assert "⚠️ Principal is NOT protected" in defi_text

    # Booster Campaign
    booster_text = render_event_detail(
        {**base, "event_type": "booster", "prize_pool_text": "1,000,000 BOOST", "prize_token": "BOOST"},
        {
            "title": "Boost Project Campaign",
            "how_to_join": "1. Claim manually in Booster tab",
            "extra_json": {
                "project": "BoostFi",
                "token": "BOOST",
                "stages": "Week 1",
                "alpha_threshold": "61 points (checked)",
                "quests": [{"action": "Swap $10", "verification": "on-chain"}],
                "vesting": "TGE unlock",
            },
        },
        "en",
    )
    assert "\n\n" in booster_text
    assert "🚀 <b>Booster Campaign — Boost Project Campaign</b>" in booster_text
    assert "🎯 61 points (checked)" in booster_text
    assert "🎁 Total reward: <b>1,000,000 BOOST</b>" in booster_text
    assert "Personal progress in Binance Wallet only" in booster_text
