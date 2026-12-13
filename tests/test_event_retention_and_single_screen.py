"""Comprehensive verification suite for v1.11.0:
1. 20-day event retention (19/20/21-day boundaries, running long events kept, cascade, audit log, anti-resurrection).
2. Persistent single-screen navigation (replace/edit-in-place/delete, notifications preserved, 48h limit,
   restart-safe persistence, rapid taps & rate-limit cleanup, wizard/calculator/admin panels, BN + EN).
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from telegram import ReplyKeyboardMarkup

from bot.cache import BotCache
from bot.checkers.alpha import AlphaChecker
from bot.checkers.announcements import AnnouncementChecker
from bot.checkers.web3 import Web3Checker
from bot.config import BOT_VERSION, EVENT_RETENTION_DAYS
from bot.handlers import admin as admin_handlers
from bot.handlers import browse as browse_handlers
from bot.handlers import start as start_handlers
from bot.health import HealthState
from bot.i18n import BTN_LANG_BN, BTN_LANG_EN, t
from bot.security import RateLimiter
from bot.services.events import EventCandidate, EventService, is_past_retention_window
from bot.services.notify import NotificationService
from bot.ui import show_screen
from tests.conftest import (
    FakeBot,
    FakeContext,
    FakeUpdate,
    InMemoryDatabase,
    InMemoryStore,
    extract_button_texts,
    tap_button,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
NOW_REF = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
OWNER_ID = 99001


def _make_spot_candidate(
    source_event_id: str,
    *,
    start_at: datetime,
    end_at: datetime,
    title: str = "BNB Spot Trading Tournament",
    is_manual: bool = False,
    prize: str = "400 BNB",
) -> EventCandidate:
    return EventCandidate(
        source="manual" if is_manual else "binance_announcement",
        source_event_id=source_event_id,
        event_type="spot_tournament",
        start_at=start_at,
        end_at=end_at,
        prize_pool_text=prize,
        prize_pool_amount=Decimal(prize.split()[0]),
        prize_token=prize.split()[1],
        official_url=f"https://www.binance.com/en/support/announcement/detail/{source_event_id}",
        detail_en={
            "title": title,
            "short_title": title[:26],
            "how_to_join": "Join and trade BNB/USDT.",
            "reward_text": prize,
            "rank_table_json": [
                {"rank_range": "1-1000", "reward": prize, "amount": prize.split()[0], "token": prize.split()[1]}
            ],
            "extra_json": {
                "pairs": ["BNB/USDT"],
                "min_volume": "500 USD",
                "leaderboard_after_1000": {
                    "after_1000_count": 200,
                    "after_1000_total_volume": "100000",
                    "reward_per_1000_usd": "0.8",
                    "proportional_pool": "80",
                    "cap_per_user": "0.5",
                },
            },
        },
        detail_bn={
            "title": f"বাংলা {title}",
            "short_title": f"বাংলা {title[:18]}",
            "how_to_join": "জয়েন করে BNB/USDT ট্রেড করুন।",
            "reward_text": prize,
            "rank_table_json": [
                {"rank_range": "1-1000", "reward": prize, "amount": prize.split()[0], "token": prize.split()[1]}
            ],
            "extra_json": {
                "pairs": ["BNB/USDT"],
                "min_volume": "500 USD",
                "leaderboard_after_1000": {
                    "after_1000_count": 200,
                    "after_1000_total_volume": "100000",
                    "reward_per_1000_usd": "0.8",
                    "proportional_pool": "80",
                    "cap_per_user": "0.5",
                },
            },
        },
        is_manual=is_manual,
    )


# ---------------------------------------------------------------------------
# 1. Event Retention: 19 / 20 / 21-day boundaries, long running kept, cascade & audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_event_retention_boundary_19_20_21_days_cascade_and_audit() -> None:
    assert EVENT_RETENTION_DAYS == 20
    assert is_past_retention_window(NOW_REF - timedelta(days=19), now_utc=NOW_REF) is False
    assert is_past_retention_window(NOW_REF - timedelta(days=20), now_utc=NOW_REF) is True
    assert is_past_retention_window(NOW_REF - timedelta(days=21), now_utc=NOW_REF) is True
    assert is_past_retention_window(NOW_REF + timedelta(days=5), now_utc=NOW_REF) is False
    assert is_past_retention_window(None, now_utc=NOW_REF) is False

    db = InMemoryDatabase()
    cache = BotCache()
    svc = EventService(db=db, cache=cache)

    # 1. Ended 19 days ago -> MUST BE KEPT
    ev19, _ = await svc.ingest_candidate(
        _make_spot_candidate(
            "ended-19d",
            start_at=NOW_REF - timedelta(days=25),
            end_at=NOW_REF - timedelta(days=19),
            title="Ended 19 Days Ago",
        ),
        now_utc=NOW_REF,
        allow_ended=True,
        notify=False,
    )
    # 2. Ended exactly 20 days ago -> MUST BE DELETED
    ev20, _ = await svc.ingest_candidate(
        _make_spot_candidate(
            "ended-20d",
            start_at=NOW_REF - timedelta(days=28),
            end_at=NOW_REF - timedelta(days=20),
            title="Ended 20 Days Ago",
        ),
        now_utc=NOW_REF,
        allow_ended=True,
        notify=False,
    )
    # 3. Ended 21 days ago -> MUST BE DELETED
    ev21, _ = await svc.ingest_candidate(
        _make_spot_candidate(
            "ended-21d",
            start_at=NOW_REF - timedelta(days=30),
            end_at=NOW_REF - timedelta(days=21),
            title="Ended 21 Days Ago",
        ),
        now_utc=NOW_REF,
        allow_ended=True,
        notify=False,
    )
    assert ev19 and ev20 and ev21

    # Attach related rows (snapshots, defi vaults/mints, notifications_log) to ev19 and ev21
    for ev_row in (ev19, ev20, ev21):
        eid = str(ev_row["id"])
        await db.insert_leaderboard_snapshot(eid, f"hash-{eid}", [{"rank": 1}], 100, Decimal("5000"))
        await db.upsert_defi_vault(
            {
                "event_id": eid,
                "chain_id": 1,
                "receipt_token": "0x" + "a" * 40,
                "receipt_decimals": 6,
                "deposit_token": "USDC",
                "min_deposit": Decimal("10"),
                "start_block": 100,
                "last_scanned_block": 200,
            }
        )
        await db.insert_defi_mints_batch(
            eid,
            [{"tx_hash": "0x" + "b" * 64, "log_index": 0, "block_number": 101, "recipient": "0x" + "c" * 40, "amount_raw": 100}],
        )
        await db.log_notification(eid, "new_event", "new_event", 5, 0)

    summary = await svc.run_retention_cleanup(now_utc=NOW_REF)
    assert summary["deleted_events"] == 2
    assert summary["deleted_notifications"] == 2
    assert summary["tombstones_recorded"] == 2

    # 19-day event + all its child rows survived
    assert await db.get_event(ev19["id"]) is not None
    assert await db.get_event_detail(ev19["id"], "en") is not None
    assert await db.get_latest_leaderboard(ev19["id"]) is not None
    assert await db.get_defi_vault(ev19["id"]) is not None
    assert await db.has_notification_been_sent(ev19["id"], "new_event", "new_event") is True

    # 20-day & 21-day events + all child rows safely cascaded
    for dead in (ev20, ev21):
        did = str(dead["id"])
        assert await db.get_event(did) is None
        assert await db.get_event_detail(did, "en") is None
        assert await db.get_event_detail(did, "bn") is None
        assert await db.get_latest_leaderboard(did) is None
        assert await db.get_defi_vault(did) is None
        assert not any(k[0] == did for k in db.store.defi_mints)
        assert not any(str(n.get("event_id")) == did for n in db.store.notifications_log)
        assert await db.is_event_tombstoned("binance_announcement", dead["source_event_id"]) is True

    # Audit log recorded the retention run & deleted count
    retention_audits = [a for a in db.store.audit_log if a["action"] == "event_retention_prune"]
    assert len(retention_audits) == 1
    assert retention_audits[0]["details"]["deleted_count"] == 2
    assert retention_audits[0]["details"]["deleted_notifications"] == 2
    assert retention_audits[0]["details"]["retention_days"] == 20


# ---------------------------------------------------------------------------
# 2. Running Long Event Kept + Admin-Hidden/Manual Rules + Owner-Locked Exemption
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retention_keeps_long_running_event_and_applies_same_rule_to_hidden_and_manual() -> None:
    db = InMemoryDatabase()
    svc = EventService(db=db)

    # Running 90-day event added 80 days ago -> STILL RUNNING, MUST NEVER BE DELETED
    ev_long, _ = await svc.ingest_candidate(
        _make_spot_candidate(
            "long-running-90d",
            start_at=NOW_REF - timedelta(days=80),
            end_at=NOW_REF + timedelta(days=10),
            title="Long Running 90d Campaign",
        ),
        now_utc=NOW_REF,
        notify=False,
    )
    assert ev_long is not None
    # Simulate created_at 80 days ago (retention is based on end_at, NOT add date!)
    db.store.events[str(ev_long["id"])]["created_at"] = NOW_REF - timedelta(days=80)

    # Admin-hidden event ended 21 days ago -> DELETED by same 20-day rule
    ev_hidden, _ = await svc.ingest_candidate(
        _make_spot_candidate(
            "hidden-old-21d",
            start_at=NOW_REF - timedelta(days=30),
            end_at=NOW_REF - timedelta(days=21),
            title="Hidden Old Event",
        ),
        now_utc=NOW_REF,
        allow_ended=True,
        notify=False,
    )
    assert ev_hidden is not None
    await db.update_event_fields(ev_hidden["id"], {"is_hidden": True, "status": "hidden"})

    # Manual event (has default locked_fields like start_at/end_at) ended 21 days ago -> DELETED by same rule
    ev_manual, _ = await svc.ingest_candidate(
        _make_spot_candidate(
            "manual-old-21d",
            start_at=NOW_REF - timedelta(days=30),
            end_at=NOW_REF - timedelta(days=21),
            title="Manual Old Event",
            is_manual=True,
        ),
        now_utc=NOW_REF,
        allow_ended=True,
        notify=False,
    )
    assert ev_manual is not None

    # Owner-locked explicit retention_exempt event ended 25 days ago -> KEPT (documented exemption)
    ev_exempt, _ = await svc.ingest_candidate(
        _make_spot_candidate(
            "owner-exempt-25d",
            start_at=NOW_REF - timedelta(days=35),
            end_at=NOW_REF - timedelta(days=25),
            title="Owner Exempt Archive Event",
        ),
        now_utc=NOW_REF,
        allow_ended=True,
        notify=False,
    )
    assert ev_exempt is not None
    await db.update_event_fields(ev_exempt["id"], {"locked_fields": ["retention_exempt"]})

    res = await svc.run_retention_cleanup(now_utc=NOW_REF)
    assert res["deleted_events"] == 2
    assert await db.get_event(ev_long["id"]) is not None
    assert await db.get_event(ev_exempt["id"]) is not None
    assert await db.get_event(ev_hidden["id"]) is None
    assert await db.get_event(ev_manual["id"]) is None


# ---------------------------------------------------------------------------
# 3. Anti-Resurrection Across Announcements, Alpha, Web3 Checkers & EventService
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_checkers_and_event_service_never_resurrect_tombstoned_or_over_20d_ended_events() -> None:
    db = InMemoryDatabase()
    svc = EventService(db=db)

    # Create & prune an expired announcement event -> creates tombstone for code "tomb-ann-1"
    ev_old, _ = await svc.ingest_candidate(
        _make_spot_candidate(
            "tomb-ann-1",
            start_at=NOW_REF - timedelta(days=30),
            end_at=NOW_REF - timedelta(days=22),
            title="Old Tombstoned Spot Tournament",
        ),
        now_utc=NOW_REF,
        allow_ended=True,
        notify=False,
    )
    assert ev_old is not None
    await svc.run_retention_cleanup(now_utc=NOW_REF)
    assert await db.get_event(ev_old["id"]) is None
    assert await db.is_event_tombstoned("binance_announcement", "tomb-ann-1") is True

    # 1. EventService blocks resurrection of tombstoned event AND blocks brand-new >20d-ended event
    ev_res, act_res = await svc.ingest_candidate(
        _make_spot_candidate(
            "tomb-ann-1",
            start_at=NOW_REF - timedelta(days=30),
            end_at=NOW_REF - timedelta(days=22),
        ),
        now_utc=NOW_REF,
        notify=False,
    )
    assert ev_res is None and act_res == "skipped_tombstoned"

    ev_exp, act_exp = await svc.ingest_candidate(
        _make_spot_candidate(
            "never-seen-25d-old",
            start_at=NOW_REF - timedelta(days=35),
            end_at=NOW_REF - timedelta(days=25),
        ),
        now_utc=NOW_REF,
        notify=False,
    )
    assert ev_exp is None and act_exp == "skipped_expired_retention"
    assert await db.get_event_by_source("binance_announcement", "never-seen-25d-old") is None

    # 2. AnnouncementChecker skips tombstoned article with ZERO detail HTTP fetch,
    #    skips >20d-ended unseen announcement, and STILL ingests a long-running event!
    detail_fetches: dict[str, int] = {}

    class _FakeCMS:
        async def get_json(self, url: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
            if "list" in url:
                if (params or {}).get("catalogId") == 93 and (params or {}).get("pageNo") == 1:
                    return {
                        "data": {
                            "catalogs": [
                                {
                                    "articles": [
                                        {"code": "tomb-ann-1", "title": "BNB Spot Trading Tournament"},
                                        {"code": "old-unseen-25d", "title": "ETH Spot Trading Tournament"},
                                        {"code": "long-live-ann", "title": "SOL Spot Trading Tournament"},
                                    ]
                                }
                            ]
                        }
                    }
                return {"data": {"catalogs": []}}
            code = (params or {}).get("articleCode", "")
            detail_fetches[code] = detail_fetches.get(code, 0) + 1
            if code == "old-unseen-25d":
                return {
                    "data": {
                        "body": (
                            "ETH Spot Trading Tournament. Promotion Period: 2026-11-10 00:00 (UTC) "
                            "to 2026-11-18 23:59 (UTC). Total prize pool: 200 ETH. "
                            "Trade ETH/USDT. 1st Place: 200 ETH."
                        )
                    }
                }
            return {
                "data": {
                    "body": (
                        "SOL Spot Trading Tournament. Promotion Period: 2026-10-01 00:00 (UTC) "
                        "to 2026-12-25 23:59 (UTC). Total prize pool: 500 SOL. "
                        "Trade SOL/USDT. 1st Place: 500 SOL."
                    )
                }
            }

    ann = AnnouncementChecker(_FakeCMS(), svc, db)  # type: ignore[arg-type]
    cands = await ann.discover_candidates(now_utc=NOW_REF)
    assert detail_fetches.get("tomb-ann-1", 0) == 0  # Tombstone skipped BEFORE detail fetch!
    assert [c.source_event_id for c in cands] == ["long-live-ann"]

    # 3. AlphaChecker & Web3Checker skip >20d-ended items and tombstoned items
    await db.record_event_tombstone("binance_alpha", "alpha-tomb-1")
    await db.record_event_tombstone("binance_web3_defi", "defi-tomb-1")
    old_end_ms = int((NOW_REF - timedelta(days=25)).timestamp() * 1000)
    old_start_ms = int((NOW_REF - timedelta(days=30)).timestamp() * 1000)
    live_end_ms = int((NOW_REF + timedelta(days=5)).timestamp() * 1000)
    live_start_ms = int((NOW_REF - timedelta(days=1)).timestamp() * 1000)

    class _FakeAlphaWeb3Http:
        async def get_json(self, url: str, **kwargs: Any) -> dict[str, Any]:
            if "alpha" in url:
                return {
                    "data": [
                        {
                            "id": "alpha-tomb-1",
                            "title": "Tomb Alpha",
                            "startTime": live_start_ms,
                            "endTime": live_end_ms,
                            "detailUrl": "https://www.binance.com/en/alpha/1",
                            "tokenSymbol": "XYZ",
                            "perUserAmount": "100",
                        },
                        {
                            "id": "alpha-old-25d",
                            "title": "Expired Alpha",
                            "startTime": old_start_ms,
                            "endTime": old_end_ms,
                            "detailUrl": "https://www.binance.com/en/alpha/2",
                            "tokenSymbol": "XYZ",
                            "perUserAmount": "100",
                        },
                        {
                            "id": "alpha-live-1",
                            "title": "Live Alpha",
                            "startTime": live_start_ms,
                            "endTime": live_end_ms,
                            "detailUrl": "https://www.binance.com/en/alpha/3",
                            "tokenSymbol": "XYZ",
                            "perUserAmount": "100",
                        },
                    ]
                }
            return {
                "data": [
                    {
                        "campaignId": "defi-tomb-1",
                        "title": "Tomb DeFi",
                        "startTime": live_start_ms,
                        "endTime": live_end_ms,
                        "detailUrl": "https://web3.binance.com/en/defi/1",
                        "rewardPool": "50000 USDC",
                    },
                    {
                        "campaignId": "defi-old-25d",
                        "title": "Expired DeFi",
                        "startTime": old_start_ms,
                        "endTime": old_end_ms,
                        "detailUrl": "https://web3.binance.com/en/defi/2",
                        "rewardPool": "50000 USDC",
                    },
                    {
                        "campaignId": "defi-live-1",
                        "title": "Live DeFi",
                        "startTime": live_start_ms,
                        "endTime": live_end_ms,
                        "detailUrl": "https://web3.binance.com/en/defi/3",
                        "rewardPool": "50000 USDC",
                    },
                ]
            }

    alpha_chk = AlphaChecker(_FakeAlphaWeb3Http(), svc, db)  # type: ignore[arg-type]
    web3_chk = Web3Checker(_FakeAlphaWeb3Http(), svc, db)  # type: ignore[arg-type]
    assert [c.source_event_id for c in await alpha_chk.discover_candidates(now_utc=NOW_REF)] == ["alpha-live-1"]
    assert [c.source_event_id for c in await web3_chk.discover_defi_candidates(now_utc=NOW_REF)] == ["defi-live-1"]


# ---------------------------------------------------------------------------
# 4. Single-Screen Navigation: Replace, Edit-in-Place, BN+EN, Back/Main, Admin & Wizard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_screen_navigation_bn_en_calculator_admin_wizard_and_edit_in_place() -> None:
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    svc = EventService(db=db, cache=cache)
    ev, _ = await svc.ingest_candidate(
        _make_spot_candidate(
            "nav-spot-1",
            start_at=NOW_REF - timedelta(days=1),
            end_at=NOW_REF + timedelta(days=5),
            title="BNB Spot Nav Test",
        ),
        now_utc=NOW_REF,
        notify=False,
    )
    assert ev is not None

    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "event_service": svc,
            "rate_limiter": RateLimiter(max_actions=50, window_seconds=60.0),
        },
    )

    # A. Public user BN + EN full flow: every screen transition deletes the previous bot screen
    uid = 41001
    user_sent_msg_ids: list[int] = []
    bot_screen_ids: list[int] = []

    u_start = FakeUpdate(uid, username="alice", text="/start")
    user_sent_msg_ids.append(u_start.effective_message.message_id)
    await start_handlers.start_command(u_start, ctx)
    bot_screen_ids.append(u_start.effective_message.replies[-1]["message_id"])

    # Pick English -> Main Menu (deletes language prompt)
    r_main = await tap_button(uid, BTN_LANG_EN, ctx, username="alice")
    bot_screen_ids.append(r_main["message_id"])
    assert (uid, bot_screen_ids[0]) in bot.deleted_messages

    # Main Menu -> Binance Internal -> Spot Trading Tournament -> Event Card -> Official Link -> Back -> Main Menu
    sess = await db.get_user_session(uid)
    assert sess is not None
    cat_btn = next(k for k, v in sess["button_map"].items() if v.get("action") == "cat" and "Internal" in k)
    r_cat = await tap_button(uid, cat_btn, ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_cat["message_id"])

    sess = await db.get_user_session(uid)
    assert sess is not None
    sub_btn = next(k for k, v in sess["button_map"].items() if v.get("action") == "sub")
    r_sub = await tap_button(uid, sub_btn, ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_sub["message_id"])

    # Open event card
    sess = await db.get_user_session(uid)
    assert sess is not None
    ev_btn = next(k for k, v in sess["button_map"].items() if v.get("action") == "ev")
    r_card = await tap_button(uid, ev_btn, ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_card["message_id"])

    # Open Calculator input step -> enter volume -> result screen replaces input screen -> Main Menu replaces result
    r_calc_in = await tap_button(uid, t("en", "btn_calc_reward"), ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_calc_in["message_id"])

    r_calc_res = await tap_button(uid, "10000", ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_calc_res["message_id"])

    r_home = await tap_button(uid, t("en", "btn_main_menu"), ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_home["message_id"])

    # Switch to Bengali (BN) -> verify BN navigation also keeps only 1 screen visible
    r_set = await tap_button(uid, t("en", "btn_settings"), ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_set["message_id"])

    r_lang = await tap_button(uid, t("en", "btn_change_lang"), ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_lang["message_id"])

    r_bn_main = await tap_button(uid, BTN_LANG_BN, ctx, username="alice")
    assert (uid, bot_screen_ids[-1]) in bot.deleted_messages
    bot_screen_ids.append(r_bn_main["message_id"])
    assert isinstance(r_bn_main["reply_markup"], ReplyKeyboardMarkup)

    # Every previous bot screen message was deleted; ONLY the latest screen remains live;
    # user's own messages were NEVER deleted!
    deleted_ids = {mid for cid, mid in bot.deleted_messages if cid == uid}
    assert deleted_ids == set(bot_screen_ids[:-1])
    assert bot_screen_ids[-1] not in deleted_ids
    for umid in user_sent_msg_ids:
        assert umid not in deleted_ids

    # B. Explicit edit-in-place when ReplyKeyboard is unchanged (prefer_edit=True),
    #    including silent "Message is not modified" and clean fallback when uneditable
    u_ed = FakeUpdate(uid, text="refresh")
    cur_mid = bot_screen_ids[-1]
    cur_sess = await db.get_user_session(uid)
    assert cur_sess is not None
    await show_screen(
        u_ed,
        ctx,
        screen=cur_sess["screen"],
        text="Updated in-place text",
        rows=cur_sess["keyboard_rows"],
        button_map=cur_sess["button_map"],
        lang="bn",
        prefer_edit=True,
    )
    assert any(e["message_id"] == cur_mid and e["text"] == "Updated in-place text" for e in bot.edited_messages)
    assert cur_mid not in {mid for _, mid in bot.deleted_messages}
    assert u_ed.effective_message.replies == []

    # Fallback to send-new + delete-old if edit fails with BadRequest("Message to edit not found")
    bot.uneditable_ids.add(cur_mid)
    u_fb = FakeUpdate(uid, text="refresh")
    await show_screen(
        u_fb,
        ctx,
        screen=cur_sess["screen"],
        text="Fallback after edit failed",
        rows=cur_sess["keyboard_rows"],
        button_map=cur_sess["button_map"],
        lang="bn",
        prefer_edit=True,
    )
    assert len(u_fb.effective_message.replies) == 1
    assert (uid, cur_mid) in bot.deleted_messages

    # C. Owner/Admin panel + Edit Field input -> bad input error -> valid confirm replaces previous screen
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    u_adm = FakeUpdate(OWNER_ID, username="owner", text="/admin")
    await admin_handlers.admin_command(u_adm, ctx)
    adm_panel_mid = u_adm.effective_message.replies[-1]["message_id"]

    adm_sess0 = await db.get_user_session(OWNER_ID)
    assert adm_sess0 is not None
    all_ev_btn = next(k for k, v in adm_sess0["button_map"].items() if v.get("action") == "adm_events")
    r_manage = await tap_button(OWNER_ID, all_ev_btn, ctx, username="owner")
    assert (OWNER_ID, adm_panel_mid) in bot.deleted_messages

    adm_sess1 = await db.get_user_session(OWNER_ID)
    assert adm_sess1 is not None
    run_btn = next(
        k for k, v in adm_sess1["button_map"].items()
        if v.get("action") == "adm_list" and v.get("filter") == "running"
    )
    r_run = await tap_button(OWNER_ID, run_btn, ctx, username="owner")
    assert (OWNER_ID, r_manage["message_id"]) in bot.deleted_messages

    adm_sess = await db.get_user_session(OWNER_ID)
    assert adm_sess is not None
    adm_ev_btn = next(k for k, v in adm_sess["button_map"].items() if v.get("action") == "adm_ev")
    r_ev_act = await tap_button(OWNER_ID, adm_ev_btn, ctx, username="owner")
    assert (OWNER_ID, r_run["message_id"]) in bot.deleted_messages

    # Open Edit Field -> end_at -> send invalid bad input -> send valid date
    ev_act_sess = await db.get_user_session(OWNER_ID)
    assert ev_act_sess is not None
    edit_btn = next(k for k, v in ev_act_sess["button_map"].items() if v.get("action") == "adm_edit_start")
    r_edit_menu = await tap_button(OWNER_ID, edit_btn, ctx, username="owner")
    assert (OWNER_ID, r_ev_act["message_id"]) in bot.deleted_messages
    edit_sess = await db.get_user_session(OWNER_ID)
    assert edit_sess is not None
    end_btn = next(k for k, v in edit_sess["button_map"].items() if v.get("field") == "end_at")
    r_prompt = await tap_button(OWNER_ID, end_btn, ctx, username="owner")
    assert (OWNER_ID, r_edit_menu["message_id"]) in bot.deleted_messages

    # Bad date sends transient validation prompt and deletes previous input prompt
    r_bad_date = await tap_button(OWNER_ID, "not-a-valid-date", ctx, username="owner")
    assert (OWNER_ID, r_prompt["message_id"]) in bot.deleted_messages

    # Valid date shows updated event action confirm screen and deletes the validation error prompt!
    r_confirm = await tap_button(OWNER_ID, "2026-12-28 23:59", ctx, username="owner")
    assert (OWNER_ID, r_bad_date["message_id"]) in bot.deleted_messages
    assert "end_at" in r_confirm["text"] or "Saved" in r_confirm["text"] or "Updated" in r_confirm["text"]


# ---------------------------------------------------------------------------
# 5. Notifications Preserved + 48h Undeletable Silent + Already-Deleted Ignored
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notifications_preserved_48h_limit_silent_and_already_deleted_ignored() -> None:
    db = InMemoryDatabase()
    cache = BotCache()
    bot = FakeBot()
    await db.ensure_owner(OWNER_ID)
    await db.upsert_user(OWNER_ID, "owner")
    await db.set_user_language(OWNER_ID, "en")
    uid = 42001
    await db.upsert_user(uid, "bob")
    await db.set_user_language(uid, "en")

    notifier = NotificationService(db=db, bot=bot, cache=cache, owner_telegram_id=OWNER_ID)
    svc = EventService(db=db, notifier=notifier, cache=cache)
    ev, _ = await svc.ingest_candidate(
        _make_spot_candidate(
            "notif-preserve-1",
            start_at=NOW_REF - timedelta(hours=1),
            end_at=NOW_REF + timedelta(days=3),
            title="Notification Preserve Spot",
        ),
        now_utc=NOW_REF,
        notify=True,
    )
    assert ev is not None

    # Capture ALL notification message IDs (new_event to user + owner, missing_event_id to owner)
    notif_msg_ids = {m["message_id"] for m in bot.sent_messages}
    assert len(notif_msg_ids) >= 2

    ctx = FakeContext(
        bot,
        {
            "db": db,
            "cache": cache,
            "event_service": svc,
            "rate_limiter": RateLimiter(max_actions=50, window_seconds=60.0),
        },
    )

    # User opens /start and navigates multiple screens -> NONE of the notifications may be deleted!
    u1 = FakeUpdate(uid, username="bob", text="/start")
    await start_handlers.start_command(u1, ctx)
    s1_mid = u1.effective_message.replies[-1]["message_id"]

    s1_sess = await db.get_user_session(uid)
    assert s1_sess is not None
    cat_btn = next(k for k, v in s1_sess["button_map"].items() if v.get("action") == "cat")
    r2 = await tap_button(uid, cat_btn, ctx, username="bob")
    s2_mid = r2["message_id"]
    assert (uid, s1_mid) in bot.deleted_messages

    # Owner had a screen open, received a missing-event-id notification -> owner's screen_message_id preserved,
    # notification NEVER deleted!
    u_own = FakeUpdate(OWNER_ID, username="owner", text="/admin")
    await admin_handlers.admin_command(u_own, ctx)
    own_s1 = u_own.effective_message.replies[-1]["message_id"]
    await notifier.notify_owner_missing_event_id(ev)
    all_notif_ids = {m["message_id"] for m in bot.sent_messages}
    own_sess_after_notif = await db.get_user_session(OWNER_ID)
    assert own_sess_after_notif is not None
    assert own_sess_after_notif["screen_message_id"] == own_s1  # Notification did NOT overwrite screen ID!

    u_own2 = FakeUpdate(OWNER_ID, username="owner", text="/admin")
    await admin_handlers.admin_command(u_own2, ctx)
    assert (OWNER_ID, own_s1) in bot.deleted_messages
    all_deleted = {mid for _, mid in bot.deleted_messages}
    assert all_deleted.isdisjoint(all_notif_ids)

    # 48h Telegram deletion limit: screen sent 48h+1m ago is NOT passed to delete_message & causes ZERO error
    u_48_old = FakeUpdate(uid, text="old-screen")
    t_old = NOW_REF - timedelta(hours=48, minutes=1)
    sent_old = await show_screen(
        u_48_old,
        ctx,
        screen="main_menu",
        text="Old >48h screen",
        rows=[["A"]],
        button_map={"A": {"action": "main"}},
        lang="en",
        now_utc=t_old,
    )
    old_mid = sent_old.message_id
    assert (uid, s2_mid) in bot.deleted_messages

    bot.deleted_messages.clear()
    u_now = FakeUpdate(uid, text="new-screen")
    sent_now = await show_screen(
        u_now,
        ctx,
        screen="settings",
        text="Fresh screen after 48h",
        rows=[["B"]],
        button_map={"B": {"action": "main"}},
        lang="en",
        now_utc=NOW_REF,
    )
    assert (uid, old_mid) not in bot.deleted_messages  # Left silently (>=48h)!
    assert sent_now.message_id != old_mid

    # 47h 59m old screen IS still deleted cleanly
    t_47 = NOW_REF - timedelta(hours=47, minutes=59)
    await db.update_user_session_screen_message(uid, screen_message_id=sent_now.message_id, screen_message_sent_at=t_47)
    cache.invalidate_session(uid)
    u_47_next = FakeUpdate(uid, text="next-47")
    sent_47_next = await show_screen(
        u_47_next,
        ctx,
        screen="main_menu",
        text="Replaced 47h59m screen",
        rows=[["A"]],
        button_map={"A": {"action": "main"}},
        lang="en",
        now_utc=NOW_REF,
    )
    assert (uid, sent_now.message_id) in bot.deleted_messages

    # Already-deleted (MessageToDeleteNotFound) & undeletable errors are ignored silently without crashing
    bot.missing_delete_ids.add(sent_47_next.message_id)
    u_missing = FakeUpdate(uid, text="missing-del")
    sent_after_missing = await show_screen(
        u_missing,
        ctx,
        screen="settings",
        text="Works even if old deleted",
        rows=[["B"]],
        button_map={"B": {"action": "main"}},
        lang="en",
        now_utc=NOW_REF,
    )
    assert sent_after_missing is not None

    bot.undeletable_ids.add(sent_after_missing.message_id)
    u_undel = FakeUpdate(uid, text="undel")
    sent_after_undel = await show_screen(
        u_undel,
        ctx,
        screen="main_menu",
        text="Works even if old undeletable",
        rows=[["A"]],
        button_map={"A": {"action": "main"}},
        lang="en",
        now_utc=NOW_REF,
    )
    assert sent_after_undel is not None


# ---------------------------------------------------------------------------
# 6. Restart-Safe Screen Persistence + Rapid Taps + Rate-Limit Notice Cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restart_persistence_rapid_taps_zero_orphans_and_rate_limit_cleanup() -> None:
    shared_store = InMemoryStore()
    db_before = InMemoryDatabase(shared_store)
    bot = FakeBot()
    uid = 43001
    await db_before.upsert_user(uid, "charlie")
    await db_before.set_user_language(uid, "en")

    # Worker 1 sends Screen 1
    ctx1 = FakeContext(bot, {"db": db_before, "cache": BotCache(), "rate_limiter": RateLimiter()})
    u1 = FakeUpdate(uid, username="charlie", text="/start")
    await start_handlers.start_command(u1, ctx1)
    pre_restart_mid = u1.effective_message.replies[-1]["message_id"]

    # Simulate FULL WORKER RESTART (brand-new DB handle & empty BotCache, same Postgres store)
    # Also simulate 30h elapsed (>24h session TTL, still <48h Telegram delete window!)
    shared_store.user_sessions[uid]["expires_at"] = NOW_REF - timedelta(hours=6)
    shared_store.user_sessions[uid]["screen_message_sent_at"] = NOW_REF - timedelta(hours=30)
    db_after = InMemoryDatabase(shared_store)
    ctx2 = FakeContext(bot, {"db": db_after, "cache": BotCache(), "rate_limiter": RateLimiter()})

    # Even prune_expired_sessions keeps the <48h session row intact so single-screen delete still works!
    assert await db_after.prune_expired_sessions(now_utc=NOW_REF) == 0

    u2 = FakeUpdate(uid, username="charlie", text="/start")
    await start_handlers.start_command(u2, ctx2)
    post_restart_mid = u2.effective_message.replies[-1]["message_id"]
    assert (uid, pre_restart_mid) in bot.deleted_messages
    assert post_restart_mid != pre_restart_mid

    # Rapid concurrent taps (10 simultaneous show_screen calls) -> ZERO orphan screens!
    bot.deleted_messages.clear()
    rapid_sent_ids: list[int] = []

    async def _rapid_tap(idx: int) -> None:
        u_r = FakeUpdate(uid, username="charlie", text=f"tap-{idx}")
        msg = await show_screen(
            u_r,
            ctx2,
            screen=f"screen_{idx}",
            text=f"Rapid screen {idx}",
            rows=[[f"Btn {idx}"]],
            button_map={f"Btn {idx}": {"action": "main"}},
            lang="en",
        )
        rapid_sent_ids.append(msg.message_id)

    await asyncio.gather(*(_rapid_tap(i) for i in range(10)))
    assert len(rapid_sent_ids) == 10
    final_sess = await db_after.get_user_session(uid)
    assert final_sess is not None
    final_mid = final_sess["screen_message_id"]
    assert final_mid in rapid_sent_ids

    deleted_set = {mid for cid, mid in bot.deleted_messages if cid == uid}
    expected_deleted = {post_restart_mid} | (set(rapid_sent_ids) - {final_mid})
    assert expected_deleted.issubset(deleted_set)
    assert final_mid not in deleted_set  # ONLY the single latest screen remains visible!

    # Rate-limit pause notice is tracked & cleaned up on next navigation after pause ends
    rl = RateLimiter(max_actions=2, window_seconds=60.0)
    ctx_rl = FakeContext(bot, {"db": db_after, "cache": ctx2.bot_data["cache"], "rate_limiter": rl})
    t_past = datetime.now(timezone.utc) - timedelta(minutes=5)
    assert await start_handlers.enforce_rate_limit(FakeUpdate(uid, text="a"), ctx_rl, now_utc=t_past) is True
    assert await start_handlers.enforce_rate_limit(FakeUpdate(uid, text="b"), ctx_rl, now_utc=t_past) is True
    u_lim = FakeUpdate(uid, text="c")
    assert await start_handlers.enforce_rate_limit(u_lim, ctx_rl, now_utc=t_past) is False
    assert len(u_lim.effective_message.replies) == 1
    pause_notice_mid = u_lim.effective_message.replies[0]["message_id"]
    # Active screen was NOT deleted while user is paused
    assert final_mid not in {mid for _, mid in bot.deleted_messages}

    # Now (5 min later, pause already expired!) next navigation deletes BOTH old screen AND pause notice!
    u_after = FakeUpdate(uid, username="charlie", text="/menu")
    await start_handlers.menu_command(u_after, ctx_rl)
    after_deleted = {mid for cid, mid in bot.deleted_messages if cid == uid}
    assert final_mid in after_deleted
    assert pause_notice_mid in after_deleted


# ---------------------------------------------------------------------------
# 7. Version v1.11.0 & Single db/schema.sql Verification
# ---------------------------------------------------------------------------


def test_version_1110_and_single_schema_sql_retention_and_screen_columns() -> None:
    assert BOT_VERSION == "1.11.1"
    assert HealthState().build_payload()["version"] == "1.11.1"
    raw_sql = (REPO_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "Schema Version : 1.11.1" in raw_sql[:400]
    assert "CREATE TABLE IF NOT EXISTS public.event_retention_tombstones" in raw_sql
    assert "screen_message_id bigint" in raw_sql
    assert "screen_message_sent_at timestamptz" in raw_sql
    assert "idx_event_retention_tombstones_url_rtrim" in raw_sql
    assert "idx_events_end_at" in raw_sql
    # Remains strictly non-destructive (strip SQL comments before checking DDL)
    ddl_sql = "\n".join(line.split("--", 1)[0] for line in raw_sql.splitlines())
    assert not re.search(r"\b(DROP\s+TABLE|TRUNCATE|DELETE\s+FROM|DROP\s+COLUMN)\b", ddl_sql, re.IGNORECASE)
