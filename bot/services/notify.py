"""Broadcast notification engine with Reply-Keyboard preservation, rate-limiting, 429 retry, 403 handling."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from telegram import Bot, ReplyKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

from bot.checkers.leaderboard import extract_proportional_tier
from bot.formatting import (
    _parse_alpha_rounds,
    _parse_iso_or_utc_dt,
    build_alpha_mult_drop_identity,
    build_event_countdown_lines,
    escape,
    extract_nonstable_amount_and_token,
    format_nonstable_reward_value,
    format_official_hyperlink,
    format_price_unavailable_line,
    format_utc_dhaka,
    get_alpha_early_bird_segments,
    is_defi_equal_share,
    render_alpha_claim_deadline_alert,
    render_alpha_multiplier_at_drop_alert,
    render_alpha_multiplier_drop_alert,
    render_alpha_points_details_alert,
    render_alpha_points_ending_alert,
    render_alpha_points_live_alert,
    render_alpha_points_phase_alert,
    render_alpha_round_end_alert,
    render_alpha_round_start_alert,
    render_alpha_trading_notification_short,
    render_booster_claim_ending_notification,
    render_booster_slots_full_notification,
    render_booster_slots_low_notification,
    render_defi_equal_share_notification,
    render_defi_equal_share_update_notification,
    render_event_ended_notification,
    render_leaderboard_notification_short,
    render_pre_tge_allocation_notification,
    render_pre_tge_commit_ended_notification,
    render_pre_tge_commit_started_notification,
    render_pre_tge_new_notification,
    render_spot_countdown_alert,
    strip_html_to_plain_text,
)
from bot.handlers.start import build_main_menu_layout
from bot.i18n import normalize_lang, t
from bot.services.events import format_review_reason
from bot.ui import (
    build_reply_keyboard,
    load_user_session,
    mark_protected_notification_message,
)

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
        subscription_service: Any | None = None,
    ) -> None:
        self.db = db
        self.bot = bot
        self.rate_per_second = max(1, min(rate_per_second, 30))
        self.cache = cache
        self.error_log = error_log
        self.owner_telegram_id = int(owner_telegram_id) if owner_telegram_id else None
        self.price_service = price_service
        self.subscription_service = subscription_service
        self._broadcast_lock = asyncio.Lock()
        self._in_flight_dedupes: set[tuple[str, str, str]] = set()
        self._send_sem = asyncio.Semaphore(15)

    _EVENT_TYPE_TO_CATEGORY_KEY = {
        "spot_tournament": "binance_internal",
        "defi": "binance_web3",
        "booster": "binance_web3",
        "pre_tge": "binance_web3",
        "alpha_trading": "binance_alpha",
        "alpha_points": "binance_alpha",
    }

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
    ) -> tuple[bool | None, str]:
        """Check live DB category visibility for public broadcasts (never blocks admin alerts).

        Fails closed (returns None, 'error') on DB lookup failure so hidden categories
        are NEVER leaked and user category opt-outs are NEVER bypassed during DB glitches.
        """
        fallback_cat = self._EVENT_TYPE_TO_CATEGORY_KEY.get(
            str(event.get("event_type") or ""), "unknown"
        )
        sub = subcat
        if sub is None and event.get("subcategory_id") is not None:
            try:
                sub = await self.db.get_subcategory(int(event["subcategory_id"]))
            except Exception as exc:  # noqa: BLE001
                err_low = str(exc).lower()
                if "does not exist" in err_low and "is_visible" in err_low:
                    logger.warning(
                        "Category visibility column missing for event_id=%s (%s); using graceful visible=True fallback",
                        event.get("id"),
                        exc,
                    )
                    return True, fallback_cat
                logger.warning(
                    "Category visibility lookup failed for event_id=%s (%s); aborting broadcast (fail-closed)",
                    event.get("id"),
                    exc,
                )
                return None, "error"
        if not sub:
            return True, fallback_cat
        return bool(sub.get("category_is_visible", True)), str(
            sub.get("category_key") or fallback_cat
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
        from bot.perf import GLOBAL_PERF

        # P1 notifications yield politely while an interactive P0 user reply is in flight (§9.2)
        for _ in range(3):
            if GLOBAL_PERF.tg_in_flight.get("interactive", 0) <= 0:
                break
            await asyncio.sleep(0.03)
        GLOBAL_PERF.tg_enter("notification")
        try:
            sent_msg = await self.bot.send_message(
                chat_id=user_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            mark_protected_notification_message(user_id, sent_msg)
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
                sent_msg = await self.bot.send_message(
                    chat_id=user_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
                mark_protected_notification_message(user_id, sent_msg)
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
                log_this_html_err = True
                if counters is not None:
                    counters["html_fallback"] = counters.get("html_fallback", 0) + 1
                    log_this_html_err = counters["html_fallback"] == 1
                if log_this_html_err:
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
                    sent_msg = await self.bot.send_message(
                        chat_id=user_id,
                        text=plain_text,
                        parse_mode=None,
                        reply_markup=reply_markup,
                        disable_web_page_preview=True,
                    )
                    mark_protected_notification_message(user_id, sent_msg)
                    return True
                except RetryAfter as ra_fb:
                    if counters is not None:
                        counters["retried_429"] += 1
                    await asyncio.sleep(float(ra_fb.retry_after) + 0.5)
                    try:
                        sent_msg = await self.bot.send_message(
                            chat_id=user_id,
                            text=plain_text,
                            parse_mode=None,
                            reply_markup=reply_markup,
                            disable_web_page_preview=True,
                        )
                        mark_protected_notification_message(user_id, sent_msg)
                        return True
                    except TelegramError:
                        if counters is not None:
                            counters["other_err"] += 1
                        return False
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
        finally:
            GLOBAL_PERF.tg_exit("notification")

    async def _claim_notification_identity(
        self,
        event_id: str | None,
        kind: str,
        dedupe_key: str,
        *,
        legacy_dedupe_keys: list[str] | tuple[str, ...] | None = None,
        suppressed: bool = False,
        suppressed_reason: str | None = None,
        force_resume: bool = False,
    ) -> dict[str, Any]:
        if hasattr(self.db, "claim_notification"):
            return await self.db.claim_notification(
                event_id,
                kind,
                dedupe_key,
                legacy_dedupe_keys=legacy_dedupe_keys,
                suppressed=suppressed,
                suppressed_reason=suppressed_reason,
                force_resume=force_resume,
            )
        # Fallback only for minimal test mocks without claim_notification
        if legacy_dedupe_keys and event_id is not None:
            for lk in legacy_dedupe_keys:
                if await self.db.has_notification_been_sent(event_id, kind, lk):
                    return {"claimed": False, "claim_id": None, "status": "sent", "resumed": False}
        if await self.db.has_notification_been_sent(event_id, kind, dedupe_key):
            return {"claimed": False, "claim_id": None, "status": "sent", "resumed": False}
        if suppressed:
            await self.db.log_notification(
                event_id, kind, dedupe_key, 0, 0, suppressed=True, suppressed_reason=suppressed_reason
            )
            return {"claimed": False, "claim_id": None, "status": "suppressed", "resumed": False}
        return {"claimed": True, "claim_id": None, "status": "sending", "resumed": False}

    async def _finalize_notification_claim(
        self,
        claim_id: int | None,
        event_id: str | None,
        kind: str,
        dedupe_key: str,
        *,
        status: str,
        sent_count: int,
        failed_count: int,
    ) -> None:
        if claim_id is not None and hasattr(self.db, "update_notification_claim"):
            await self.db.update_notification_claim(
                claim_id, status=status, sent_count=sent_count, failed_count=failed_count
            )
        elif not hasattr(self.db, "claim_notification"):
            await self.db.log_notification(event_id, kind, dedupe_key, sent_count, failed_count)

    async def broadcast(
        self,
        event: dict[str, Any],
        kind: str,
        dedupe_key: str,
        message_builder: Any,
        *,
        subcat: dict[str, Any] | None = None,
        legacy_dedupe_keys: list[str] | tuple[str, ...] | None = None,
        force_resume: bool = False,
    ) -> tuple[int, int]:
        """Broadcast localized messages while preserving each user's current reply keyboard.

        Atomically claims the (event_id, kind, dedupe_key) identity in Postgres BEFORE any send,
        and claims per-(identity, user_id) delivery rows before calling Telegram send_message so
        overlapping cycles, concurrent workers, 429 retries, or crash+restarts send 0 duplicates.
        """
        event_id = str(event["id"])
        if not self._is_notifiable_event(event):
            logger.info(
                "Skipping %s broadcast for event_id=%s (hidden/deleted/needs_review)",
                kind,
                event_id,
            )
            return 0, 0

        dedupe_tuple = (event_id, kind, dedupe_key)
        # Hold _broadcast_lock ONLY for local in-flight re-entrancy guard (never across sleeps/network)
        async with self._broadcast_lock:
            if dedupe_tuple in self._in_flight_dedupes:
                logger.debug(
                    "In-flight duplicate notification skipped: event_id=%s kind=%s dedupe=%s",
                    event_id,
                    kind,
                    dedupe_key,
                )
                return 0, 0
            self._in_flight_dedupes.add(dedupe_tuple)

        claim_id: int | None = None
        claim_resumed = False
        sent = 0
        failed = 0
        claim_completed = False
        try:
            cat_visible, cat_key = await self._check_event_category_visibility(
                event, subcat=subcat
            )
            if cat_visible is None:
                # Fail closed on DB error — do NOT claim so next tick retries safely
                claim_completed = True
                return 0, 0
            if not cat_visible:
                logger.info(
                    "Suppressed %s notification for event_id=%s (category '%s' hidden for public)",
                    kind,
                    event_id,
                    cat_key,
                )
                await self._claim_notification_identity(
                    event_id,
                    kind,
                    dedupe_key,
                    legacy_dedupe_keys=legacy_dedupe_keys,
                    suppressed=True,
                    suppressed_reason=f"category_hidden:{cat_key}",
                )
                claim_completed = True
                return 0, 0

            # DB-enforced atomic claim BEFORE any user loop / Telegram send_message!
            claim = await self._claim_notification_identity(
                event_id,
                kind,
                dedupe_key,
                legacy_dedupe_keys=legacy_dedupe_keys,
                force_resume=force_resume,
            )
            if not claim.get("claimed"):
                logger.debug(
                    "Skipped duplicate notification (already claimed/sent): event_id=%s kind=%s dedupe=%s status=%s",
                    event_id,
                    kind,
                    dedupe_key,
                    claim.get("status"),
                )
                claim_completed = True
                return 0, 0

            claim_id = claim.get("claim_id")
            claim_resumed = bool(claim.get("resumed"))

            is_alpha_claim = event.get("event_type") == "alpha_points"
            try:
                users = await self.db.get_notifiable_users(
                    category_key=cat_key, is_alpha_claim=is_alpha_claim
                )
            except TypeError:
                try:
                    users = await self.db.get_notifiable_users(category_key=cat_key)
                except TypeError:
                    users = await self.db.get_notifiable_users()

            # Strict server-side BME Premium notification gating (when PREMIUM_ENABLED=true)
            if (
                users
                and self.subscription_service is not None
                and getattr(self.subscription_service, "premium_enabled", False)
            ):
                gated_users: list[dict[str, Any]] = []
                for u_row in users:
                    if await self.subscription_service.has_notification_access(
                        int(u_row["id"]),
                        cat_key,
                        kind=kind,
                        event_type=event.get("event_type"),
                    ):
                        gated_users.append(u_row)
                users = gated_users

            if not users:
                await self._finalize_notification_claim(
                    claim_id, event_id, kind, dedupe_key, status="sent", sent_count=0, failed_count=0
                )
                claim_completed = True
                return 0, 0

            # Pre-render ONLY the languages actually present among recipients
            present_langs = sorted({normalize_lang(u.get("language")) for u in users})
            rendered_texts: dict[str, str] = {}
            default_kbs: dict[str, ReplyKeyboardMarkup] = {}
            for lang in present_langs:
                rendered_texts[lang] = await message_builder(lang)
                mm_rows, _ = await build_main_menu_layout(self.db, lang, cache=self.cache)
                default_kbs[lang] = build_reply_keyboard(mm_rows)

            batch_size = max(1, int(self.rate_per_second))
            counters = {"blocked_403": 0, "retried_429": 0, "other_err": 0, "html_fallback": 0}
            has_per_user_claim = hasattr(self.db, "claim_user_notification_delivery")
            for start in range(0, len(users), batch_size):
                batch = users[start : start + batch_size]
                loop_start = asyncio.get_running_loop().time()
                prefetched = await self._prefetch_batch_sessions([int(u["id"]) for u in batch])

                async def _deliver_one(u_row: dict[str, Any]) -> bool | None:
                    uid = int(u_row["id"])
                    if has_per_user_claim:
                        can_send = await self.db.claim_user_notification_delivery(
                            claim_id=claim_id,
                            event_id=event_id,
                            kind=kind,
                            dedupe_key=dedupe_key,
                            user_id=uid,
                            retry_failed=claim_resumed,
                        )
                        if not can_send:
                            logger.debug(
                                "Skipped already-delivered user: event_id=%s kind=%s dedupe=%s user_id=%s",
                                event_id,
                                kind,
                                dedupe_key,
                                uid,
                            )
                            return None
                    delivered = False
                    try:
                        u_lang = normalize_lang(u_row.get("language"))
                        kb = await self._keyboard_for_user(
                            uid, u_lang, default_kbs, prefetched_sessions=prefetched
                        )
                        async with self._send_sem:
                            ok = await self._send_one(
                                uid, rendered_texts[u_lang], kb, counters=counters
                            )
                        if has_per_user_claim and hasattr(self.db, "mark_user_notification_delivery"):
                            await self.db.mark_user_notification_delivery(
                                event_id=event_id,
                                kind=kind,
                                dedupe_key=dedupe_key,
                                user_id=uid,
                                status=("sent" if ok else "failed"),
                            )
                        delivered = True
                        return ok
                    except BaseException:
                        if not delivered and has_per_user_claim and hasattr(self.db, "mark_user_notification_delivery"):
                            try:
                                await self.db.mark_user_notification_delivery(
                                    event_id=event_id,
                                    kind=kind,
                                    dedupe_key=dedupe_key,
                                    user_id=uid,
                                    status="failed",
                                )
                            except Exception:  # noqa: BLE001
                                pass
                        raise

                batch_results = await asyncio.gather(*(_deliver_one(u) for u in batch))
                for ok in batch_results:
                    if ok is None:
                        continue
                    if ok:
                        sent += 1
                    else:
                        failed += 1
                if start + batch_size < len(users):
                    elapsed = asyncio.get_running_loop().time() - loop_start
                    if elapsed < 1.0:
                        await asyncio.sleep(1.0 - elapsed)

            final_status = "sent" if (sent > 0 or failed == 0) else "failed"
            try:
                await self._finalize_notification_claim(
                    claim_id,
                    event_id,
                    kind,
                    dedupe_key,
                    status=final_status,
                    sent_count=sent,
                    failed_count=failed,
                )
            except Exception as log_exc:  # noqa: BLE001
                logger.warning(
                    "notifications_log finalization failed after sending %d messages for event_id=%s kind=%s (%s)",
                    sent,
                    event_id,
                    kind,
                    log_exc,
                )
            claim_completed = True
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
        except BaseException:
            if claim_id is not None and not claim_completed:
                try:
                    await self._finalize_notification_claim(
                        claim_id,
                        event_id,
                        kind,
                        dedupe_key,
                        status="claimed",
                        sent_count=sent,
                        failed_count=failed,
                    )
                except Exception:  # noqa: BLE001
                    pass
            raise
        finally:
            self._in_flight_dedupes.discard(dedupe_tuple)

    async def _resolve_shared_quote(
        self,
        token: str | None,
        *,
        surface: str,
        now_utc: datetime | None = None,
    ) -> Any | None:
        if self.price_service is None or not token:
            return None
        tok = str(token).strip()
        if not tok:
            return None
        if hasattr(self.price_service, "resolve_reward_quote"):
            return await self.price_service.resolve_reward_quote(
                tok, surface=surface, now_utc=now_utc
            )
        return self.price_service.get_cached_quote(tok, now_utc=now_utc)

    async def notify_new_event(
        self,
        event: dict[str, Any],
        *,
        now_utc: datetime | None = None,
        dedupe_key: str = "new_event",
    ) -> tuple[int, int]:
        event_id = str(event["id"])
        subcat = await self.db.get_subcategory(event["subcategory_id"])
        raw_official_url = event.get("official_url") or ""
        det_en = await self.db.get_event_detail(event_id, "en")
        shared_tok: str | None = None
        etype = str(event.get("event_type") or "")
        extra_en = (det_en or {}).get("extra_json") or {}
        if etype in ("alpha_trading", "alpha_points", "booster"):
            shared_tok = str(extra_en.get("token") or event.get("prize_token") or "").strip() or None
        elif etype == "pre_tge":
            _, shared_tok = extract_nonstable_amount_and_token(
                extra_en.get("total_tokens_text") or (det_en or {}).get("reward_text") or event.get("prize_pool_text"),
                None,
                extra_en.get("token") or extra_en.get("raise_asset") or event.get("prize_token"),
            )
        else:
            _, shared_tok = extract_nonstable_amount_and_token(
                event.get("prize_pool_text") or (det_en or {}).get("reward_text"),
                event.get("prize_pool_amount"),
                event.get("prize_token"),
            )
        shared_quote = await self._resolve_shared_quote(
            shared_tok, surface=f"notify_new_{etype or 'event'}", now_utc=now_utc
        )

        async def _build(lang: str) -> str:
            detail = (
                det_en
                if lang == "en"
                else (await self.db.get_event_detail(event_id, lang) or det_en)
            )
            if event.get("event_type") == "alpha_trading":
                return render_alpha_trading_notification_short(
                    event,
                    detail,
                    lang,
                    kind="new_event",
                    price_quote=shared_quote,
                    now_utc=now_utc,
                    show_price_unavailable=(self.price_service is not None),
                )
            if event.get("event_type") == "alpha_points":
                return render_alpha_points_details_alert(
                    event,
                    detail,
                    lang,
                    price_quote=shared_quote,
                    now_utc=now_utc,
                    show_price_unavailable=(self.price_service is not None),
                )
            if event.get("event_type") == "pre_tge":
                return render_pre_tge_new_notification(
                    event,
                    detail,
                    lang,
                    price_quote=shared_quote,
                    now_utc=now_utc,
                    show_price_unavailable=(self.price_service is not None),
                )
            if event.get("event_type") == "defi":
                vault = (
                    await self.db.get_defi_vault(event_id)
                    if hasattr(self.db, "get_defi_vault")
                    else None
                )
                if is_defi_equal_share(event, detail, vault):
                    onchain_stats = (
                        await self.db.get_defi_onchain_stats(event_id)
                        if vault and hasattr(self.db, "get_defi_onchain_stats")
                        else None
                    )
                    return render_defi_equal_share_notification(
                        event,
                        detail,
                        lang,
                        vault=vault,
                        onchain_stats=onchain_stats,
                        price_quote=shared_quote,
                        now_utc=now_utc,
                        show_price_unavailable=(self.price_service is not None),
                    )
            title = (detail or {}).get("title") or "Binance Event"
            cat_label = (
                f"{subcat['category_name_bn']} / {subcat['name_bn']}"
                if lang == "bn" and subcat
                else f"{subcat['category_name_en']} / {subcat['name_en']}"
                if subcat
                else event["event_type"]
            )
            extra = (detail or {}).get("extra_json") or {}
            dates_unknown = bool(extra.get("dates_missing"))
            target_start = None if dates_unknown else event.get("start_at")
            target_end = (
                None
                if dates_unknown
                else (_parse_iso_or_utc_dt(extra.get("deposit_close_at")) or event.get("end_at"))
            )
            cd_lines = build_event_countdown_lines(
                str(event.get("status") or "running"),
                target_start,
                target_end,
                lang,
                now_utc=now_utc,
                omit_when_unknown=True,
            )
            end_block = (
                "\n".join(cd_lines)
                if cd_lines
                else f"⏰ {t(lang, 'ends_label')}: {escape(format_utc_dhaka(event.get('end_at'), lang))}"
            )
            raw_pool = event.get("prize_pool_text") or t(lang, "not_published")
            prize_disp, pool_tok, pool_miss = format_nonstable_reward_value(
                raw_pool,
                event.get("prize_pool_amount"),
                event.get("prize_token"),
                price_quote=shared_quote,
            )
            msg = t(
                lang,
                "notif_new_event",
                title=escape(title),
                category=escape(cat_label),
                prize_pool=prize_disp,
                end_time=end_block,
                official_url=format_official_hyperlink(raw_official_url, lang, with_icon=False),
            )
            if pool_tok and pool_miss:
                msg = f"{msg}\n{format_price_unavailable_line(pool_tok, lang)}"
            return msg

        return await self.broadcast(
            event, "new_event", dedupe_key, _build, subcat=subcat
        )

    async def notify_pre_tge_commit_started(
        self,
        event: dict[str, Any],
        *,
        now_utc: datetime | None = None,
    ) -> tuple[int, int]:
        """Notify subscribed Web3 users once when a Pre-TGE commit window starts."""
        event_id = str(event["id"])
        subcat = await self.db.get_subcategory(int(event["subcategory_id"]))

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            return render_pre_tge_commit_started_notification(
                event, detail, lang, now_utc=now_utc
            )

        return await self.broadcast(
            event, "pre_tge_commit_started", "pre_tge_commit_started", _build, subcat=subcat
        )

    async def notify_pre_tge_commit_ended(
        self,
        event: dict[str, Any],
        *,
        now_utc: datetime | None = None,
    ) -> tuple[int, int]:
        """Notify subscribed Web3 users once when a Pre-TGE commit window ends."""
        event_id = str(event["id"])
        subcat = await self.db.get_subcategory(int(event["subcategory_id"]))

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            return render_pre_tge_commit_ended_notification(
                event, detail, lang, now_utc=now_utc
            )

        return await self.broadcast(
            event, "pre_tge_commit_ended", "pre_tge_commit_ended", _build, subcat=subcat
        )

    async def notify_pre_tge_allocation(
        self,
        event: dict[str, Any],
        *,
        allocation_result: dict[str, Any] | None = None,
    ) -> tuple[int, int]:
        """Notify subscribed Web3 users once when official source publishes Pre-TGE allocation result."""
        event_id = str(event["id"])
        res = allocation_result
        if res is None:
            det_en = await self.db.get_event_detail(event_id, "en") or {}
            res = (det_en.get("extra_json") or {}).get("allocation_result")
        if not isinstance(res, dict) or not (res.get("total_committed_bnb") or res.get("oversubscription")):
            return 0, 0
        res_hash = str(res.get("result_hash") or hashlib.sha256(str(sorted(res.items())).encode("utf-8")).hexdigest()[:16])
        dedupe_key = f"pre_tge_alloc:{res_hash}"
        subcat = await self.db.get_subcategory(int(event["subcategory_id"]))

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            return render_pre_tge_allocation_notification(
                event, detail, lang, allocation_result=res
            )

        return await self.broadcast(
            event, "pre_tge_allocation", dedupe_key, _build, subcat=subcat
        )

    async def notify_defi_equal_share_update(
        self,
        event: dict[str, Any],
        onchain_stats: dict[str, Any],
        *,
        dedupe_key: str,
        now_utc: datetime | None = None,
    ) -> tuple[int, int]:
        """Broadcast material participant/per-person change for an Equal-Share DeFi event."""
        event_id = str(event["id"])
        subcat = await self.db.get_subcategory(event["subcategory_id"])

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            return render_defi_equal_share_update_notification(
                event, detail, onchain_stats, lang, now_utc=now_utc
            )

        return await self.broadcast(
            event, "defi_equal_share_update", dedupe_key, _build, subcat=subcat
        )

    async def notify_booster_slots_low(
        self,
        event: dict[str, Any],
        *,
        joined_count: int,
        total_slots: int,
        remaining_slots: int,
        threshold_key: str,
        data_at: Any = None,
        now_utc: datetime | None = None,
    ) -> tuple[int, int]:
        """Broadcast Booster slot-low alert (<=10% or <=1,000 remaining), once per threshold."""
        event_id = str(event["id"])
        subcat = await self.db.get_subcategory(event["subcategory_id"])

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            return render_booster_slots_low_notification(
                event,
                detail,
                lang,
                joined_count=joined_count,
                total_slots=total_slots,
                remaining_slots=remaining_slots,
                data_at=data_at,
                now_utc=now_utc,
            )

        return await self.broadcast(
            event, "booster_slots_low", threshold_key, _build, subcat=subcat
        )

    async def notify_booster_slots_full(
        self,
        event: dict[str, Any],
        *,
        joined_count: int,
        total_slots: int,
        data_at: Any = None,
        now_utc: datetime | None = None,
    ) -> tuple[int, int]:
        """Broadcast Booster slots-full alert once per campaign."""
        event_id = str(event["id"])
        subcat = await self.db.get_subcategory(event["subcategory_id"])

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            return render_booster_slots_full_notification(
                event,
                detail,
                lang,
                joined_count=joined_count,
                total_slots=total_slots,
                data_at=data_at,
                now_utc=now_utc,
            )

        return await self.broadcast(
            event, "booster_slots_full", "slots_full", _build, subcat=subcat
        )

    async def notify_booster_claim_ending(
        self,
        event: dict[str, Any],
        *,
        claim_deadline_at: datetime,
        now_utc: datetime | None = None,
    ) -> tuple[int, int]:
        """Broadcast Booster claim-deadline warning (24h before claim closes)."""
        event_id = str(event["id"])
        subcat = await self.db.get_subcategory(event["subcategory_id"])

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            return render_booster_claim_ending_notification(
                event, detail, lang, claim_deadline_at=claim_deadline_at, now_utc=now_utc
            )

        return await self.broadcast(
            event, "booster_claim_ending", "booster_claim_24h", _build, subcat=subcat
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
        claim = await self._claim_notification_identity(event_id, "new_event", dedupe_key)
        if not claim.get("claimed"):
            return False
        claim_id = claim.get("claim_id")

        owner_user = await self.db.get_user(self.owner_telegram_id)
        lang = normalize_lang(owner_user.get("language") if owner_user else "en")
        detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
            event_id, "en"
        )
        title = (detail or {}).get("title") or "Spot Trading Tournament"
        raw_short = str((detail or {}).get("short_title") or "").strip()
        if raw_short and len(raw_short) <= 30 and title.startswith(raw_short) and len(title) > len(raw_short):
            short_title = title
        else:
            short_title = (raw_short or title).strip()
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

        pending_session_save: tuple[str, dict[str, Any], list[list[str]]] | None = None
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
            pending_session_save = (active_screen or "owner_menu", existing_map, new_rows)
            kb = build_reply_keyboard(new_rows)

        ok = await self._send_one(self.owner_telegram_id, text, kb)
        if ok:
            if pending_session_save is not None:
                scr, emap, nrows = pending_session_save
                saved = await self.db.save_user_session(
                    self.owner_telegram_id,
                    screen=scr,
                    language=lang,
                    button_map=emap,
                    keyboard_rows=nrows,
                    state_json=dict((session or {}).get("state_json") or {}),
                )
                if self.cache is not None:
                    self.cache.set_session(self.owner_telegram_id, saved)
        await self._finalize_notification_claim(
            claim_id,
            event_id,
            "new_event",
            dedupe_key,
            status=("sent" if ok else "failed"),
            sent_count=(1 if ok else 0),
            failed_count=(0 if ok else 1),
        )
        return ok

    async def notify_admins_pending_review(
        self,
        event: dict[str, Any],
        *,
        review_reason: str | None = None,
    ) -> tuple[int, int]:
        """Notify owner + appointed admins immediately when an event enters needs_review.

        - Admin-only (public users never see it; public subscriptions & category visibility do not affect it).
        - Deduplicated per (event_id, reason_hash): unchanged re-checks never re-notify;
          a material change in review_reason allows one new notification.
        - Attaches a Reply Keyboard button opening that event's review card without hijacking
          active wizard/edit/confirm screens, and marks the sent message ID as protected.
        """
        if self.bot is None:
            return 0, 0
        if not event.get("needs_review") or event.get("status") == "deleted" or event.get("is_hidden"):
            return 0, 0

        event_id = str(event["id"])
        raw_reason = str(review_reason if review_reason is not None else (event.get("review_reason") or "")).strip()
        norm_reason = " ".join(raw_reason.lower().split())
        reason_hash = hashlib.sha256(norm_reason.encode("utf-8")).hexdigest()[:16]
        dedupe_key = f"pending_review:{reason_hash}"

        inflight_key = (event_id, "pending_review", dedupe_key)
        async with self._broadcast_lock:
            if inflight_key in self._in_flight_dedupes:
                return 0, 0
            self._in_flight_dedupes.add(inflight_key)

        claim_id: int | None = None
        claim_completed = False
        sent = 0
        failed = 0
        try:
            claim = await self._claim_notification_identity(event_id, "pending_review", dedupe_key)
            if not claim.get("claimed"):
                claim_completed = True
                return 0, 0
            claim_id = claim.get("claim_id")
            # Collect owner + all appointed admins (NEVER public users)
            admin_ids: list[int] = []
            seen_aids: set[int] = set()
            try:
                for adm in await self.db.list_admins():
                    aid = int(adm["user_id"])
                    if aid not in seen_aids:
                        seen_aids.add(aid)
                        admin_ids.append(aid)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not load admins for pending-review notify: %s", type(exc).__name__)
            if self.owner_telegram_id and int(self.owner_telegram_id) not in seen_aids:
                admin_ids.insert(0, int(self.owner_telegram_id))

            if not admin_ids:
                return 0, 0

            subcat = await self.db.get_subcategory(int(event["subcategory_id"]))
            cat_key = str((subcat or {}).get("category_key") or "")
            sub_key = str((subcat or {}).get("key") or "")
            det_en = await self.db.get_event_detail(event_id, "en")
            det_bn = await self.db.get_event_detail(event_id, "bn")
            from bot.services.events import classify_review_sector, review_sector_display
            from bot.formatting import format_dhaka_time_short

            sector_key = classify_review_sector(
                event,
                category_key=cat_key,
                subcategory_key=sub_key,
                detail=det_en,
            )
            now_dt = datetime.now(timezone.utc)

            busy_prefixes = ("wiz_", "adm_edit_", "adm_evid_", "adm_del_", "adm_add_admin", "adm_after1000")
            sent = 0
            failed = 0

            for aid in admin_ids:
                u_row = await self.db.get_user(aid)
                lang = normalize_lang(u_row.get("language") if u_row else "en")
                det = (det_bn or det_en) if lang == "bn" else (det_en or det_bn)
                title = (det or {}).get("title") or event.get("source_event_id") or "Pending Event"
                short_title = ((det or {}).get("short_title") or title)[:26].strip()
                _, sector_label = review_sector_display(sector_key, lang)
                reason_disp = format_review_reason(raw_reason, lang)
                recv_dhaka = format_dhaka_time_short(now_dt, lang)
                text = t(
                    lang,
                    "admin_notif_pending_review",
                    sector=escape(sector_label),
                    title=escape(title),
                    reason=escape(reason_disp),
                    received_time=escape(recv_dhaka),
                )

                session = await load_user_session(self.db, aid, cache=self.cache)
                active_screen = str((session or {}).get("screen") or "")
                is_busy = any(active_screen.startswith(p) for p in busy_prefixes)

                pending_save: tuple[str, dict[str, Any], list[list[str]]] | None = None
                if is_busy and session and session.get("keyboard_rows"):
                    kb = build_reply_keyboard(session["keyboard_rows"])
                else:
                    open_btn = t(lang, "btn_admin_open_review_card", short_title=short_title)
                    existing_rows = list((session or {}).get("keyboard_rows") or [])
                    existing_map = dict((session or {}).get("button_map") or {})
                    if not existing_rows:
                        panel_lbl = t(lang, "btn_admin_panel")
                        existing_rows = [[panel_lbl]]
                        existing_map[panel_lbl] = {"action": "adm_menu"}
                    new_rows = [[open_btn]] + [r for r in existing_rows if open_btn not in r]
                    existing_map[open_btn] = {
                        "action": "adm_rev_card",
                        "event_id": event_id,
                        "category_key": sector_key,
                    }
                    pending_save = (active_screen or "admin_menu", existing_map, new_rows)
                    kb = build_reply_keyboard(new_rows)

                ok = await self._send_one(aid, text, kb)
                if ok:
                    sent += 1
                    if pending_save is not None:
                        scr, emap, nrows = pending_save
                        saved = await self.db.save_user_session(
                            aid,
                            screen=scr,
                            language=lang,
                            button_map=emap,
                            keyboard_rows=nrows,
                            state_json=dict((session or {}).get("state_json") or {}),
                        )
                        if self.cache is not None:
                            self.cache.set_session(aid, saved)
                else:
                    failed += 1

            await self._finalize_notification_claim(
                claim_id,
                event_id,
                "pending_review",
                dedupe_key,
                status=("sent" if (sent > 0 or failed == 0) else "failed"),
                sent_count=sent,
                failed_count=failed,
            )
            claim_completed = True
            return sent, failed
        except BaseException:
            if claim_id is not None and not claim_completed:
                try:
                    await self._finalize_notification_claim(
                        claim_id,
                        event_id,
                        "pending_review",
                        dedupe_key,
                        status="claimed",
                        sent_count=sent,
                        failed_count=failed,
                    )
                except Exception:  # noqa: BLE001
                    pass
            raise
        finally:
            async with self._broadcast_lock:
                self._in_flight_dedupes.discard(inflight_key)

    async def notify_leaderboard_update(
        self,
        event: dict[str, Any],
        snapshot_hash: str,
        top_10: list[dict[str, Any]],
        *,
        binance_updated_at: datetime | None = None,
        received_at: datetime | None = None,
        after_1000_count: int | None = None,
        after_1000_total_volume: Any | None = None,
        rank_1001_volume: Any | None = None,
        ranked_total: int | None = None,
        is_final: bool = False,
        now_utc: datetime | None = None,
    ) -> tuple[int, int]:
        """Broadcast locked Style A leaderboard update card (regular or Final post-end update)."""
        event_id = str(event["id"])
        snap = await self.db.get_latest_leaderboard(event_id)
        detail_en = await self.db.get_event_detail(event_id, "en")
        _, prop_tok, _ = extract_proportional_tier(detail_en or {}, event)
        shared_tok = prop_tok or event.get("prize_token")
        shared_quote = await self._resolve_shared_quote(
            str(shared_tok) if shared_tok else None,
            surface=("final_leaderboard" if is_final else "leaderboard_update"),
            now_utc=now_utc,
        )

        async def _build(lang: str) -> str:
            detail = (
                detail_en
                if lang == "en"
                else (await self.db.get_event_detail(event_id, lang) or detail_en)
            )
            return render_leaderboard_notification_short(
                event,
                detail,
                lang,
                snapshot=snap,
                binance_updated_at=binance_updated_at,
                received_at=received_at,
                after_1000_count=after_1000_count,
                after_1000_total_volume=after_1000_total_volume,
                rank_1001_volume=rank_1001_volume,
                ranked_total=ranked_total,
                price_quote=shared_quote,
                is_final=is_final,
                detail_en=detail_en,
                now_utc=now_utc,
                show_price_unavailable=(self.price_service is not None),
            )

        kind = "final_leaderboard" if is_final else "leaderboard"
        return await self.broadcast(event, kind, snapshot_hash, _build)

    async def notify_spot_countdown(
        self,
        event: dict[str, Any],
        remaining_minutes: int,
        *,
        now_utc: datetime | None = None,
    ) -> tuple[int, int]:
        """Broadcast Internal (Spot) ending countdown alert (2:00, 1:30, 1:00, 0:30 remaining)."""
        event_id = str(event["id"])
        snap = await self.db.get_latest_leaderboard(event_id)
        detail_en = await self.db.get_event_detail(event_id, "en")
        _, prop_tok, _ = extract_proportional_tier(detail_en or {}, event)
        shared_tok = prop_tok or event.get("prize_token")
        shared_quote = await self._resolve_shared_quote(
            str(shared_tok) if shared_tok else None,
            surface="spot_countdown",
            now_utc=now_utc,
        )

        async def _build(lang: str) -> str:
            detail = (
                detail_en
                if lang == "en"
                else (await self.db.get_event_detail(event_id, lang) or detail_en)
            )
            return render_spot_countdown_alert(
                event,
                detail,
                lang,
                remaining_minutes,
                snapshot=snap,
                price_quote=shared_quote,
                now_utc=now_utc,
                detail_en=detail_en,
                show_price_unavailable=(self.price_service is not None),
            )

        dedupe_key = f"countdown_{int(remaining_minutes)}m"
        return await self.broadcast(event, "countdown", dedupe_key, _build)

    async def notify_alpha_round_start(
        self,
        event: dict[str, Any],
        round_info: dict[str, Any],
        *,
        now_utc: datetime | None = None,
    ) -> tuple[int, int]:
        event_id = str(event["id"])
        r_num = int(round_info.get("round_number") or 1)
        det_en = await self.db.get_event_detail(event_id, "en")
        shared_tok = ((det_en or {}).get("extra_json") or {}).get("token") or event.get("prize_token")
        shared_quote = await self._resolve_shared_quote(
            str(shared_tok) if shared_tok else None,
            surface="alpha_round_start",
            now_utc=now_utc,
        )

        async def _build(lang: str) -> str:
            detail = det_en if lang == "en" else (await self.db.get_event_detail(event_id, lang) or det_en)
            return render_alpha_round_start_alert(
                event,
                detail,
                lang,
                round_info,
                price_quote=shared_quote,
                now_utc=now_utc,
                show_price_unavailable=(self.price_service is not None),
            )

        return await self.broadcast(event, "alpha_round_start", f"round_{r_num}_start", _build)

    async def notify_alpha_multiplier_drop(
        self,
        event: dict[str, Any],
        round_num: int,
        end_day: int | None,
        current_mult: str,
        next_mult: str,
        drop_at: datetime,
        *,
        force_resume: bool = False,
    ) -> tuple[int, int]:
        event_id = str(event["id"])
        dedupe_key = build_alpha_mult_drop_identity(
            round_num, current_mult, next_mult, drop_at, phase="advance"
        )
        legacy_keys = (
            [f"round_{round_num}_day_{end_day}_drop"] if end_day is not None else None
        )

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            return render_alpha_multiplier_drop_alert(
                event, detail, lang, round_num, current_mult, next_mult, drop_at
            )

        return await self.broadcast(
            event,
            "alpha_mult_drop",
            dedupe_key,
            _build,
            legacy_dedupe_keys=legacy_keys,
            force_resume=force_resume,
        )

    async def notify_alpha_multiplier_at_drop(
        self,
        event: dict[str, Any],
        round_num: int,
        current_mult: str,
        next_mult: str,
        drop_at: datetime,
        *,
        force_resume: bool = False,
    ) -> tuple[int, int]:
        event_id = str(event["id"])
        dedupe_key = build_alpha_mult_drop_identity(
            round_num, current_mult, next_mult, drop_at, phase="at_drop"
        )

        async def _build(lang: str) -> str:
            detail = await self.db.get_event_detail(event_id, lang) or await self.db.get_event_detail(
                event_id, "en"
            )
            return render_alpha_multiplier_at_drop_alert(
                event, detail, lang, round_num, current_mult, next_mult, drop_at
            )

        return await self.broadcast(
            event,
            "alpha_mult_drop",
            dedupe_key,
            _build,
            force_resume=force_resume,
        )

    async def notify_alpha_round_end(
        self,
        event: dict[str, Any],
        round_info: dict[str, Any],
        hours_left: int,
        *,
        now_utc: datetime | None = None,
    ) -> tuple[int, int]:
        event_id = str(event["id"])
        r_num = int(round_info.get("round_number") or 1)
        det_en = await self.db.get_event_detail(event_id, "en")
        shared_tok = ((det_en or {}).get("extra_json") or {}).get("token") or event.get("prize_token")
        shared_quote = await self._resolve_shared_quote(
            str(shared_tok) if shared_tok else None,
            surface="alpha_round_end",
            now_utc=now_utc,
        )

        async def _build(lang: str) -> str:
            detail = det_en if lang == "en" else (await self.db.get_event_detail(event_id, lang) or det_en)
            return render_alpha_round_end_alert(
                event,
                detail,
                lang,
                round_info,
                hours_left,
                price_quote=shared_quote,
                now_utc=now_utc,
                show_price_unavailable=(self.price_service is not None),
            )

        return await self.broadcast(
            event, "alpha_round_end", f"round_{r_num}_end_{int(hours_left)}h", _build
        )

    async def notify_alpha_claim_deadline(
        self,
        event: dict[str, Any],
        claim_dt: datetime,
        hours_left: int,
    ) -> tuple[int, int]:
        event_id = str(event["id"])

        det_en = await self.db.get_event_detail(event_id, "en")
        shared_tok = ((det_en or {}).get("extra_json") or {}).get("token") or event.get("prize_token")
        shared_quote = await self._resolve_shared_quote(
            str(shared_tok) if shared_tok else None,
            surface="alpha_claim_deadline",
        )

        async def _build(lang: str) -> str:
            detail = det_en if lang == "en" else (await self.db.get_event_detail(event_id, lang) or det_en)
            return render_alpha_claim_deadline_alert(
                event,
                detail,
                lang,
                claim_dt,
                hours_left,
                price_quote=shared_quote,
                show_price_unavailable=(self.price_service is not None),
            )

        return await self.broadcast(
            event, "alpha_claim_deadline", f"claim_{int(hours_left)}h", _build
        )

    async def notify_alpha_points_live(
        self,
        event: dict[str, Any],
        *,
        now_utc: datetime | None = None,
        is_catchup: bool = False,
    ) -> tuple[int, int]:
        """Stage 2 Alpha Points notification when claim window opens live (deduped across restarts)."""
        event_id = str(event["id"])

        det_en = await self.db.get_event_detail(event_id, "en")
        shared_tok = ((det_en or {}).get("extra_json") or {}).get("token") or event.get("prize_token")
        shared_quote = await self._resolve_shared_quote(
            str(shared_tok) if shared_tok else None,
            surface="alpha_points_live",
            now_utc=now_utc,
        )

        async def _build(lang: str) -> str:
            detail = det_en if lang == "en" else (await self.db.get_event_detail(event_id, lang) or det_en)
            return render_alpha_points_live_alert(
                event,
                detail,
                lang,
                price_quote=shared_quote,
                now_utc=now_utc,
                is_catchup=is_catchup,
                show_price_unavailable=(self.price_service is not None),
            )

        return await self.broadcast(event, "alpha_claim_live", "alpha_claim_live", _build)

    async def notify_alpha_points_phase_change(
        self,
        event: dict[str, Any],
        *,
        now_utc: datetime | None = None,
        is_catchup: bool = False,
    ) -> tuple[int, int]:
        """Phase 1 -> Phase 2 threshold drop notification for Alpha Points claims."""
        event_id = str(event["id"])

        det_en = await self.db.get_event_detail(event_id, "en")
        shared_tok = ((det_en or {}).get("extra_json") or {}).get("token") or event.get("prize_token")
        shared_quote = await self._resolve_shared_quote(
            str(shared_tok) if shared_tok else None,
            surface="alpha_points_phase",
            now_utc=now_utc,
        )

        async def _build(lang: str) -> str:
            detail = det_en if lang == "en" else (await self.db.get_event_detail(event_id, lang) or det_en)
            return render_alpha_points_phase_alert(
                event,
                detail,
                lang,
                price_quote=shared_quote,
                now_utc=now_utc,
                is_catchup=is_catchup,
                show_price_unavailable=(self.price_service is not None),
            )

        return await self.broadcast(event, "alpha_claim_phase", "alpha_claim_phase_2", _build)

    async def notify_alpha_points_ending(
        self,
        event: dict[str, Any],
        hours_left: int = 1,
        *,
        now_utc: datetime | None = None,
    ) -> tuple[int, int]:
        """Claim-end warning (e.g. 1h before claim window closes) for Alpha Points claims."""
        event_id = str(event["id"])
        det_en = await self.db.get_event_detail(event_id, "en")
        shared_tok = ((det_en or {}).get("extra_json") or {}).get("token") or event.get("prize_token")
        shared_quote = await self._resolve_shared_quote(
            str(shared_tok) if shared_tok else None,
            surface="alpha_points_ending",
            now_utc=now_utc,
        )

        async def _build(lang: str) -> str:
            detail = det_en if lang == "en" else (await self.db.get_event_detail(event_id, lang) or det_en)
            return render_alpha_points_ending_alert(
                event,
                detail,
                lang,
                hours_left=hours_left,
                price_quote=shared_quote,
                now_utc=now_utc,
                show_price_unavailable=(self.price_service is not None),
            )

        return await self.broadcast(
            event, "alpha_claim_ending", f"alpha_claim_end_{int(hours_left)}h", _build
        )

    async def notify_ending_soon(
        self, event: dict[str, Any], *, now_utc: datetime | None = None
    ) -> tuple[int, int]:
        event_id = str(event["id"])
        raw_official_url = event.get("official_url") or ""
        det_en = await self.db.get_event_detail(event_id, "en")
        shared_tok = ((det_en or {}).get("extra_json") or {}).get("token") or event.get("prize_token")
        if not shared_tok:
            _, shared_tok = extract_nonstable_amount_and_token(
                event.get("prize_pool_text") or (det_en or {}).get("reward_text"),
                event.get("prize_pool_amount"),
                event.get("prize_token"),
            )
        shared_quote = await self._resolve_shared_quote(
            str(shared_tok) if shared_tok else None,
            surface="ending_soon",
            now_utc=now_utc,
        )

        async def _build(lang: str) -> str:
            detail = det_en if lang == "en" else (await self.db.get_event_detail(event_id, lang) or det_en)
            if event.get("event_type") == "alpha_trading":
                return render_alpha_trading_notification_short(
                    event,
                    detail,
                    lang,
                    kind="ending_soon",
                    price_quote=shared_quote,
                    now_utc=now_utc,
                    show_price_unavailable=(self.price_service is not None),
                )
            title = (detail or {}).get("title") or "Binance Event"
            extra = (detail or {}).get("extra_json") or {}
            dates_unknown = bool(extra.get("dates_missing"))
            target_start = None if dates_unknown else event.get("start_at")
            target_end = (
                None
                if dates_unknown
                else (_parse_iso_or_utc_dt(extra.get("deposit_close_at")) or event.get("end_at"))
            )
            cd_lines = build_event_countdown_lines(
                str(event.get("status") or "running"),
                target_start,
                target_end,
                lang,
                now_utc=now_utc,
                omit_when_unknown=True,
            )
            end_block = (
                "\n".join(cd_lines)
                if cd_lines
                else f"⏰ {t(lang, 'ends_label')}: {escape(format_utc_dhaka(event.get('end_at'), lang))}"
            )
            raw_pool = event.get("prize_pool_text") or t(lang, "not_published")
            prize_disp, pool_tok, pool_miss = format_nonstable_reward_value(
                raw_pool,
                event.get("prize_pool_amount"),
                event.get("prize_token"),
                price_quote=shared_quote,
            )
            msg = t(
                lang,
                "notif_ending_soon",
                title=escape(title),
                prize_pool=prize_disp,
                end_time=end_block,
                official_url=format_official_hyperlink(raw_official_url, lang, with_icon=False),
            )
            if pool_tok and pool_miss:
                msg = f"{msg}\n{format_price_unavailable_line(pool_tok, lang)}"
            return msg

        return await self.broadcast(event, "ending_soon", "ending_soon_24h", _build)

    async def notify_event_ended(
        self, event: dict[str, Any], *, now_utc: datetime | None = None
    ) -> tuple[int, int]:
        event_id = str(event["id"])
        snap = await self.db.get_latest_leaderboard(event_id)
        detail_en = await self.db.get_event_detail(event_id, "en")
        if event.get("event_type") in ("alpha_trading", "alpha_points", "booster"):
            shared_tok = ((detail_en or {}).get("extra_json") or {}).get("token") or event.get("prize_token")
        else:
            _, prop_tok, _ = extract_proportional_tier(detail_en or {}, event)
            shared_tok = prop_tok or event.get("prize_token")
        shared_quote = await self._resolve_shared_quote(
            str(shared_tok) if shared_tok else None,
            surface="event_ended",
            now_utc=now_utc,
        )

        async def _build(lang: str) -> str:
            detail = (
                detail_en
                if lang == "en"
                else (await self.db.get_event_detail(event_id, lang) or detail_en)
            )
            return render_event_ended_notification(
                event,
                detail,
                lang,
                snapshot=snap,
                price_quote=shared_quote,
                now_utc=now_utc,
                detail_en=detail_en,
                show_price_unavailable=(self.price_service is not None),
            )

        return await self.broadcast(event, "ended", "ended", _build)

    async def _process_alpha_claim_deadline(
        self, event: dict[str, Any], extra: dict[str, Any], now_dt: datetime
    ) -> None:
        claim_dt = _parse_iso_or_utc_dt(extra.get("claim_deadline_at"))
        if claim_dt is None:
            return
        rem = claim_dt - now_dt
        if timedelta(hours=24) < rem <= timedelta(hours=48):
            await self.notify_alpha_claim_deadline(event, claim_dt, 48)
        elif timedelta(0) < rem <= timedelta(hours=24):
            await self.notify_alpha_claim_deadline(event, claim_dt, 24)

    async def _process_alpha_schedule_alerts(
        self, event: dict[str, Any], now_dt: datetime
    ) -> bool:
        """Process Alpha round start, multiplier drop, round end (24h/1h), and claim deadline alerts.

        Returns True if structured rounds were present and handled.
        """
        det_en = await self.db.get_event_detail(str(event["id"]), "en")
        extra = (det_en or {}).get("extra_json") or {}
        await self._process_alpha_claim_deadline(event, extra, now_dt)

        rounds = _parse_alpha_rounds(extra)
        if not rounds:
            return False

        segs = get_alpha_early_bird_segments(extra.get("early_bird_multipliers"))
        for r in rounds:
            r_start = r["start_at"]
            r_end = r["end_at"]
            r_num = int(r["round_number"])
            if r_start <= now_dt < r_end:
                # 1. Round start notification (within first 12h of round start, deduped once per round)
                if (now_dt - r_start) <= timedelta(hours=12):
                    await self.notify_alpha_round_start(event, r, now_utc=now_dt)

                # 2. Multiplier step-down alerts:
                #    (a) Advance warning once inside (drop_at - 6h, drop_at); NEVER fire stale after drop_at!
                #    (b) At-drop notice once inside [drop_at, min(drop_at + 30m, next_drop_or_round_end))
                for idx in range(len(segs) - 1):
                    cur_seg = segs[idx]
                    nxt_seg = segs[idx + 1]
                    if nxt_seg[2] < cur_seg[2]:
                        drop_at = r_start + timedelta(days=cur_seg[1])
                        until_drop = drop_at - now_dt
                        if timedelta(0) < until_drop <= timedelta(hours=6):
                            await self.notify_alpha_multiplier_drop(
                                event,
                                r_num,
                                cur_seg[1],
                                cur_seg[3],
                                nxt_seg[3],
                                drop_at,
                            )
                        else:
                            next_boundary = (
                                r_start + timedelta(days=nxt_seg[1])
                                if nxt_seg[1] is not None
                                else r_end
                            )
                            drop_window_end = min(drop_at + timedelta(minutes=30), next_boundary, r_end)
                            if drop_at <= now_dt < drop_window_end:
                                await self.notify_alpha_multiplier_at_drop(
                                    event,
                                    r_num,
                                    cur_seg[3],
                                    nxt_seg[3],
                                    drop_at,
                                )

                # 3. Round end warnings at 24h and 1h before round end
                until_end = r_end - now_dt
                if timedelta(hours=1) < until_end <= timedelta(hours=24):
                    await self.notify_alpha_round_end(event, r, 24, now_utc=now_dt)
                elif timedelta(0) < until_end <= timedelta(hours=1):
                    await self.notify_alpha_round_end(event, r, 1, now_utc=now_dt)
        return True

    async def _process_alpha_points_claim_alerts(
        self,
        event: dict[str, Any],
        start_at: datetime,
        end_at: datetime,
        now_dt: datetime,
        *,
        det_en: dict[str, Any] | None = None,
    ) -> None:
        """Fire Stage 2 Live (with catch-up), Phase 2 threshold-drop, and 1h claim-end alerts."""
        # 1. Stage 2: Claim Live (minute-precise + catch-up if bot was asleep while claim is open)
        if start_at <= now_dt < end_at:
            is_live_catchup = (now_dt - start_at) >= timedelta(minutes=2)
            await self.notify_alpha_points_live(
                event, now_utc=now_dt, is_catchup=is_live_catchup
            )

            if det_en is None:
                det_en = await self.db.get_event_detail(str(event["id"]), "en")
            extra = (det_en or {}).get("extra_json") or {}

            # 2. Phase 1 -> Phase 2 threshold drop alert (only when phase2_start_at is parsed)
            p2_start = _parse_iso_or_utc_dt(extra.get("phase2_start_at"))
            if p2_start is not None and p2_start <= now_dt < end_at:
                is_p2_catchup = (now_dt - p2_start) >= timedelta(minutes=2)
                await self.notify_alpha_points_phase_change(
                    event, now_utc=now_dt, is_catchup=is_p2_catchup
                )

            # 3. Claim-end warning (1h before end)
            rem = end_at - now_dt
            if timedelta(0) < rem <= timedelta(hours=1):
                await self.notify_alpha_points_ending(event, hours_left=1, now_utc=now_dt)
            elif (end_at - start_at) > timedelta(hours=25) and rem <= timedelta(hours=24):
                # Multi-day Alpha Points events still get a 24h warning; 24h claims skip duplicate 24h spam on launch
                await self.notify_ending_soon(event, now_utc=now_dt)

    async def process_lifecycle_notifications(
        self,
        now_utc: datetime | None = None,
        *,
        budget_seconds: float = 5.0,
    ) -> dict[str, Any]:
        from bot.perf import GLOBAL_BG_GATE, PRIORITY_P3

        started_m = time.monotonic()
        now_dt = now_utc or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        detail_en_map: dict[str, dict[str, Any] | None] = {}
        if hasattr(self.db, "list_published_non_ended_events_with_both_details"):
            rows_with_det = await self.db.list_published_non_ended_events_with_both_details()
            events = []
            for ev, det_en, _ in rows_with_det:
                events.append(ev)
                detail_en_map[str(ev["id"])] = det_en
        else:
            events = await self.db.list_published_non_ended_events()
        try:
            from bot.perf import record_job_items

            record_job_items(len(events))
        except Exception:
            pass
        # Batch-prefetch already-sent notification keys in 1 query to avoid N*60s DB chatter!
        sent_keys: set[tuple[str, str, str]] = set()
        if events and hasattr(self.db, "list_sent_notification_keys_for_events"):
            try:
                sent_keys = await self.db.list_sent_notification_keys_for_events(
                    [str(ev["id"]) for ev in events]
                )
            except Exception as pref_exc:  # noqa: BLE001
                logger.debug("Batch sent-key prefetch skipped: %s", type(pref_exc).__name__)
                sent_keys = set()

        yielded_budget = False
        yielded_pressure = False
        processed_count = 0
        for idx, event in enumerate(events):
            if idx > 0:
                should_y, _ = await GLOBAL_BG_GATE.yield_unit_if_pressure("lifecycle", priority=PRIORITY_P3)
                if should_y:
                    yielded_pressure = True
                    logger.info("Lifecycle tick yielded on pressure cleanly (%d/%d events)", idx, len(events))
                    break
            if budget_seconds > 0 and (time.monotonic() - started_m) >= budget_seconds:
                yielded_budget = True
                logger.info(
                    "Lifecycle tick yielded cleanly at %.2fs budget (%d/%d events)",
                    budget_seconds,
                    idx,
                    len(events),
                )
                break
            processed_count += 1
            try:
                ev_id = str(event["id"])
                prefetched_en = detail_en_map.get(ev_id) if ev_id in detail_en_map else None
                start_at = event["start_at"]
                end_at = event["end_at"]
                if start_at.tzinfo is None:
                    start_at = start_at.replace(tzinfo=timezone.utc)
                if end_at.tzinfo is None:
                    end_at = end_at.replace(tzinfo=timezone.utc)

                if now_dt >= end_at:
                    # Send ended notification BEFORE flipping status='ended' so a transient failure retries safely
                    if event.get("event_type") == "pre_tge":
                        if (ev_id, "pre_tge_commit_ended", "pre_tge_commit_ended") not in sent_keys:
                            await self.notify_pre_tge_commit_ended({**event, "status": "ended"}, now_utc=now_dt)
                    elif (ev_id, "ended", "ended") not in sent_keys:
                        await self.notify_event_ended({**event, "status": "ended"}, now_utc=now_dt)
                    updated = await self.db.update_event_fields(event["id"], {"status": "ended"})
                    if self.cache is not None:
                        self.cache.invalidate_event(ev_id, event.get("subcategory_id"))
                    if updated.get("event_type") == "alpha_trading":
                        det_en = prefetched_en if ev_id in detail_en_map else await self.db.get_event_detail(ev_id, "en")
                        await self._process_alpha_claim_deadline(
                            updated, (det_en or {}).get("extra_json") or {}, now_dt
                        )
                    elif updated.get("event_type") == "pre_tge":
                        det_en = (prefetched_en if ev_id in detail_en_map else await self.db.get_event_detail(ev_id, "en")) or {}
                        alloc_res = (det_en.get("extra_json") or {}).get("allocation_result")
                        if isinstance(alloc_res, dict) and (
                            alloc_res.get("total_committed_bnb") or alloc_res.get("oversubscription")
                        ):
                            await self.notify_pre_tge_allocation(updated, allocation_result=alloc_res)
                    continue

                if event["status"] == "upcoming" and now_dt >= start_at:
                    event = await self.db.update_event_fields(event["id"], {"status": "running"})
                    if self.cache is not None:
                        self.cache.invalidate_event(ev_id, event.get("subcategory_id"))

                if event["status"] == "running":
                    rem = end_at - now_dt
                    etype = event.get("event_type")
                    if etype == "pre_tge":
                        if (ev_id, "pre_tge_commit_started", "pre_tge_commit_started") not in sent_keys:
                            await self.notify_pre_tge_commit_started(event, now_utc=now_dt)
                        det_p = (prefetched_en if ev_id in detail_en_map else await self.db.get_event_detail(ev_id, "en")) or {}
                        alloc_res = (det_p.get("extra_json") or {}).get("allocation_result")
                        if isinstance(alloc_res, dict) and (
                            alloc_res.get("total_committed_bnb") or alloc_res.get("oversubscription")
                        ):
                            await self.notify_pre_tge_allocation(event, allocation_result=alloc_res)
                    elif etype == "alpha_trading":
                        handled_rounds = await self._process_alpha_schedule_alerts(event, now_dt)
                        if (
                            not handled_rounds
                            and rem <= timedelta(hours=24)
                            and (ev_id, "ending_soon", "ending_soon_24h") not in sent_keys
                        ):
                            await self.notify_ending_soon(event, now_utc=now_dt)
                    elif etype == "alpha_points":
                        await self._process_alpha_points_claim_alerts(
                            event,
                            start_at,
                            end_at,
                            now_dt,
                            det_en=prefetched_en if ev_id in detail_en_map else None,
                        )
                    elif etype == "spot_tournament":
                        if (
                            rem <= timedelta(hours=24)
                            and (ev_id, "ending_soon", "ending_soon_24h") not in sent_keys
                        ):
                            await self.notify_ending_soon(event, now_utc=now_dt)
                        # Internal Ending Countdown alerts at 2:00, 1:30, 1:00, 0:30 remaining
                        if timedelta(minutes=90) < rem <= timedelta(minutes=120):
                            if (ev_id, "countdown", "spot_countdown_120m") not in sent_keys:
                                await self.notify_spot_countdown(event, 120, now_utc=now_dt)
                        elif timedelta(minutes=60) < rem <= timedelta(minutes=90):
                            if (ev_id, "countdown", "spot_countdown_90m") not in sent_keys:
                                await self.notify_spot_countdown(event, 90, now_utc=now_dt)
                        elif timedelta(minutes=30) < rem <= timedelta(minutes=60):
                            if (ev_id, "countdown", "spot_countdown_60m") not in sent_keys:
                                await self.notify_spot_countdown(event, 60, now_utc=now_dt)
                        elif timedelta(0) < rem <= timedelta(minutes=30):
                            if (ev_id, "countdown", "spot_countdown_30m") not in sent_keys:
                                await self.notify_spot_countdown(event, 30, now_utc=now_dt)
                    else:
                        if (
                            rem <= timedelta(hours=24)
                            and (ev_id, "ending_soon", "ending_soon_24h") not in sent_keys
                        ):
                            await self.notify_ending_soon(event, now_utc=now_dt)
                        if etype == "booster":
                            det_b = (prefetched_en if ev_id in detail_en_map else await self.db.get_event_detail(ev_id, "en")) or {}
                            c_dl = _parse_iso_or_utc_dt(
                                (det_b.get("extra_json") or {}).get("claim_deadline_at")
                            )
                            if (
                                c_dl is not None
                                and timedelta(0) < (c_dl - now_dt) <= timedelta(hours=24)
                                and (ev_id, "booster_claim_ending", "booster_claim_24h") not in sent_keys
                            ):
                                await self.notify_booster_claim_ending(
                                    event, claim_deadline_at=c_dl, now_utc=now_dt
                                )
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

        # Also check recently-ended Alpha Trading events for parsed claim deadline warnings (48h/24h)
        if hasattr(self.db, "list_ended_alpha_events_for_claim_alerts"):
            try:
                ended_alphas = await self.db.list_ended_alpha_events_for_claim_alerts(
                    now_utc=now_dt
                )
                for a_ev in ended_alphas:
                    try:
                        det_en = await self.db.get_event_detail(str(a_ev["id"]), "en")
                        await self._process_alpha_claim_deadline(
                            a_ev, (det_en or {}).get("extra_json") or {}, now_dt
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Claim deadline alert check failed for event_id=%s: %s",
                            a_ev.get("id"),
                            exc,
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Ended Alpha claim alert query failed: %s", exc)

        # Rule 4: Also check recently-ended Booster events (within 20d) for post-end claim deadline warnings
        if hasattr(self.db, "list_ended_booster_events_for_claim_alerts"):
            try:
                ended_boosters = await self.db.list_ended_booster_events_for_claim_alerts(
                    now_utc=now_dt
                )
                for b_ev in ended_boosters:
                    try:
                        b_id = str(b_ev["id"])
                        det_b = await self.db.get_event_detail(b_id, "en") or {}
                        c_dl = _parse_iso_or_utc_dt(
                            (det_b.get("extra_json") or {}).get("claim_deadline_at")
                        )
                        if c_dl is not None and timedelta(0) < (c_dl - now_dt) <= timedelta(hours=24):
                            already_sent = (
                                await self.db.has_notification_been_sent(
                                    b_id, "booster_claim_ending", "booster_claim_24h"
                                )
                                if hasattr(self.db, "has_notification_been_sent")
                                else False
                            )
                            if not already_sent:
                                await self.notify_booster_claim_ending(
                                    b_ev, claim_deadline_at=c_dl, now_utc=now_dt
                                )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Ended Booster claim alert check failed for event_id=%s: %s",
                            b_ev.get("id"),
                            exc,
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Ended Booster claim alert query failed: %s", exc)
        return {
            "items": processed_count,
            "outcome": "yielded_pressure" if yielded_pressure else ("yielded_budget" if yielded_budget else "ok"),
        }

    async def resume_incomplete_broadcasts(
        self, *, now_utc: datetime | None = None
    ) -> dict[str, int]:
        """Resume interrupted 'claimed'/'sending' broadcasts after crash/restart without duplicating sent users."""
        if not hasattr(self.db, "list_incomplete_notification_claims"):
            return {"resumed": 0, "closed": 0}
        now_dt = now_utc or datetime.now(timezone.utc)
        claims = await self.db.list_incomplete_notification_claims()
        resumed = 0
        closed = 0
        for claim in claims:
            claim_id = claim.get("id")
            ev_id = claim.get("event_id")
            kind = str(claim.get("kind") or "")
            dedupe_key = str(claim.get("dedupe_key") or "")
            if not ev_id:
                continue
            ev = await self.db.get_event(ev_id)
            if ev is None or not self._is_notifiable_event(ev):
                await self.db.update_notification_claim(claim_id, status="suppressed", suppressed=True, suppressed_reason="notifiable_check_failed_on_resume")
                closed += 1
                continue
            # Re-route supported Alpha / event kinds cleanly through force_resume=True
            if kind == "new_event" and dedupe_key != "owner_missing_event_id":
                det_en = await self.db.get_event_detail(ev_id, "en")
                await self.broadcast(
                    ev,
                    kind,
                    dedupe_key,
                    lambda lang, e=ev, de=det_en: self._render_resume_new_event(e, de, lang, now_dt),
                    force_resume=True,
                )
                resumed += 1
            elif kind == "alpha_mult_drop" and "|" in dedupe_key:
                # Parse canonical r<N>|utc:<YYYY-MM-DDTHH:MMZ>|<cur>-><nxt>|<phase>
                parts = dedupe_key.split("|")
                if len(parts) == 4 and parts[0].startswith("r") and parts[1].startswith("utc:") and "->" in parts[2]:
                    try:
                        r_num = int(parts[0][1:])
                        drop_dt = datetime.strptime(parts[1][4:], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
                        cur_m, nxt_m = parts[2].split("->", 1)
                        if parts[3] == "at_drop":
                            await self.notify_alpha_multiplier_at_drop(ev, r_num, cur_m, nxt_m, drop_dt, force_resume=True)
                        else:
                            await self.notify_alpha_multiplier_drop(ev, r_num, None, cur_m, nxt_m, drop_dt, force_resume=True)
                        resumed += 1
                    except Exception:  # noqa: BLE001
                        await self.db.update_notification_claim(claim_id, status="failed")
                        closed += 1
        return {"resumed": resumed, "closed": closed}

    async def _render_resume_new_event(
        self,
        event: dict[str, Any],
        det_en: dict[str, Any] | None,
        lang: str,
        now_dt: datetime,
    ) -> str:
        eid = str(event["id"])
        detail = det_en if lang == "en" else (await self.db.get_event_detail(eid, lang) or det_en)
        return render_alpha_trading_notification_short(
            event, detail, lang, kind="new_event", now_utc=now_dt
        ) if event.get("event_type") == "alpha_trading" else t(
            lang,
            "notif_new_event",
            cat="",
            title=escape((detail or {}).get("title") or "Event"),
            pool=escape(event.get("prize_pool_text") or t(lang, "not_published")),
            end_time=escape(format_utc_dhaka(event.get("end_at"), lang)),
        )
