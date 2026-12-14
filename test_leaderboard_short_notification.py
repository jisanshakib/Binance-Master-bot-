"""Tests for revised <=5-line short leaderboard notification card, HTML hyperlinks & entity fallback."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from telegram.error import BadRequest

from bot.cache import BotCache
from bot.checkers.leaderboard import (
    GROWTH_PAAS_SUMMARY_URL,
    LeaderboardChecker,
    clear_after_1000_cache,
)
from bot.formatting import (
    format_dhaka_time_short,
    format_official_hyperlink,
    render_event_detail,
    render_leaderboard_notification_short,
    strip_html_to_plain_text,
)
from bot.handlers import browse as browse_handlers
from bot.services.error_log import ErrorLogService
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
)

OWNER_ID = 930001
USER_EN = 930010
USER_BN = 930011
USER_OFF = 930012
NOW = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)
OFFICIAL_URL = "https://www.binance.com/en/support/announcement/detail/spot-s16-very-long-announcement-slug-2026"


def _spot_event_and_details(
    *,
    season: str = "Season 16",
    title_en: str = "Binance Spot Trading Tournament Season 16 — Trade ETH/USDC & SIGN/USDT to Share 400 BNB",
    official_url: str = OFFICIAL_URL,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    extra = {
        "season": season,
        "pairs": ["ETH/USDC", "SIGN/USDT"],
        "min_volume": "500 USD",
        "proportional_pool_amount": "80",
        "proportional_pool_token": "BNB",
        "proportional_cap_per_user": "0.1",
        "leaderboard_resource_id": 100048970,
        "leaderboard_resource_id_verified": True,
    }
    ev = {
        "id": "00000000-0000-0000-0000-000000000099",
        "event_type": "spot_tournament",
        "status": "running",
        "start_at": NOW - timedelta(days=3),
        "end_at": NOW + timedelta(days=4),
        "prize_pool_text": "400 BNB",
        "prize_pool_amount": Decimal("400"),
        "prize_token": "BNB",
        "official_url": official_url,
        "updated_at": NOW,
    }
    ranks = [
        {"rank_range": "1st-1000th", "reward": "320 BNB", "amount": "320", "token": "BNB", "note": ""},
        {
            "rank_range": "Remaining eligible",
            "reward": "80 BNB",
            "amount": "80",
            "token": "BNB",
            "note": "proportional, capped at 0.1 BNB",
        },
    ]
    det_en = {
        "title": title_en,
        "short_title": "Spot Tournament S16",
        "how_to_join": "1. Join\n2. Trade",
        "rank_table_json": ranks,
        "extra_json": dict(extra),
    }
    det_bn = {
        "title": "বাইন্যান্স স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬ — ৪০০ BNB প্রাইজ পুল",
        "short_title": "স্পট টুর্নামেন্ট S16",
        "how_to_join": "১. যোগ দিন\n২. ট্রেড করুন",
        "rank_table_json": ranks,
        "extra_json": dict(extra),
    }
    return ev, det_en, det_bn


def test_short_leaderboard_card_exact_bn_and_en_format_stats_no_raw_url_no_top1() -> None:
    """Verify exact <=5-line EN and BN card format, Decimal comma stats, Dhaka time, and zero raw URL."""
    clear_after_1000_cache()
    ev, det_en, det_bn = _spot_event_and_details()
    # 01:59 UTC == 07:59 Asia/Dhaka -> EN: "07:59 Dhaka", BN: "সকাল ৭:৫৯ Dhaka"
    upd_utc = datetime(2026, 12, 13, 1, 59, 59, tzinfo=timezone.utc)
    # 80 / 227253 * 1000 = 0.352030556... -> ~0.352 BNB (cap 0.1)
    vol = Decimal("227253.18")

    en_html = render_leaderboard_notification_short(
        ev,
        det_en,
        "en",
        binance_updated_at=upd_utc,
        received_at=upd_utc,
        after_1000_count=485,
        after_1000_total_volume=vol,
        ranked_total=1485,
        now_utc=upd_utc,
    )
    en_lines = en_html.splitlines()
    assert en_lines == [
        "🏆 <b>Season 16 Leaderboard Updated</b>",
        "🟢 Ends in 4d 4h 0m · Ends 17 Dec 12:00",
        "",
        "👥 After Top 1,000: <b>485 users</b>",
        "📈 Total volume: <b>$227,253</b>",
        "🎁 Per 1,000 volume: <b>~0.352 BNB</b>",
        "🔒 Cap: 0.1 BNB",
        "",
        "🕐 Binance data: 07:59 Dhaka · Received 07:59",
        f'📢 <a href="{OFFICIAL_URL}">Official Link</a>',
    ]

    # Visible text (HTML stripped) has ZERO raw URL, ZERO long title, ZERO Top 1, ZERO tier cutoffs/end date
    en_visible = strip_html_to_plain_text(en_html)
    assert "https://" not in en_visible
    assert "spot-s16-very-long" not in en_visible
    assert "ETH/USDC" not in en_visible
    assert "Open this event" not in en_visible
    assert "new Top 1" not in en_visible
    assert "E+" not in en_visible and "e+" not in en_visible

    bn_html = render_leaderboard_notification_short(
        ev,
        det_bn,
        "bn",
        binance_updated_at=upd_utc,
        received_at=upd_utc,
        after_1000_count=485,
        after_1000_total_volume=vol,
        ranked_total=1485,
        now_utc=upd_utc,
    )
    bn_lines = bn_html.splitlines()
    assert bn_lines == [
        "🏆 <b>Season 16 লিডারবোর্ড আপডেট</b>",
        "🟢 শেষ হতে বাকি ৪ দিন ৪ ঘণ্টা ০ মিনিট · শেষ ১৭ ডিসেম্বর দুপুর ১২:০০",
        "",
        "👥 Top 1,000-এর পরে: <b>৪৮৫ জন</b>",
        "📈 মোট volume: <b>$227,253</b>",
        "🎁 প্রতি 1,000 volume-এ: <b>~0.352 BNB</b>",
        "🔒 Cap: 0.1 BNB",
        "",
        "🕐 Binance data: 07:59 Dhaka · Update পেয়েছি 07:59-এ",
        f'📢 <a href="{OFFICIAL_URL}">অফিসিয়াল লিংক</a>',
    ]
    assert "https://" not in strip_html_to_plain_text(bn_html)


def test_short_card_unavailable_after_1000_uses_single_honest_line_and_html_escaping() -> None:
    """Unavailable after-1,000 data replaces the stat block with one honest line; HTML escaped safely."""
    clear_after_1000_cache()
    ev, det_en, det_bn = _spot_event_and_details(
        season="<b>Special & Promo</b>",
        official_url="https://evil.example.com/phish",  # Non-Binance URL must NOT become href!
    )
    upd_utc = datetime(2026, 12, 13, 14, 15, 0, tzinfo=timezone.utc)  # 20:15 Dhaka -> রাত ৮:১৫ Dhaka

    en_html = render_leaderboard_notification_short(
        ev, det_en, "en", binance_updated_at=upd_utc, received_at=upd_utc, now_utc=upd_utc
    )
    en_lines = en_html.splitlines()
    assert en_lines == [
        "🏆 <b>&lt;b&gt;Special &amp; Promo&lt;/b&gt; Leaderboard Updated</b>",
        "🟢 Ends in 3d 15h 45m · Ends 17 Dec 12:00",
        "",
        "👥 After Top 1,000: not published yet",
        "",
        "🕐 Binance data: 20:15 Dhaka · Received 20:15",
        "📢 Official Link",
    ]
    assert "evil.example.com" not in en_html

    bn_html = render_leaderboard_notification_short(
        ev, det_bn, "bn", binance_updated_at=upd_utc, received_at=upd_utc, now_utc=upd_utc
    )
    bn_lines = bn_html.splitlines()
    assert bn_lines == [
        "🏆 <b>&lt;b&gt;Special &amp; Promo&lt;/b&gt; লিডারবোর্ড আপডেট</b>",
        "🟢 শেষ হতে বাকি ৩ দিন ১৫ ঘণ্টা ৪৫ মিনিট · শেষ ১৭ ডিসেম্বর দুপুর ১২:০০",
        "",
        "👥 Top 1,000-এর পরে: এখনো প্রকাশিত হয়নি",
        "",
        "🕐 Binance data: 20:15 Dhaka · Update পেয়েছি 20:15-এ",
        "📢 অফিসিয়াল লিংক",
    ]

    # Also verify under_1000 honest line
    ev_ok, det_en_ok, _ = _spot_event_and_details()
    under_html = render_leaderboard_notification_short(
        ev_ok, det_en_ok, "en", binance_updated_at=upd_utc, ranked_total=420
    )
    assert "👥 After Top 1,000: not yet (<b>420</b> ranked)" in under_html
    assert format_dhaka_time_short(datetime(2026, 12, 13, 8, 5, tzinfo=timezone.utc), "bn") == "দুপুর ২:০৫ Dhaka"


@pytest.mark.asyncio
async def test_html_entity_error_falls_back_to_plain_text_without_raw_url_and_logs_error() -> None:
    """If Telegram raises HTML entity BadRequest, notifier retries plain text with NO raw URL and logs it."""
    db = InMemoryDatabase()
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")

    class EntityFailOnceBot(FakeBot):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
            self.attempts += 1
            if kwargs.get("parse_mode") is not None:
                raise BadRequest("Can't parse entities: unsupported start tag")
            return await super().send_message(chat_id, text, **kwargs)

    bot = EntityFailOnceBot()
    err_svc = ErrorLogService(db=db, bot=FakeBot(), owner_telegram_id=OWNER_ID, secrets=())
    notifier = NotificationService(db=db, bot=bot, error_log=err_svc)
    svc = EventService(db=db, notifier=notifier)

    ev, det_en, det_bn = _spot_event_and_details()
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s16-entity-fb",
        event_type="spot_tournament",
        start_at=ev["start_at"],
        end_at=ev["end_at"],
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url=OFFICIAL_URL,
        detail_en=det_en,
        detail_bn=det_bn,
    )
    created, _ = await svc.ingest_candidate(cand, now_utc=NOW, notify=False)

    sent, failed = await notifier.notify_leaderboard_update(
        created,
        "hash_entity_test",
        [{"rank": 1, "user_masked": "wh***1", "volume": "$999,999", "reward": "4 BNB"}],
        binance_updated_at=datetime(2026, 12, 13, 1, 59, 59, tzinfo=timezone.utc),
        after_1000_count=485,
        after_1000_total_volume=Decimal("227253"),
        ranked_total=1485,
    )
    assert sent == 1 and failed == 0
    assert bot.attempts == 2
    delivered = bot.sent_messages[0]
    assert delivered.get("parse_mode") is None
    assert delivered.get("disable_web_page_preview") is True
    assert "https://" not in delivered["text"]
    assert "wh***1" not in delivered["text"]
    assert "📢 Official Link" in delivered["text"]
    assert len(delivered["text"].splitlines()) in (9, 10)
    assert any(e["error_type"] == "TelegramHtmlEntityError" for e in db.store.error_logs)


@pytest.mark.asyncio
async def test_auto_probe_and_manual_update_send_identical_short_template_once_per_hash() -> None:
    """Automatic 5-min probe and manual Update Leaderboard emit the EXACT same short card,
    once per hash change, opted-in users only, preserving user keyboards."""
    clear_after_1000_cache()
    db = InMemoryDatabase()
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    await db.upsert_user(USER_OFF, "u_off")
    await db.set_user_language(USER_OFF, "en")
    await db.set_user_notifications(USER_OFF, False)

    # Save custom user keyboard so we can verify it is preserved untouched
    await db.save_user_session(
        USER_EN,
        screen="ev_detail",
        language="en",
        button_map={"🔄 Refresh": {"action": "ev_ref"}},
        keyboard_rows=[["🔄 Refresh", "🏠 Main Menu"]],
        state_json={},
    )

    bot = FakeBot()
    cache = BotCache()
    notifier = NotificationService(db=db, bot=bot, cache=cache)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    ev_tpl, det_en, det_bn = _spot_event_and_details()
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s16-auto-manual",
        event_type="spot_tournament",
        start_at=ev_tpl["start_at"],
        end_at=ev_tpl["end_at"],
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url=OFFICIAL_URL,
        leaderboard_url=f"{GROWTH_PAAS_SUMMARY_URL}?resourceId=100048970",
        detail_en=det_en,
        detail_bn=det_bn,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW, notify=False)

    t_state = {
        "total": 1100,
        "updated_ms": int(datetime(2026, 12, 13, 1, 59, 59, tzinfo=timezone.utc).timestamp() * 1000),
    }

    class StubHttp:
        async def post_json(self, _u: str, json_body: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            rid = int((json_body or {})["resourceId"])
            p = int((json_body or {})["pageIndex"])
            sz = int((json_body or {})["pageSize"])
            total = t_state["total"]
            start = (p - 1) * sz + 1
            end = min(total, p * sz)
            rows = [
                {
                    "optInId": f"o_{rid}_{s}",
                    "sequence": s,
                    "nickName": f"topSecretUser_{s}",
                    "tradingVolume": "2000.00" if s > 1000 else f"{500000 - s * 100:.2f}",
                    "rewardCount": "1",
                    "resourceId": rid,
                }
                for s in range(start, end + 1)
            ]
            return {
                "success": True,
                "data": {
                    "eligibleUserCount": total,
                    "updatedTime": t_state["updated_ms"],
                    "resourceSummaryList": {"total": total, "data": rows},
                },
            }

    async def _noop(_s: float) -> None:
        return None

    lb = LeaderboardChecker(
        StubHttp(), db, notifier=notifier, cache=cache, sleep_fn=_noop, page_delay_range=(0.0, 0.0)
    )

    # 1. Auto probe update
    assert await lb.probe_event(ev, now_utc=NOW) == "updated"
    assert len(bot.sent_messages) == 1
    assert bot.sent_messages[0]["chat_id"] == USER_EN  # USER_OFF skipped!
    auto_msg = bot.sent_messages[0]["text"]
    assert bot.sent_messages[0]["disable_web_page_preview"] is True
    # Keyboard preserved!
    kb_rows = [[b.text for b in r] for r in bot.sent_messages[0]["reply_markup"].keyboard]
    assert kb_rows == [["🔄 Refresh", "🏠 Main Menu"]]

    # 2. Manual update with SAME data -> once-per-hash, ZERO duplicate notifications!
    res_same = await lb.manual_update_event(ev, bypass_cooldown=True)
    assert res_same["changed"] is False
    assert len(bot.sent_messages) == 1

    # 3. Manual update with CHANGED data -> same exact 5-line short template!
    t_state["total"] = 1200
    t_state["updated_ms"] = int(datetime(2026, 12, 13, 2, 59, 59, tzinfo=timezone.utc).timestamp() * 1000)
    res_manual = await lb.manual_update_event(ev, bypass_cooldown=True)
    assert res_manual["changed"] is True
    assert len(bot.sent_messages) == 2
    manual_msg = bot.sent_messages[1]["text"]

    # Compare structural shape of auto_msg and manual_msg (identical Style A template with countdown + time clarity!)
    for msg in (auto_msg, manual_msg):
        lines = msg.splitlines()
        assert len(lines) in (10, 11)
        assert lines[0] == "🏆 <b>Season 16 Leaderboard Updated</b>"
        assert lines[1].startswith("🟢 Ends in ") and " · Ends " in lines[1]
        assert lines[2] == ""
        assert lines[3].startswith("👥 After Top 1,000: <b>")
        assert lines[4].startswith("📈 Total volume: <b>$")
        assert lines[5].startswith("🎁 Per 1,000 volume: <b>~")
        assert lines[6].startswith("🔒 Cap: ")
        assert lines[7] == ""
        assert lines[8].startswith("🕐 Binance data: ") and "Dhaka · Received " in lines[8]
        assert lines[-1] == f'📢 <a href="{OFFICIAL_URL}">Official Link</a>'
        assert "topSecretUser_" not in msg
        assert "https://" not in strip_html_to_plain_text(msg)


@pytest.mark.asyncio
async def test_other_user_facing_messages_use_short_hyperlinks_not_raw_urls() -> None:
    """Audit: new_event, ending_soon, ended notifications, all 5 detail templates & Official Page tap
    all use short hyperlink text with zero raw long URLs in visible text."""
    db = InMemoryDatabase()
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")
    bot = FakeBot()
    notifier = NotificationService(db=db, bot=bot)
    svc = EventService(db=db, notifier=notifier)

    ev_tpl, det_en, det_bn = _spot_event_and_details()
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id="spot-s16-url-audit",
        event_type="spot_tournament",
        start_at=ev_tpl["start_at"],
        end_at=ev_tpl["end_at"],
        prize_pool_text="400 BNB",
        prize_pool_amount=Decimal("400"),
        prize_token="BNB",
        official_url=OFFICIAL_URL,
        detail_en=det_en,
        detail_bn=det_bn,
    )
    ev, _ = await svc.ingest_candidate(cand, now_utc=NOW, notify=True)
    await notifier.notify_ending_soon(ev)
    await notifier.notify_event_ended(ev)

    assert len(bot.sent_messages) == 3
    for sent in bot.sent_messages:
        assert f'<a href="{OFFICIAL_URL}">Official Binance Link</a>' in sent["text"]
        assert "https://" not in strip_html_to_plain_text(sent["text"])

    # Official Page button handler in browse.py
    ctx = FakeContext(bot, {"db": db, "cache": BotCache()})
    u = FakeUpdate(USER_EN)
    await browse_handlers.show_event_official_link(u, ctx, ev["id"])
    off_reply = u.effective_message.replies[-1]
    assert f'<a href="{OFFICIAL_URL}">Official Binance Link</a>' in off_reply["text"]
    assert "https://" not in strip_html_to_plain_text(off_reply["text"])
    assert off_reply["disable_web_page_preview"] is True

    # Spot detail card
    card = render_event_detail(ev, det_en, "en")
    assert f'<a href="{OFFICIAL_URL}">Official Binance Link</a>' in card
    assert "https://" not in strip_html_to_plain_text(card)
    assert format_official_hyperlink(OFFICIAL_URL, "bn") == f'📢 <a href="{OFFICIAL_URL}">অফিসিয়াল Binance লিংক</a>'
