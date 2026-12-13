"""Broadcast notification engine with Reply-Keyboard preservation, rate-limiting, 429 retry, 403 handling."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from telegram import Bot, ReplyKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from bot.checkers.leaderboard import extract_proportional_tier
from bot.formatting import (
    escape,
    format_official_hyperlink,
    format_utc_dhaka,
    render_leaderboard_notification_short,
    strip_html_to_plain_text,
)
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
        owner_telegram_id: int | None = None,
        price_service: Any | None = None,
    ) -> None:
        self.db = db
        self.bot = bot
        self.rate_per_second = max(1, min(rate_per_second, 30))
        self.cache = cache
        self.error_log = error_log
        self.owner_telegram_id = int(owner_telegram_id) if owner_telegram_id else None
        self.price_service = price_service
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

    async def _check_event_category_visibility(
        self,
        event: dict[str, Any],
        subcat: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """Check live DB category visibility for public broadcasts (never blocks admin alerts)."""
        sub = subcat
        if sub is None and event.get("subcategory_id") is not None:
            sub = await self.db.get_subcategory(int(event["subcategory_id"]))
        if not sub:
            return True, "unknown"
        return bool(sub.get("category_is_visible", True)), str(
            sub.get("category_key") or "unknown"
        )

    @staticmethod
    def _is_session_active(session: dict[str, Any] | None, now: datetime) -> bool:
        if not session or not session.get("keyboard_rows"):
            return False
        expires_at = session.get("expires_at")
        if isinstance(expires_at, datetime):
            exp_utc = (
                expires_at.astimezone(timezone.utc)
                if expires_at.tzinfo
                else expires_at.replace(tzinfo=timezone.utc)
            )
            if now >= exp_utc:
                return False
        return True

    async def _prefetch_batch_sessions(
        self, batch_user_ids: list[int]
    ) -> dict[int, dict[str, Any] | None]:
        """Prefetch sessions for one broadcast batch in a single DB query (eliminates N+1)."""
        resolved: dict[int, dict[str, Any] | None] = {}
        missing: list[int] = []
        now = datetime.now(timezone.utc)

        for uid in batch_user_ids:
            if self.cache is not None:
                hit, cached = self.cache.get_session(uid)
                if hit:
                    if self._is_session_active(cached, now):
                        resolved[uid] = cached
                    else:
                        self.cache.invalidate_session(uid)
                        resolved[uid] = None
                    continue
            missing.append(uid)

        if missing and hasattr(self.db, "get_user_sessions_batch"):
            fetched = await self.db.get_user_sessions_batch(missing)
            for uid in missing:
                row = fetched.get(uid)
                if self._is_session_active(row, now):
                    if self.cache is not None and row is not None:
                        self.cache.set_session(uid, row)
                    resolved[uid] = row
                else:
                    resolved[uid] = None
        return resolved

    async def _keyboard_for_user(
        self,
        user_id: int,
        lang: str,
        default_keyboards: dict[str, ReplyKeyboardMarkup],
        prefetched_sessions: dict[int, dict[str, Any] | None] | None = None,
    ) -> ReplyKeyboardMarkup:
        """Preserve user's CURRENT screen keyboard if active; NEVER touch/mutate user_sessions."""
        if prefetched_sessions is not None and user_id in prefetched_sessions:
            session = prefetched_sessions[user_id]
        else:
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
        except BadRequest as exc:
            err_low = str(exc).lower()
            is_entity_err = any(
                k in err_low for k in ("parse entities", "can't parse", "entity", "html")
            )
            if is_entity_err:
                logger.warning(
                    "Telegram HTML entity error for user_id=%s (%s); falling back to plain text without raw URL",
                    user_id,
                    exc,
                )
                if self.error_log is not None:
                    await self.error_log.log(
                        severity="WARNING",
                        component="notify",
                        error_type="TelegramHtmlEntityError",
                        message=f"Telegram HTML entity error; sent plain-text fallback without raw URL: {exc}",
                        exc=exc,
                        bot_action="stripped HTML tags and retried plain text (no raw URL)",
                    )
                plain_text = strip_html_to_plain_text(text)
                try:
                    await self.bot.send_message(
                        chat_id=user_id,
                        text=plain_text,
                        parse_mode=None,
                        reply_markup=reply_markup,
                        disable_web_page_preview=True,
                    )
                    return True
                except Forbidden:
                    if counters is not None:
                        counters["blocked_403"] += 1
                    await self.db.mark_user_blocked(user_id)
                    if self.cache is not None:
                        self.cache.invalidate_user(user_id)
                    return False
                except TelegramError as fb_err:
                    if counters is not None:
                        counters["other_err"] += 1
                    logger.warning("Plain-text fallback failed for user_id=%s: %s", user_id, fb_err)
                    return False
            if counters is not None:
                counters["other_err"] += 1
            logger.warning("Telegram BadRequest sending to user_id=%s: %s", user_id, exc)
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
        *,
        subcat: dict[str, Any] | None = None,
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

            cat_visible, cat_key = await self._check_event_category_visibility(
                event, subcat=subcat
            )
            if not cat_visible:
                logger.info(
                    "Suppressed %s notification for event_id=%s (category '%s' hidden for public)",
                    kind,
                    event_id,
                    cat_key,
                )
                await self.db.log_notification(
                    event_id,
                    kind,
                    dedupe_key,
                    0,
                    0,
                    suppressed=True,
                    suppressed_reason=f"category_hidden:{cat_key}",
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
                prefetched = await self._prefetch_batch_sessions([int(u["id"]) for u in batch])
                for user in batch:
                    uid = int(user["id"])
                    lang = normalize_lang(user.get("language"))
                    kb = await self._keyboard_for_user(
                        uid, lang, default_kbs, prefetched_sessions=prefetched
                    )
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
        raw_official_url = event.get("official_url") or ""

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
                official_url=format_official_hyperlink(raw_official_url, lang, with_icon=False),
            )

        return await self.broadcast(
            event, "new_event", "new_event", _build, subcat=subcat
        )

    async def notify_owner_missing_event_id(self, event: dict[str, Any]) -> bool:
        """Alert the owner when a new Spot Tournament is detected without a Leaderboard Resource ID.

        Uses Reply Keyboard deep-link button (ZERO inline buttons) and never hijacks an
        active admin text-input/wizard/confirm session. Deduplicated via notifications_log.
        """
        if not self.owner_telegram_id or self.bot is None:
            return False
        if not self._is_notifiable_event(event) or event.get("event_type") != "spot_tournament":
            return False

        event_id = str(event["id"])
        dedupe_key = "owner_missing_event_id"
        if await self.db.has_notification_been_sent(event_id, "new_event", dedupe_key):
            return False

        owner_user = await self.db.get_user(self.owner_telegram_id)
        lang = normalize_lang(owner_user.get("language") if owner_user else "en")
        detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
            event_id, "en"
        )
        title = (detail or {}).get("title") or "Spot Trading Tournament"
        short_title = ((detail or {}).get("short_title") or title)[:28].strip()
        extra = (detail or {}).get("extra_json") or {}
        landing_url = extra.get("landing_url") or event.get("official_url") or ""

        text = t(
            lang,
            "owner_alert_missing_event_id",
            title=escape(title),
            prize_pool=escape(event.get("prize_pool_text") or t(lang, "not_published")),
            end_time=escape(format_utc_dhaka(event.get("end_at"), lang)),
            landing_url=escape(landing_url),
        )

        # Build Reply Keyboard deep-link without disrupting active admin input/wizard/confirm screens
        session = await load_user_session(self.db, self.owner_telegram_id, cache=self.cache)
        active_screen = str((session or {}).get("screen") or "")
        busy_prefixes = ("wiz_", "adm_edit_", "adm_evid_", "adm_del_", "adm_add_admin", "adm_after1000")
        is_busy = any(active_screen.startswith(p) for p in busy_prefixes)

        if is_busy and session and session.get("keyboard_rows"):
            kb = build_reply_keyboard(session["keyboard_rows"])
        else:
            setup_btn = t(lang, "btn_owner_alert_set_event_id", short_title=short_title)
            existing_rows = list((session or {}).get("keyboard_rows") or [])
            existing_map = dict((session or {}).get("button_map") or {})
            if not existing_rows:
                panel_lbl = t(lang, "btn_admin_panel")
                existing_rows = [[panel_lbl]]
                existing_map[panel_lbl] = {"action": "adm_menu"}
            new_rows = [[setup_btn]] + [r for r in existing_rows if setup_btn not in r]
            existing_map[setup_btn] = {"action": "adm_evid_open", "event_id": event_id, "return_to": "list"}
            saved = await self.db.save_user_session(
                self.owner_telegram_id,
                screen=active_screen or "owner_menu",
                language=lang,
                button_map=existing_map,
                keyboard_rows=new_rows,
                state_json=dict((session or {}).get("state_json") or {}),
            )
            if self.cache is not None:
                self.cache.set_session(self.owner_telegram_id, saved)
            kb = build_reply_keyboard(new_rows)

        ok = await self._send_one(self.owner_telegram_id, text, kb)
        if ok:
            await self.db.log_notification(event_id, "new_event", dedupe_key, 1, 0)
        return ok

    async def notify_leaderboard_update(
        self,
        event: dict[str, Any],
        snapshot_hash: str,
        top_10: list[dict[str, Any]],
        *,
        binance_updated_at: datetime | None = None,
        after_1000_count: int | None = None,
        after_1000_total_volume: Any | None = None,
        ranked_total: int | None = None,
    ) -> tuple[int, int]:
        """Broadcast locked Style A leaderboard update card (same for auto + manual updates)."""
        event_id = str(event["id"])
        snap = await self.db.get_latest_leaderboard(event_id)

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            price_quote = None
            if self.price_service is not None:
                _, prop_tok, _ = extract_proportional_tier(detail, event)
                tok = prop_tok or event.get("prize_token")
                if tok:
                    price_quote = self.price_service.get_cached_quote(tok)
            return render_leaderboard_notification_short(
                event,
                detail,
                lang,
                snapshot=snap,
                binance_updated_at=binance_updated_at,
                after_1000_count=after_1000_count,
                after_1000_total_volume=after_1000_total_volume,
                ranked_total=ranked_total,
                price_quote=price_quote,
            )

        return await self.broadcast(event, "leaderboard", snapshot_hash, _build)

    async def notify_ending_soon(self, event: dict[str, Any]) -> tuple[int, int]:
        event_id = str(event["id"])
        raw_official_url = event.get("official_url") or ""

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
                official_url=format_official_hyperlink(raw_official_url, lang, with_icon=False),
            )

        return await self.broadcast(event, "ending_soon", "ending_soon_24h", _build)

    async def notify_event_ended(self, event: dict[str, Any]) -> tuple[int, int]:
        event_id = str(event["id"])
        snap = await self.db.get_latest_leaderboard(event_id)
        raw_official_url = event.get("official_url") or ""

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
                official_url=format_official_hyperlink(raw_official_url, lang, with_icon=False),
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
