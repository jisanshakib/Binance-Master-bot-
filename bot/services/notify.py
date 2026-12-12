"""Broadcast notification engine with Reply-Keyboard preservation, rate-limiting, 429 retry, 403 handling."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from telegram import Bot, ReplyKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError

from bot.formatting import escape, format_utc_dhaka
from bot.handlers.start import build_main_menu_layout
from bot.i18n import normalize_lang, t
from bot.ui import build_reply_keyboard, load_user_session

logger = logging.getLogger(__name__)

MAX_MESSAGES_PER_SECOND = 25


class NotificationService:
    """Delivers batched, deduplicated, fault-tolerant broadcasts without hijacking user keyboards."""

    def __init__(
        self,
        db: Any,
        bot: Bot | None,
        rate_per_second: int = MAX_MESSAGES_PER_SECOND,
        cache: Any | None = None,
        error_log: Any | None = None,
    ) -> None:
        self.db = db
        self.bot = bot
        self.rate_per_second = max(1, min(rate_per_second, 30))
        self.cache = cache
        self.error_log = error_log
        self._broadcast_lock = asyncio.Lock()

    def _is_notifiable_event(self, event: dict[str, Any]) -> bool:
        if not event:
            return False
        if event.get("is_hidden"):
            return False
        if event.get("needs_review"):
            return False
        if event.get("status") in ("hidden", "deleted"):
            return False
        return True

    async def _keyboard_for_user(
        self,
        user_id: int,
        lang: str,
        default_keyboards: dict[str, ReplyKeyboardMarkup],
    ) -> ReplyKeyboardMarkup:
        """Preserve user's CURRENT screen keyboard if active; NEVER touch/mutate user_sessions."""
        session = await load_user_session(self.db, user_id, cache=self.cache)
        if session and session.get("keyboard_rows"):
            return build_reply_keyboard(session["keyboard_rows"])
        return default_keyboards[lang]

    async def _send_one(
        self,
        user_id: int,
        text: str,
        reply_markup: ReplyKeyboardMarkup,
        counters: dict[str, int] | None = None,
    ) -> bool:
        if self.bot is None:
            logger.warning("Bot instance not attached; skipping send to user_id=%s", user_id)
            return False
        try:
            await self.bot.send_message(
                chat_id=user_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return True
        except RetryAfter as exc:
            if counters is not None:
                counters["retried_429"] += 1
            raw_delay = getattr(exc, "retry_after", 1.0)
            delay = (
                raw_delay.total_seconds()
                if isinstance(raw_delay, timedelta)
                else float(raw_delay)
            ) + 0.25
            logger.warning(
                "Telegram 429 RetryAfter (%.2fs) for user_id=%s; retrying once",
                delay,
                user_id,
            )
            await asyncio.sleep(delay)
            try:
                await self.bot.send_message(
                    chat_id=user_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
                return True
            except Forbidden:
                if counters is not None:
                    counters["blocked_403"] += 1
                logger.info("User %s blocked bot on retry (403); disabling notifications", user_id)
                await self.db.mark_user_blocked(user_id)
                if self.cache is not None:
                    self.cache.invalidate_user(user_id)
                return False
            except TelegramError as retry_err:
                if counters is not None:
                    counters["other_err"] += 1
                logger.warning("Retry failed for user_id=%s: %s", user_id, retry_err)
                return False
        except Forbidden:
            if counters is not None:
                counters["blocked_403"] += 1
            logger.info("User %s blocked bot (403); marking notifications OFF", user_id)
            await self.db.mark_user_blocked(user_id)
            if self.cache is not None:
                self.cache.invalidate_user(user_id)
            return False
        except TelegramError as exc:
            if counters is not None:
                counters["other_err"] += 1
            logger.warning("Telegram error sending to user_id=%s: %s", user_id, exc)
            return False
        except Exception as exc:  # noqa: BLE001
            if counters is not None:
                counters["other_err"] += 1
            logger.exception("Unexpected error sending to user_id=%s: %s", user_id, exc)
            return False

    async def broadcast(
        self,
        event: dict[str, Any],
        kind: str,
        dedupe_key: str,
        message_builder: Any,
    ) -> tuple[int, int]:
        """Broadcast localized messages while preserving each user's current reply keyboard."""
        event_id = str(event["id"])
        if not self._is_notifiable_event(event):
            logger.info(
                "Skipping %s broadcast for event_id=%s (hidden/deleted/needs_review)",
                kind,
                event_id,
            )
            return 0, 0

        async with self._broadcast_lock:
            if await self.db.has_notification_been_sent(event_id, kind, dedupe_key):
                logger.debug(
                    "Duplicate notification skipped: event_id=%s kind=%s dedupe=%s",
                    event_id,
                    kind,
                    dedupe_key,
                )
                return 0, 0

            users = await self.db.get_notifiable_users()
            sent = 0
            failed = 0

            # Pre-render both languages and default Main Menu reply keyboards once
            rendered_texts: dict[str, str] = {}
            default_kbs: dict[str, ReplyKeyboardMarkup] = {}
            for lang in ("en", "bn"):
                rendered_texts[lang] = await message_builder(lang)
                mm_rows, _ = await build_main_menu_layout(self.db, lang, cache=self.cache)
                default_kbs[lang] = build_reply_keyboard(mm_rows)

            batch_size = self.rate_per_second
            counters = {"blocked_403": 0, "retried_429": 0, "other_err": 0}
            for start in range(0, len(users), batch_size):
                batch = users[start : start + batch_size]
                loop_start = asyncio.get_running_loop().time()
                for user in batch:
                    uid = int(user["id"])
                    lang = normalize_lang(user.get("language"))
                    kb = await self._keyboard_for_user(uid, lang, default_kbs)
                    ok = await self._send_one(
                        uid, rendered_texts[lang], kb, counters=counters
                    )
                    if ok:
                        sent += 1
                    else:
                        failed += 1
                if start + batch_size < len(users):
                    elapsed = asyncio.get_running_loop().time() - loop_start
                    if elapsed < 1.0:
                        await asyncio.sleep(1.0 - elapsed)

            await self.db.log_notification(event_id, kind, dedupe_key, sent, failed)
            if self.error_log is not None and (
                counters["blocked_403"] > 0
                or counters["retried_429"] > 0
                or counters["other_err"] > 0
            ):
                sev = "ERROR" if counters["other_err"] > 0 else "WARNING"
                await self.error_log.log(
                    severity=sev,
                    component="notify",
                    error_type="BroadcastDeliverySummary",
                    message=(
                        f"Broadcast ({kind}) completed with partial issues: "
                        f"sent={sent}, blocked_403={counters['blocked_403']}, "
                        f"retried_429={counters['retried_429']}, other_errors={counters['other_err']}"
                    ),
                    event_id=event_id,
                    bot_action="marked blocked users OFF, retried 429 once, continued broadcast",
                    retry_count=counters["retried_429"],
                )
            logger.info(
                "Broadcast complete: event_id=%s kind=%s sent=%d failed=%d",
                event_id,
                kind,
                sent,
                failed,
            )
            return sent, failed

    async def notify_new_event(self, event: dict[str, Any]) -> tuple[int, int]:
        event_id = str(event["id"])
        subcat = await self.db.get_subcategory(event["subcategory_id"])
        official_url = escape(event.get("official_url") or "")

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            title = (detail or {}).get("title") or "Binance Event"
            cat_label = (
                f"{subcat['category_name_bn']} / {subcat['name_bn']}"
                if lang == "bn" and subcat
                else f"{subcat['category_name_en']} / {subcat['name_en']}"
                if subcat
                else event["event_type"]
            )
            return t(
                lang,
                "notif_new_event",
                title=escape(title),
                category=escape(cat_label),
                prize_pool=escape(event.get("prize_pool_text") or t(lang, "not_published")),
                end_time=escape(format_utc_dhaka(event.get("end_at"), lang)),
                official_url=official_url,
            )

        return await self.broadcast(event, "new_event", "new_event", _build)

    async def notify_leaderboard_update(
        self,
        event: dict[str, Any],
        snapshot_hash: str,
        top_10: list[dict[str, Any]],
    ) -> tuple[int, int]:
        event_id = str(event["id"])
        top1 = top_10[0] if top_10 else None
        official_url = escape(event.get("official_url") or "")

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            title = (detail or {}).get("title") or "Spot Tournament"
            if top1:
                user_m = escape(str(top1.get("user_masked", "***")))
                vol = escape(str(top1.get("volume", "")))
                if lang == "bn":
                    summary = f"নতুন শীর্ষ ১: <code>{user_m}</code> ({vol}), শীর্ষ তালিকা আপডেট হয়েছে।"
                else:
                    summary = f"new Top 1 is <code>{user_m}</code> ({vol}), Top 3/Top 10 updated."
            else:
                summary = (
                    "লিডারবোর্ড আপডেট হয়েছে।" if lang == "bn" else "leaderboard rankings changed."
                )
            return t(
                lang,
                "notif_leaderboard",
                title=escape(title),
                summary=summary,
                official_url=official_url,
            )

        return await self.broadcast(event, "leaderboard", snapshot_hash, _build)

    async def notify_ending_soon(self, event: dict[str, Any]) -> tuple[int, int]:
        event_id = str(event["id"])
        official_url = escape(event.get("official_url") or "")

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            title = (detail or {}).get("title") or "Binance Event"
            return t(
                lang,
                "notif_ending_soon",
                title=escape(title),
                prize_pool=escape(event.get("prize_pool_text") or t(lang, "not_published")),
                end_time=escape(format_utc_dhaka(event.get("end_at"), lang)),
                official_url=official_url,
            )

        return await self.broadcast(event, "ending_soon", "ending_soon_24h", _build)

    async def notify_event_ended(self, event: dict[str, Any]) -> tuple[int, int]:
        event_id = str(event["id"])
        snap = await self.db.get_latest_leaderboard(event_id)
        official_url = escape(event.get("official_url") or "")

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            title = (detail or {}).get("title") or "Binance Event"
            final_summary = ""
            if snap and snap.get("top_10_json"):
                top1 = snap["top_10_json"][0]
                if lang == "bn":
                    final_summary = (
                        f"চূড়ান্ত শীর্ষ ১: <code>{escape(str(top1.get('user_masked', '***')))}</code> "
                        f"({escape(str(top1.get('volume', '')))})"
                    )
                else:
                    final_summary = (
                        f"Final Top 1: <code>{escape(str(top1.get('user_masked', '***')))}</code> "
                        f"({escape(str(top1.get('volume', '')))})"
                    )
            return t(
                lang,
                "notif_ended",
                title=escape(title),
                final_summary=final_summary,
                official_url=official_url,
            )

        return await self.broadcast(event, "ended", "ended", _build)

    async def process_lifecycle_notifications(self, now_utc: datetime | None = None) -> None:
        now_dt = now_utc or datetime.now(timezone.utc)
        events = await self.db.list_published_non_ended_events()
        for event in events:
            try:
                start_at = event["start_at"]
                end_at = event["end_at"]
                if start_at.tzinfo is None:
                    start_at = start_at.replace(tzinfo=timezone.utc)
                if end_at.tzinfo is None:
                    end_at = end_at.replace(tzinfo=timezone.utc)

                if now_dt >= end_at:
                    updated = await self.db.update_event_fields(event["id"], {"status": "ended"})
                    if self.cache is not None:
                        self.cache.invalidate_event(str(event["id"]), event.get("subcategory_id"))
                    await self.notify_event_ended(updated)
                    continue

                if event["status"] == "upcoming" and now_dt >= start_at:
                    event = await self.db.update_event_fields(event["id"], {"status": "running"})
                    if self.cache is not None:
                        self.cache.invalidate_event(str(event["id"]), event.get("subcategory_id"))

                if event["status"] == "running" and (end_at - now_dt) <= timedelta(hours=24):
                    await self.notify_ending_soon(event)
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "Lifecycle check failed for event_id=%s: %s", event.get("id"), exc
                )
                if self.error_log is not None:
                    await self.error_log.log(
                        severity="ERROR",
                        component="notify",
                        error_type=type(exc).__name__,
                        message=f"Lifecycle notification failed for event_id={event.get('id')}: {exc}",
                        exc=exc,
                        event_id=str(event.get("id")) if event.get("id") else None,
                        bot_action="skipped event in lifecycle tick, continued remaining events",
                    )
