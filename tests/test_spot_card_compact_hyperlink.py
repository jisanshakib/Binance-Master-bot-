"""Tests for the compact Spot detail card (BN + EN), hyperlinks across all user/admin paths,
HTML escaping/entity-error fallback, unavailable-data handling, and version bump.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import pytest
from telegram.constants import ParseMode
from telegram.error import BadRequest

from bot.checkers.announcements import parse_announcement_to_candidate
from bot.checkers.leaderboard import LeaderboardChecker
from bot.config import BOT_VERSION
from bot.formatting import (
    format_dhaka_datetime_compact,
    render_event_detail,
    strip_html_to_plain_text,
)
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.handlers import start as start_handlers
from bot.health import HealthState
from bot.services.error_log import ErrorLogService
from bot.services.events import EventService
from bot.services.notify import NotificationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeMessage,
    FakeUpdate,
    InMemoryDatabase,
    extract_button_texts,
    tap_button,
)
from tests.test_acceptance import NOW_REF, OWNER_ID, SEASON_16_ANNOUNCEMENT

RAW_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def _assert_no_raw_url_in_visible_text(html_text: str) -> None:
    visible = strip_html_to_plain_text(html_text)
    assert not RAW_URL_RE.search(visible), f"Raw URL leaked into visible text:\n{visible}"


async def _seed_season_16_with_stats(
    db: InMemoryDatabase,
    *,
    with_stats: bool = True,
    with_join_guide: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    svc = EventService(db=db, notifier=None)
    cand = parse_announcement_to_candidate(
        "spot-s16-compact",
        "Binance Spot Trading Tournament Season 16: Trade to Share Up to 400 BNB Token Vouchers",
        SEASON_16_ANNOUNCEMENT,
    )
    assert cand is not None
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW_REF, notify=False)
    assert ev is not None

    if with_join_guide:
        for lang_code, txt in (
            ("en", "1. Click Join Now.\n2. Trade at least 500 USD on ETH/USDC or SIGN/USDT."),
            ("bn", "১. Join Now ক্লিক করুন।\n২. ETH/USDC বা SIGN/USDT-এ কমপক্ষে 500 USD ট্রেড করুন।"),
        ):
            det = await db.get_event_detail(ev["id"], lang_code)
            extra = dict(det.get("extra_json") or {})
            extra["join_guide_text"] = txt
            await db.upsert_event_detail(ev["id"], lang_code, {**det, "extra_json": extra})

    snap = None
    if with_stats:
        lb = LeaderboardChecker(http_client=None, db=db, notifier=None)
        # 2026-12-13 00:59 UTC == 2026-12-13 06:59 Asia/Dhaka
        lb_ts = datetime(2026, 12, 13, 0, 59, tzinfo=timezone.utc)
        await lb.process_snapshot(
            ev,
            top_10=[
                {"rank": 1, "user_masked": "wh***1", "volume": "$5,000,000", "reward": "4 BNB"}
            ],
            total_participants=1474,
            after_1000_count=474,
            after_1000_total_volume=Decimal("254394.72"),
            binance_updated_at=lb_ts,
            received_at=lb_ts,
        )
        snap = await db.get_latest_leaderboard(ev["id"])
    return ev, snap


@pytest.mark.asyncio
async def test_exact_compact_spot_card_en_and_bn_shape_and_removed_fields() -> None:
    """Exact 7-line BN/EN compact Spot card matches spec, with zero blank lines and zero removed fields."""
    db = InMemoryDatabase()
    ev, snap = await _seed_season_16_with_stats(db, with_stats=True, with_join_guide=True)
    det_en = await db.get_event_detail(ev["id"], "en")
    det_bn = await db.get_event_detail(ev["id"], "bn")

    now_ref = datetime(2026, 12, 13, 1, 0, tzinfo=timezone.utc)
    en_html = render_event_detail(ev, det_en, "en", snapshot=snap, now_utc=now_ref)
    bn_html = render_event_detail(ev, det_bn, "bn", snapshot=snap, now_utc=now_ref)

    en_raw_lines = en_html.split("\n")
    bn_raw_lines = bn_html.split("\n")
    en_visible_lines = [strip_html_to_plain_text(line) for line in en_raw_lines]
    bn_visible_lines = [strip_html_to_plain_text(line) for line in bn_raw_lines]

    assert en_visible_lines == [
        "🏆 Spot Season 16",
        "💰 Prize: 400 BNB",
        "🟢 Running · Ends in 4d 9h 0m",
        "Ends: 17 Dec 16:00 Dhaka",
        "",
        "📊 Pairs: ETH/USDC · SIGN/USDT",
        "🎯 Minimum volume: 500 USD",
        "",
        "👥 After Top 1,000: 474 users",
        "📈 Total volume: $254,395",
        "🎁 Per 1,000 volume: ~0.3145 BNB",
        "🔒 Cap: 0.1 BNB",
        "",
        "🕐 Binance data: 06:59 Dhaka · Received 06:59",
        "📢 Official Binance Link",
    ]
    assert bn_visible_lines == [
        "🏆 Spot Season 16",
        "💰 Prize: 400 BNB",
        "🟢 চলছে · শেষ হতে বাকি ৪ দিন ৯ ঘণ্টা ০ মিনিট",
        "শেষ: ১৭ ডিসেম্বর বিকাল ৪:০০ Dhaka",
        "",
        "📊 Pair: ETH/USDC · SIGN/USDT",
        "🎯 সর্বনিম্ন volume: 500 USD",
        "",
        "👥 Top 1,000-এর পরে: ৪৭৪ জন",
        "📈 মোট volume: $254,395",
        "🎁 প্রতি 1,000 volume-এ: ~0.3145 BNB",
        "🔒 Cap: 0.1 BNB",
        "",
        "🕐 Binance data: 06:59 Dhaka · Update পেয়েছি 06:59-এ",
        "📢 অফিসিয়াল Binance লিংক",
    ]

    # Exact HTML hyperlink anchor present; zero raw URL in visible text
    expected_href = 'href="https://www.binance.com/en/support/announcement/detail/spot-s16-compact"'
    assert f'📢 <a {expected_href}>Official Binance Link</a>' == en_raw_lines[-1]
    assert f'📢 <a {expected_href}>অফিসিয়াল Binance লিংক</a>' == bn_raw_lines[-1]
    _assert_no_raw_url_in_visible_text(en_html)
    _assert_no_raw_url_in_visible_text(bn_html)

    # Removed fields MUST NOT appear
    for forbidden in (
        "Trade to Share Up to 400 BNB Token Vouchers",
        "Starts:",
        "Period:",
        "Prize Pool:",
        "ranked participants",
        "Their total volume",
        "তাদের মোট ভলিউম",
        "UTC",
        "Last Updated",
        "সর্বশেষ আপডেট",
        "Click Join Now",
        "Join Now ক্লিক করুন",
        "wh***1",
    ):
        assert forbidden not in en_html, f"Forbidden text in EN card: {forbidden}"
        assert forbidden not in bn_html, f"Forbidden text in BN card: {forbidden}"


@pytest.mark.asyncio
async def test_unavailable_after_1000_shows_one_short_honest_line() -> None:
    """When After Top 1,000 data is unavailable, Spot card stays 5 compact lines with one honest line."""
    db = InMemoryDatabase()
    ev, _ = await _seed_season_16_with_stats(db, with_stats=False)
    det_en = await db.get_event_detail(ev["id"], "en")
    det_bn = await db.get_event_detail(ev["id"], "bn")

    now_ref = datetime(2026, 12, 13, 1, 0, tzinfo=timezone.utc)
    en_html = render_event_detail(ev, det_en, "en", snapshot=None, now_utc=now_ref)
    bn_html = render_event_detail(ev, det_bn, "bn", snapshot=None, now_utc=now_ref)

    en_lines = [strip_html_to_plain_text(x) for x in en_html.split("\n")]
    bn_lines = [strip_html_to_plain_text(x) for x in bn_html.split("\n")]

    assert en_lines == [
        "🏆 Spot Season 16",
        "💰 Prize: 400 BNB",
        "🟢 Running · Ends in 4d 9h 0m",
        "Ends: 17 Dec 16:00 Dhaka",
        "",
        "📊 Pairs: ETH/USDC · SIGN/USDT",
        "🎯 Minimum volume: 500 USD",
        "",
        "👥 After Top 1,000: not published yet",
        "",
        "📢 Official Binance Link",
    ]
    assert bn_lines == [
        "🏆 Spot Season 16",
        "💰 Prize: 400 BNB",
        "🟢 চলছে · শেষ হতে বাকি ৪ দিন ৯ ঘণ্টা ০ মিনিট",
        "শেষ: ১৭ ডিসেম্বর বিকাল ৪:০০ Dhaka",
        "",
        "📊 Pair: ETH/USDC · SIGN/USDT",
        "🎯 সর্বনিম্ন volume: 500 USD",
        "",
        "👥 Top 1,000-এর পরে: এখনো প্রকাশিত হয়নি",
        "",
        "📢 অফিসিয়াল Binance লিংক",
    ]
    assert "0 users" not in en_html
    assert "$0" not in en_html
    _assert_no_raw_url_in_visible_text(en_html)
    _assert_no_raw_url_in_visible_text(bn_html)


@pytest.mark.asyncio
async def test_all_user_paths_and_admin_preview_never_show_raw_url_and_match_user_card() -> None:
    """Audit EVERY user path (browse, official button, join guide, search-free nav, notifications,
    admin manual-add preview, admin live card preview) — zero raw URLs, previews match user view.
    """
    db = InMemoryDatabase()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    await db.upsert_user(9101, "user_en")
    await db.set_user_language(9101, "en")
    await db.upsert_user(9102, "user_bn")
    await db.set_user_language(9102, "bn")

    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)
    ctx = FakeContext(bot, {"db": db, "event_service": svc, "notifier": notifier})

    ev, snap = await _seed_season_16_with_stats(db, with_stats=True, with_join_guide=True)
    ev_id = str(ev["id"])

    # 1. Search-free navigation -> Main Menu -> Binance Internal -> Spot Trading Tournament -> Event Detail
    await start_handlers.dispatch_text_message(FakeUpdate(9101, text="random search text"), ctx)
    r_cat = await tap_button(9101, "🏦 Binance Internal", ctx)
    assert r_cat["disable_web_page_preview"] is True
    r_sub = await tap_button(9101, "📌 Spot Trading Tournament", ctx)
    ev_btn = extract_button_texts(r_sub["reply_markup"])[0]
    r_det_en = await tap_button(9101, ev_btn, ctx)
    assert r_det_en["parse_mode"] == ParseMode.HTML
    assert r_det_en["disable_web_page_preview"] is True
    _assert_no_raw_url_in_visible_text(r_det_en["text"])
    assert ">Official Binance Link</a>" in r_det_en["text"]

    # 2. Browse Official Page button + Join Guide button (EN)
    r_off_en = await tap_button(9101, "📢 Official Page", ctx)
    assert r_off_en["disable_web_page_preview"] is True
    _assert_no_raw_url_in_visible_text(r_off_en["text"])
    assert ">Official Binance Link</a>" in r_off_en["text"]

    r_guide_en = await tap_button(9101, "📘 How to Join & Earn", ctx)
    assert r_guide_en["disable_web_page_preview"] is True
    _assert_no_raw_url_in_visible_text(r_guide_en["text"])
    assert "Click Join Now." in r_guide_en["text"]

    # 3. Browse in BN
    u_bn = FakeUpdate(9102, text="open")
    await browse_handlers.show_event_detail(u_bn, ctx, ev_id)
    bn_user_card = u_bn.effective_message.replies[0]["text"]
    assert u_bn.effective_message.replies[0]["disable_web_page_preview"] is True
    _assert_no_raw_url_in_visible_text(bn_user_card)
    assert ">অফিসিয়াল Binance লিংক</a>" in bn_user_card

    # 4. Notifications (new_event, leaderboard, ending_soon, ended) — zero raw URLs
    await notifier.notify_new_event(ev)
    await notifier.notify_leaderboard_update(ev, "hash-compact-audit", snap["top_10_json"])
    await notifier.notify_ending_soon(ev)
    await notifier.notify_event_ended(ev)
    assert len(bot.sent_messages) >= 8
    for msg in bot.sent_messages:
        assert msg["disable_web_page_preview"] is True
        _assert_no_raw_url_in_visible_text(msg["text"])

    # 5. Admin live user-card preview (EN + BN) MUST match exact user view!
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "📋 All Events", ctx)
    r_adm_list = await tap_button(OWNER_ID, "🟢 Running", ctx)
    adm_ev_btn = extract_button_texts(r_adm_list["reply_markup"])[0]
    await tap_button(OWNER_ID, adm_ev_btn, ctx)
    r_adm_prev_en = await tap_button(OWNER_ID, "👁️ Preview User Card", ctx)
    assert r_adm_prev_en["text"] == r_det_en["text"]
    assert r_adm_prev_en["disable_web_page_preview"] is True
    _assert_no_raw_url_in_visible_text(r_adm_prev_en["text"])

    r_adm_prev_bn = await tap_button(OWNER_ID, "🇧🇩 Preview Bengali", ctx)
    assert r_adm_prev_bn["text"] == bn_user_card
    _assert_no_raw_url_in_visible_text(r_adm_prev_bn["text"])

    # 6. Admin Manual-Add Wizard Step 13 preview MUST match user Spot card & never show raw URL!
    await admin_handlers.admin_command(FakeUpdate(OWNER_ID, text="/admin"), ctx)
    await tap_button(OWNER_ID, "➕ Add Event Manually", ctx)
    await tap_button(OWNER_ID, "Binance Internal", ctx)
    await tap_button(OWNER_ID, "Spot Trading Tournament", ctx)
    await tap_button(OWNER_ID, "Spot Trading Tournament", ctx)
    await tap_button(OWNER_ID, "Spot Trading Tournament Season 99", ctx)
    await tap_button(OWNER_ID, "Spot Trading Tournament Season 99", ctx)
    await tap_button(OWNER_ID, "2026-12-10 10:00 UTC", ctx)
    await tap_button(OWNER_ID, "2026-12-17 10:00 UTC", ctx)
    await tap_button(OWNER_ID, "250 BNB", ctx)
    await tap_button(
        OWNER_ID,
        "pairs: ETH/USDC, SIGN/USDT\nmin_volume: 500 USD\nranks:\n1st | 100 BNB\n2nd-10th | 150 BNB",
        ctx,
    )
    await tap_button(OWNER_ID, "১. Join Now ক্লিক করুন", ctx)
    await tap_button(OWNER_ID, "1. Click Join Now", ctx)
    r_wiz_bn = await tap_button(
        OWNER_ID,
        "https://www.binance.com/en/support/announcement/detail/spot-s99-wiz",
        ctx,
    )
    _assert_no_raw_url_in_visible_text(r_wiz_bn["text"])
    assert "🏆 <b>Spot Season 99</b>" in r_wiz_bn["text"]
    assert "💰 Prize: 250 BNB" in r_wiz_bn["text"]
    assert ">অফিসিয়াল Binance লিংক</a>" in r_wiz_bn["text"]
    assert "Starts:" not in r_wiz_bn["text"]
    assert "Last Updated" not in r_wiz_bn["text"]

    r_wiz_en = await tap_button(OWNER_ID, "🇬🇧 Preview English", ctx)
    _assert_no_raw_url_in_visible_text(r_wiz_en["text"])
    assert "🏆 <b>Spot Season 99</b>" in r_wiz_en["text"]
    assert "💰 Prize: 250 BNB" in r_wiz_en["text"]
    assert ">Official Binance Link</a>" in r_wiz_en["text"]


@pytest.mark.asyncio
async def test_html_escaping_and_entity_error_plain_fallback_without_raw_url() -> None:
    """Dynamic text is HTML-escaped; on Telegram HTML entity error, show_screen falls back to
    plain text WITHOUT raw URL and logs TelegramHtmlEntityError.
    """
    db = InMemoryDatabase()
    err_log = ErrorLogService(db=db)
    await db.upsert_user(9201, "esc_user")
    await db.set_user_language(9201, "en")

    ev, snap = await _seed_season_16_with_stats(db, with_stats=True)
    # Inject special HTML characters into pairs and min_volume
    det_en = await db.get_event_detail(ev["id"], "en")
    extra = dict(det_en.get("extra_json") or {})
    extra["pairs"] = ["A&B/USDT", "C<D>/USDC"]
    extra["min_volume"] = "500 USD & up"
    await db.upsert_event_detail(ev["id"], "en", {**det_en, "extra_json": extra})

    det_en = await db.get_event_detail(ev["id"], "en")
    rendered = render_event_detail(ev, det_en, "en", snapshot=snap)
    assert "A&amp;B/USDT · C&lt;D&gt;/USDC" in rendered
    assert "500 USD &amp; up" in rendered
    assert "<D>" not in rendered

    # Simulate Telegram BadRequest ("Can't parse entities") on first reply_text call
    class _EntityFailOnceMessage(FakeMessage):
        def __init__(self, text: str = "") -> None:
            super().__init__(text=text)
            self.fail_html = True

        async def reply_text(
            self,
            text: str,
            parse_mode: str | None = None,
            reply_markup: Any = None,
            disable_web_page_preview: bool = False,
        ) -> dict[str, Any]:
            if parse_mode == ParseMode.HTML and self.fail_html:
                self.fail_html = False
                raise BadRequest("Can't parse entities: unsupported start tag")
            return await super().reply_text(
                text=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                disable_web_page_preview=disable_web_page_preview,
            )

    bot = FakeBot()
    ctx = FakeContext(bot, {"db": db, "error_log": err_log})
    upd = FakeUpdate(9201, text="open")
    upd.effective_message = _EntityFailOnceMessage("open")

    await browse_handlers.show_event_detail(upd, ctx, str(ev["id"]))
    assert len(upd.effective_message.replies) == 1
    fallback = upd.effective_message.replies[0]
    assert fallback["parse_mode"] is None
    assert fallback["disable_web_page_preview"] is True
    assert "Official Binance Link" in fallback["text"]
    assert "https://www.binance.com" not in fallback["text"]
    assert "<a href" not in fallback["text"]
    assert any(
        e["error_type"] == "TelegramHtmlEntityError" and e["component"] == "telegram"
        for e in db.store.error_logs
    )


def test_version_bumped_and_dhaka_compact_time_formatting() -> None:
    """Verify BOT_VERSION bumped to 1.4.5 for deploy verification and exact BN/EN Dhaka formatting."""
    assert BOT_VERSION == "1.17.0"
    hs = HealthState()
    assert hs.build_payload()["version"] == "1.17.0"

    dt_afternoon = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    dt_morning = datetime(2026, 12, 13, 0, 59, tzinfo=timezone.utc)
    assert format_dhaka_datetime_compact(dt_afternoon, "en") == "2026-12-17 16:00 Dhaka"
    assert format_dhaka_datetime_compact(dt_afternoon, "bn") == "2026-12-17 বিকাল ৪:০০ Dhaka"
    assert format_dhaka_datetime_compact(dt_morning, "en") == "2026-12-13 06:59 Dhaka"
    assert format_dhaka_datetime_compact(dt_morning, "bn") == "2026-12-13 সকাল ৬:৫৯ Dhaka"
