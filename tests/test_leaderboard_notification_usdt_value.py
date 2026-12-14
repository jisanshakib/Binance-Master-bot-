"""Tests for v1.9.2 Leaderboard Notification USDT Value (owner locked 2026-12-14).

Covers:
1. Locked Style A + USDT value in BN & EN for:
   - Leaderboard update notification
   - Final leaderboard update notification
   - Ending countdown alert
   - Event ended summary (when amounts shown)
2. Translated Bengali rank_table_json fallback (BN notification still shows 🎁 + 🔒 + ≈ $).
3. Stale price (is_stale=True) & unavailable price (None) cleanly hide ≈ $ (never invent).
4. Stablecoin reward (USDT/USDC) shows ~$ / $ with ZERO duplicate '≈ $'.
5. Notification never waits for or triggers a price fetch (pure cached read) and main.py keeps
   price_refresh at 240s (< 300s TTL) + startup warmup.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bot.cache import BotCache
from bot.config import BOT_VERSION
from bot.formatting import (
    render_event_ended_notification,
    render_leaderboard_notification_short,
    render_spot_countdown_alert,
    strip_html_to_plain_text,
)
from bot.health import HealthState
from bot.services.events import EventCandidate, EventService
from bot.services.notify import NotificationService
from bot.services.prices import TokenPriceQuote, TokenPriceService
from tests.conftest import FakeBot, InMemoryDatabase

REPO_ROOT = Path(__file__).resolve().parent.parent
USER_BN = 710001
USER_EN = 710002


def _make_spot_event_and_details(
    *,
    token: str = "BNB",
    pool_total: str = "400",
    after_pool: str = "80",
    cap_text: str = "0.1",
    bn_translated_rank_table: bool = False,
) -> tuple[EventCandidate, dict[str, Any]]:
    start_at = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    end_at = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    stamp_utc = datetime(2026, 12, 13, 16, 59, tzinfo=timezone.utc)  # রাত ১০:৫৯ Dhaka

    en_rank_table = [
        {"rank_range": "1-1000", "reward": f"{int(Decimal(pool_total) - Decimal(after_pool))} {token}", "amount": str(int(Decimal(pool_total) - Decimal(after_pool))), "token": token, "note": ""},
        {
            "rank_range": "All remaining eligible",
            "reward": f"{after_pool} {token}",
            "amount": after_pool,
            "token": token,
            "note": f"proportional share capped at {cap_text} {token} per user",
        },
    ]
    bn_rank_table = (
        [
            {"rank_range": "১-১০০০", "reward": f"{int(Decimal(pool_total) - Decimal(after_pool))} {token}", "amount": str(int(Decimal(pool_total) - Decimal(after_pool))), "token": token, "note": ""},
            {
                "rank_range": "অবশিষ্ট সকল যোগ্য অংশগ্রহণকারী",
                "reward": f"{after_pool} {token}",
                "amount": after_pool,
                "token": token,
                "note": f"সর্বোচ্চ {cap_text} {token}",
            },
        ]
        if bn_translated_rank_table
        else en_rank_table
    )
    after_meta = {
        "after_1000_count": 738,
        "after_1000_total_volume": "487976",
        "ranked_total": 1738,
        "binance_updated_at": stamp_utc.isoformat(),
        "source": "growth_paas",
    }
    cand = EventCandidate(
        source="binance_announcement",
        source_event_id=f"spot-usdt-{token}-{bn_translated_rank_table}",
        event_type="spot_tournament",
        start_at=start_at,
        end_at=end_at,
        prize_pool_text=f"{pool_total} {token}",
        prize_pool_amount=Decimal(pool_total),
        prize_token=token,
        official_url="https://www.binance.com/en/support/announcement/detail/spot-s16-usdt",
        detail_en={
            "title": "Binance Spot Trading Tournament Season 16",
            "short_title": "Spot Tournament S16",
            "how_to_join": "Join and trade.",
            "reward_text": f"{pool_total} {token}",
            "rank_table_json": en_rank_table,
            "extra_json": {
                "season": "Season 16",
                "pairs": [f"{token}/USDT"],
                "min_volume": "$500",
                "leaderboard_after_1000": dict(after_meta),
            },
        },
        detail_bn={
            "title": "বাইন্যান্স স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬",
            "short_title": "স্পট টুর্নামেন্ট S16",
            "how_to_join": "জয়েন করুন।",
            "reward_text": f"{pool_total} {token}",
            "rank_table_json": bn_rank_table,
            "extra_json": {
                "season": "Season 16",
                "pairs": [f"{token}/USDT"],
                "min_volume": "$500",
                "leaderboard_after_1000": dict(after_meta),
            },
        },
    )
    return cand, after_meta


@pytest.mark.asyncio
async def test_locked_style_a_usdt_value_bn_en_regular_final_countdown_and_ended_with_bn_translation() -> None:
    """Verify BN & EN fixtures for leaderboard update, final update, countdown, and ended summary — including translated BN rank table!"""
    assert BOT_VERSION == "1.17.0"
    assert HealthState().build_payload()["version"] == "1.17.0"

    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.upsert_user(USER_BN, "u_bn")
    await db.set_user_language(USER_BN, "bn")
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")

    # 80 BNB / $487,976 * 1000 = 0.16394248... BNB; at $902.75/BNB -> $148.00, Cap 0.1 BNB -> $90.28
    price_svc = TokenPriceService(http_client=None, cache=cache)
    price_svc.set_quote("BNB", Decimal("902.75"), fetched_at=datetime.now(timezone.utc))

    notifier = NotificationService(db=db, bot=bot, cache=cache, price_service=price_svc)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    cand, _ = _make_spot_event_and_details(bn_translated_rank_table=True)
    ev, _ = await svc.ingest_candidate(cand, now_utc=datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc), notify=False)
    assert ev is not None

    stamp_utc = datetime(2026, 12, 13, 16, 59, tzinfo=timezone.utc)  # রাত ১০:৫৯ Dhaka / 22:59 Dhaka

    # 1. Regular Leaderboard Update (BN + EN, including translated BN rank table!)
    await notifier.notify_leaderboard_update(
        ev,
        "hash_reg_1",
        [{"rank": 1, "user_masked": "aa***1", "volume": "$500,000", "reward": "4 BNB"}],
        binance_updated_at=stamp_utc,
        after_1000_count=738,
        after_1000_total_volume=Decimal("487976"),
        ranked_total=1738,
        is_final=False,
    )
    bn_reg = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
    en_reg = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)

    assert "🏆 <b>Season 16 লিডারবোর্ড আপডেট</b>" in bn_reg
    assert "👥 Top 1,000-এর পরে: <b>৭৩৮ জন</b>" in bn_reg
    assert "📈 মোট volume: <b>$487,976</b>" in bn_reg
    assert "🎁 প্রতি 1,000 volume-এ: <b>~0.1639 BNB ≈ $148.00</b>" in bn_reg
    assert "🔒 Cap: 0.1 BNB ≈ $90.28" in bn_reg
    assert "🕐 Binance data:" in bn_reg and "22:59 Dhaka" in bn_reg and "Update পেয়েছি" in bn_reg
    assert "📢" in bn_reg
    assert "https://" not in strip_html_to_plain_text(bn_reg)

    assert "🏆 <b>Season 16 Leaderboard Updated</b>" in en_reg
    assert "👥 After Top 1,000: <b>738 users</b>" in en_reg
    assert "📈 Total volume: <b>$487,976</b>" in en_reg
    assert "🎁 Per 1,000 volume: <b>~0.1639 BNB ≈ $148.00</b>" in en_reg
    assert "🔒 Cap: 0.1 BNB ≈ $90.28" in en_reg
    assert "🕐 Binance data:" in en_reg and "22:59 Dhaka" in en_reg and "Received" in en_reg
    assert "📢" in en_reg

    # 2. Final Leaderboard Update (BN + EN)
    bot.sent_messages.clear()
    await notifier.notify_leaderboard_update(
        ev,
        "hash_final_1",
        [{"rank": 1, "user_masked": "aa***1", "volume": "$500,000", "reward": "4 BNB"}],
        binance_updated_at=stamp_utc,
        after_1000_count=738,
        after_1000_total_volume=Decimal("487976"),
        ranked_total=1738,
        is_final=True,
    )
    bn_fin = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
    en_fin = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    assert "🏆 <b>Season 16 Final Leaderboard Update</b>" in bn_fin
    assert "🎁 প্রতি 1,000 volume-এ: <b>~0.1639 BNB ≈ $148.00</b>" in bn_fin
    assert "🔒 Cap: 0.1 BNB ≈ $90.28" in bn_fin
    assert "🎁 Per 1,000 volume: <b>~0.1639 BNB ≈ $148.00</b>" in en_fin
    assert "🔒 Cap: 0.1 BNB ≈ $90.28" in en_fin

    # 3. Ending Countdown (BN + EN)
    bot.sent_messages.clear()
    await notifier.notify_spot_countdown(
        ev, 60, now_utc=datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)
    )
    bn_cd = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
    en_cd = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    assert "≈ $148.00" in bn_cd and "🔒 Cap: 0.1 BNB ≈ $90.28" in bn_cd
    assert "≈ $148.00" in en_cd and "🔒 Cap: 0.1 BNB ≈ $90.28" in en_cd

    # 4. Event Ended Summary (BN + EN — shows ≈ $ on prize pool AND final per-1,000 / cap amounts!)
    bot.sent_messages.clear()
    await notifier.notify_event_ended(ev, now_utc=datetime(2026, 12, 16, 10, 1, tzinfo=timezone.utc))
    bn_end = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_BN)
    en_end = next(m["text"] for m in bot.sent_messages if m["chat_id"] == USER_EN)
    assert "💰 প্রাইজ পুল: <b>400 BNB ≈ $361,100.00</b>" in bn_end
    assert "🎁 প্রতি 1,000 volume-এ: <b>~0.1639 BNB ≈ $148.00</b>" in bn_end
    assert "🔒 Cap: 0.1 BNB ≈ $90.28" in bn_end
    assert "💰 Prize Pool: <b>400 BNB ≈ $361,100.00</b>" in en_end
    assert "🎁 Per 1,000 volume: <b>~0.1639 BNB ≈ $148.00</b>" in en_end
    assert "🔒 Cap: 0.1 BNB ≈ $90.28" in en_end


@pytest.mark.asyncio
async def test_stale_price_hides_usd_and_stablecoin_has_zero_duplicate_usd() -> None:
    """Verify stale/missing price hides ≈ $ across all 4 alert types, and stablecoin never duplicates $."""
    db = InMemoryDatabase()
    svc = EventService(db=db)
    cand_bnb, _ = _make_spot_event_and_details(token="BNB")
    ev_bnb, _ = await svc.ingest_candidate(cand_bnb, now_utc=datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc), notify=False)
    det_bnb_en = await db.get_event_detail(ev_bnb["id"], "en")
    det_bnb_bn = await db.get_event_detail(ev_bnb["id"], "bn")
    assert ev_bnb is not None and det_bnb_en is not None and det_bnb_bn is not None

    stale_q = TokenPriceQuote(
        token="BNB",
        symbol="BNBUSDT",
        price_usdt=Decimal("902.75"),
        fetched_at=datetime.now(timezone.utc) - timedelta(hours=2),
        is_stable=False,
        is_stale=True,
        source="binance_gcp",
    )
    stamp_utc = datetime(2026, 12, 13, 16, 59, tzinfo=timezone.utc)

    for q in (stale_q, None):
        reg = render_leaderboard_notification_short(
            ev_bnb, det_bnb_bn, "bn", binance_updated_at=stamp_utc,
            after_1000_count=738, after_1000_total_volume=Decimal("487976"),
            ranked_total=1738, price_quote=q,
        )
        fin = render_leaderboard_notification_short(
            ev_bnb, det_bnb_en, "en", binance_updated_at=stamp_utc,
            after_1000_count=738, after_1000_total_volume=Decimal("487976"),
            ranked_total=1738, price_quote=q, is_final=True,
        )
        cd = render_spot_countdown_alert(ev_bnb, det_bnb_en, "en", 60, price_quote=q)
        end = render_event_ended_notification(ev_bnb, det_bnb_en, "en", price_quote=q)
        for msg in (reg, fin, cd, end):
            assert "≈ $" not in msg
            assert "BNB" in msg

    # Stablecoin reward (USDT): shows ~$ / $ with ZERO duplicate '≈ $'!
    cand_usdt, _ = _make_spot_event_and_details(
        token="USDT", pool_total="50000", after_pool="10000", cap_text="500"
    )
    ev_u, _ = await svc.ingest_candidate(cand_usdt, now_utc=datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc), notify=False)
    det_u_en = await db.get_event_detail(ev_u["id"], "en")
    det_u_bn = await db.get_event_detail(ev_u["id"], "bn")
    assert ev_u is not None and det_u_en is not None and det_u_bn is not None

    stable_q = TokenPriceQuote(
        token="USDT", symbol=None, price_usdt=Decimal("1"),
        fetched_at=datetime.now(timezone.utc), is_stable=True, is_stale=False, source="stablecoin",
    )
    for msg in (
        render_leaderboard_notification_short(
            ev_u, det_u_bn, "bn", binance_updated_at=stamp_utc,
            after_1000_count=738, after_1000_total_volume=Decimal("487976"),
            ranked_total=1738, price_quote=stable_q,
        ),
        render_leaderboard_notification_short(
            ev_u, det_u_en, "en", binance_updated_at=stamp_utc,
            after_1000_count=738, after_1000_total_volume=Decimal("487976"),
            ranked_total=1738, price_quote=stable_q, is_final=True,
        ),
        render_event_ended_notification(ev_u, det_u_en, "en", price_quote=stable_q),
    ):
        assert "≈ $" not in msg
        assert "$20.49" in msg
        assert "🔒 Cap: $500" in msg


@pytest.mark.asyncio
async def test_notification_never_waits_for_price_fetch_and_main_keeps_cache_fresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Notifications must use last cached price immediately (ZERO refresh_tokens calls) and main.py keeps refresh < 300s TTL."""
    main_src = (REPO_ROOT / "bot" / "main.py").read_text(encoding="utf-8")
    assert "seconds=240" in main_src
    assert 'id="price_refresh"' in main_src
    assert "startup_price_warmup_task" in main_src

    db = InMemoryDatabase()
    bot = FakeBot()
    await db.upsert_user(USER_EN, "u_en")
    await db.set_user_language(USER_EN, "en")

    refresh_calls = 0

    async def _fail_if_called(*args: Any, **kwargs: Any) -> Any:
        nonlocal refresh_calls
        refresh_calls += 1
        raise AssertionError("Notification must NEVER trigger or wait on price refresh!")

    price_svc = TokenPriceService(http_client=None)
    price_svc.set_quote("BNB", Decimal("902.75"), fetched_at=datetime.now(timezone.utc))
    monkeypatch.setattr(price_svc, "refresh_tokens", _fail_if_called)

    notifier = NotificationService(db=db, bot=bot, price_service=price_svc)
    svc = EventService(db=db, notifier=notifier)
    cand, _ = _make_spot_event_and_details()
    ev, _ = await svc.ingest_candidate(cand, now_utc=datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc), notify=False)
    assert ev is not None

    await notifier.notify_leaderboard_update(
        ev,
        "hash_no_wait",
        [{"rank": 1, "user_masked": "aa***1", "volume": "$500,000", "reward": "4 BNB"}],
        binance_updated_at=datetime(2026, 12, 13, 16, 59, tzinfo=timezone.utc),
        after_1000_count=738,
        after_1000_total_volume=Decimal("487976"),
        ranked_total=1738,
    )
    assert refresh_calls == 0
    assert len(bot.sent_messages) == 1
    assert "≈ $148.00" in bot.sent_messages[0]["text"]
