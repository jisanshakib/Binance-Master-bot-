"""Reply Keyboard UI helpers & durable per-user single-screen state (ZERO inline buttons)."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import time
import weakref
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any

from telegram import ReplyKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, TelegramError, TimedOut

from bot.config import parse_bool_env
from bot.formatting import strip_html_to_plain_text
from bot.perf import GLOBAL_LAG_WATCHDOG, GLOBAL_PERF, get_current_tap

logger = logging.getLogger(__name__)
TELEGRAM_MAX_MESSAGE_LEN = 4096
TELEGRAM_DELETE_MAX_AGE_SECONDS = 48 * 3600  # Telegram bots can only delete own messages <48h old
_SIMPLE_TAG_RE = re.compile(r"<(/?)(b|i|u|s|code|pre|a)\b[^>]*>", re.IGNORECASE)

# Per-user screen transition locks (reclaimed automatically when idle) so rapid taps
# serialize cleanly and never leave orphan bot screen messages.
_USER_SCREEN_LOCKS: "weakref.WeakValueDictionary[int, asyncio.Lock]" = weakref.WeakValueDictionary()

# Bounded registry of protected notification message IDs (new-event, leaderboard,
# ending-soon, ended, alpha alerts, admin pending-review alerts, owner alerts).
# Screen-replace and user-message cleanup MUST NEVER delete any protected message ID.
_PROTECTED_NOTIF_MAX_USERS = 10_000
_PROTECTED_NOTIF_MAX_PER_USER = 500
_PROTECTED_NOTIFICATION_MSG_IDS: "OrderedDict[int, OrderedDict[int, None]]" = OrderedDict()


def mark_protected_notification_message(chat_id: int, sent_msg_or_id: Any) -> int | None:
    """Register a sent notification message ID so single-screen cleanup NEVER deletes it."""
    if sent_msg_or_id is None:
        return None
    if isinstance(sent_msg_or_id, int) and not isinstance(sent_msg_or_id, bool):
        mid: int | None = int(sent_msg_or_id)
    else:
        mid = _extract_sent_message_id(sent_msg_or_id)
    if mid is None:
        return None
    cid = int(chat_id)
    bucket = _PROTECTED_NOTIFICATION_MSG_IDS.get(cid)
    if bucket is None:
        while len(_PROTECTED_NOTIFICATION_MSG_IDS) >= _PROTECTED_NOTIF_MAX_USERS:
            _PROTECTED_NOTIFICATION_MSG_IDS.popitem(last=False)
        bucket = OrderedDict()
        _PROTECTED_NOTIFICATION_MSG_IDS[cid] = bucket
    else:
        _PROTECTED_NOTIFICATION_MSG_IDS.move_to_end(cid)
    bucket[mid] = None
    bucket.move_to_end(mid)
    while len(bucket) > _PROTECTED_NOTIF_MAX_PER_USER:
        bucket.popitem(last=False)
    return mid


def is_protected_notification_message(
    chat_id: int,
    message_id: int | None,
    *,
    session: dict[str, Any] | None = None,
) -> bool:
    """Return True if message_id belongs to a protected notification that must never be deleted."""
    if message_id is None:
        return False
    cid = int(chat_id)
    mid = int(message_id)
    bucket = _PROTECTED_NOTIFICATION_MSG_IDS.get(cid)
    if bucket is not None and mid in bucket:
        return True
    if session and isinstance(session.get("state_json"), dict):
        saved_ids = session["state_json"].get("_protected_notif_msg_ids") or []
        if mid in saved_ids:
            return True
    return False


def _get_user_screen_lock(user_id: int) -> asyncio.Lock:
    uid = int(user_id)
    lock = _USER_SCREEN_LOCKS.get(uid)
    if lock is None:
        lock = asyncio.Lock()
        _USER_SCREEN_LOCKS[uid] = lock
    return lock


def _ensure_utc(dt: datetime | str | None) -> datetime | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(dt, datetime):
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _is_within_delete_window(sent_at: datetime | None, now_utc: datetime) -> bool:
    """Return True if a bot screen message is within Telegram's 48h deletion window."""
    if sent_at is None:
        return True
    sent_utc = _ensure_utc(sent_at)
    if sent_utc is None:
        return True
    age_seconds = (now_utc - sent_utc).total_seconds()
    return age_seconds < TELEGRAM_DELETE_MAX_AGE_SECONDS


def _extract_screen_tracking(
    session: dict[str, Any] | None,
) -> tuple[int | None, datetime | None, list[tuple[int, datetime | None]], str | None, list[list[str]] | None]:
    """Extract persisted screen_message_id, sent_at, extra transient IDs, screen, and keyboard_rows."""
    if not session:
        return None, None, [], None, None
    st = session.get("state_json") or {}
    raw_mid = session.get("screen_message_id")
    if raw_mid is None and isinstance(st, dict):
        raw_mid = st.get("_screen_msg_id")
    msg_id: int | None = None
    if raw_mid is not None:
        try:
            msg_id = int(raw_mid)
        except (TypeError, ValueError):
            msg_id = None

    raw_ts = session.get("screen_message_sent_at")
    if raw_ts is None and isinstance(st, dict):
        raw_ts = st.get("_screen_msg_sent_at")
    sent_at = _ensure_utc(raw_ts)

    extras: list[tuple[int, datetime | None]] = []
    if isinstance(st, dict):
        for item in st.get("_extra_screen_msgs") or []:
            if isinstance(item, dict) and item.get("id") is not None:
                try:
                    extras.append((int(item["id"]), _ensure_utc(item.get("sent_at"))))
                except (TypeError, ValueError):
                    continue
            elif isinstance(item, int):
                extras.append((item, None))

    prev_screen = session.get("screen")
    prev_rows = session.get("keyboard_rows")
    return msg_id, sent_at, extras, prev_screen, prev_rows


async def _load_raw_user_session(
    db: Any,
    user_id: int,
    cache: Any | None = None,
) -> dict[str, Any] | None:
    """Load persisted session without discarding expired-TTL rows (so <48h screen_message_id still deletes)."""
    if cache is not None:
        hit, cached = cache.get_session(user_id)
        if hit and cached is not None:
            return cached
    if db is None or not hasattr(db, "get_user_session"):
        return None
    try:
        return await db.get_user_session(user_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not load raw session for single-screen tracking (uid=%s): %s", user_id, type(exc).__name__)
        return None


async def _safe_delete_screen_message(
    bot: Any,
    chat_id: int,
    message_id: int,
    *,
    session: dict[str, Any] | None = None,
    kind: str = "screen",
) -> bool:
    """Delete an older bot screen or user nav message silently; skip protected notifications; log failures at INFO."""
    if bot is None or not hasattr(bot, "delete_message"):
        return False
    if is_protected_notification_message(chat_id, message_id, session=session):
        logger.info(
            "Skipped deleting protected notification message (chat_id=%s msg_id=%s)",
            chat_id,
            message_id,
        )
        return False
    try:
        await bot.delete_message(chat_id=chat_id, message_id=int(message_id))
        return True
    except (BadRequest, Forbidden, TelegramError) as exc:
        logger.info(
            "Skipped %s delete (chat_id=%s msg_id=%s): %s",
            kind,
            chat_id,
            message_id,
            exc,
        )
        return False
    except Exception as exc:  # noqa: BLE001
        logger.info(
            "Skipped %s delete after unexpected error (chat_id=%s msg_id=%s): %s",
            kind,
            chat_id,
            message_id,
            type(exc).__name__,
        )
        return False


def _is_private_chat(update: Any) -> bool:
    chat = getattr(update, "effective_chat", None)
    if chat is None:
        return True
    ctype = getattr(chat, "type", None)
    if ctype is None:
        return True
    return str(ctype).lower() == "private"


async def _safe_delete_user_trigger_message(
    update: Any,
    bot: Any,
    chat_id: int,
    *,
    keep_message_id: int | None,
    now_utc: datetime,
    session: dict[str, Any] | None = None,
) -> bool:
    """Delete the user's own navigation/consumed-input message in private chat (<48h, never protected)."""
    if not _is_private_chat(update):
        return False
    msg = getattr(update, "effective_message", None)
    if msg is None or getattr(msg, "_bot_deleted_trigger", False):
        return False
    user_mid = _extract_sent_message_id(msg)
    if user_mid is None or user_mid == keep_message_id:
        return False
    msg_date = _ensure_utc(getattr(msg, "date", None))
    if not _is_within_delete_window(msg_date, now_utc):
        logger.info(
            "Skipped deleting user message msg_id=%s in chat_id=%s (>=48h Telegram limit)",
            user_mid,
            chat_id,
        )
        return False
    ok = await _safe_delete_screen_message(
        bot,
        chat_id,
        user_mid,
        session=session,
        kind="user_nav",
    )
    try:
        setattr(msg, "_bot_deleted_trigger", True)
    except Exception:  # noqa: BLE001
        pass
    return ok


def _resolve_chat_id(update: Any, user_id: int) -> int:
    chat = getattr(update, "effective_chat", None)
    if chat is not None and getattr(chat, "id", None) is not None:
        return int(chat.id)
    msg = getattr(update, "effective_message", None)
    if msg is not None and getattr(msg, "chat_id", None) is not None:
        return int(msg.chat_id)
    return int(user_id)


def _extract_sent_message_id(sent_msg: Any) -> int | None:
    if sent_msg is None:
        return None
    mid = getattr(sent_msg, "message_id", None)
    if mid is None and isinstance(sent_msg, dict):
        mid = sent_msg.get("message_id")
    if mid is None:
        return None
    try:
        return int(mid)
    except (TypeError, ValueError):
        return None


def _is_not_modified_error(exc: Exception) -> bool:
    return "message is not modified" in str(exc).lower()


async def _try_edit_screen_in_place(
    bot: Any,
    chat_id: int,
    message_id: int,
    text: str,
    *,
    parse_mode: str | None = ParseMode.HTML,
    error_log: Any | None = None,
    component: str = "telegram",
) -> tuple[bool, Any]:
    """Attempt to edit an existing screen message in place (only valid when ReplyKeyboard is unchanged).

    Returns (succeeded, edited_message_or_none). Falls back cleanly to False on any edit restriction.
    """
    if bot is None or not hasattr(bot, "edit_message_text"):
        return False, None
    safe_text = _cap_telegram_text(text, is_html=(parse_mode == ParseMode.HTML))
    try:
        res = await bot.edit_message_text(
            chat_id=chat_id,
            message_id=int(message_id),
            text=safe_text,
            parse_mode=parse_mode,
            disable_web_page_preview=True,
        )
        return True, res
    except BadRequest as exc:
        if _is_not_modified_error(exc):
            return True, None
        if parse_mode == ParseMode.HTML and _is_html_entity_error(exc):
            logger.warning(
                "Telegram HTML entity error editing %s (%s); retrying plain text",
                component,
                exc,
            )
            if error_log is not None:
                try:
                    await error_log.log(
                        severity="WARNING",
                        component=component,
                        error_type="TelegramHtmlEntityError",
                        message=f"Telegram HTML entity error editing {component}: {exc}",
                        exc=exc,
                        bot_action="stripped HTML tags and retried in-place edit",
                    )
                except Exception:  # noqa: BLE001
                    pass
            plain_text = _cap_telegram_text(strip_html_to_plain_text(safe_text), is_html=False)
            try:
                res = await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=int(message_id),
                    text=plain_text,
                    parse_mode=None,
                    disable_web_page_preview=True,
                )
                return True, res
            except BadRequest as exc2:
                if _is_not_modified_error(exc2):
                    return True, None
                return False, None
            except Exception:  # noqa: BLE001
                return False, None
        return False, None
    except Exception:  # noqa: BLE001
        return False, None


async def _delete_previous_screen_messages(
    bot: Any,
    chat_id: int,
    *,
    candidates: list[tuple[int, datetime | None]],
    keep_message_id: int | None,
    now_utc: datetime,
    session: dict[str, Any] | None = None,
) -> None:
    seen: set[int] = set()
    valid_mids: list[int] = []
    for mid, sent_at in candidates:
        if mid is None or mid == keep_message_id or mid in seen:
            continue
        seen.add(mid)
        if is_protected_notification_message(chat_id, mid, session=session):
            logger.info(
                "Skipped deleting protected notification msg_id=%s in chat_id=%s",
                mid,
                chat_id,
            )
            continue
        if not _is_within_delete_window(sent_at, now_utc):
            logger.info(
                "Skipped deleting screen msg_id=%s in chat_id=%s (>=48h Telegram limit)",
                mid,
                chat_id,
            )
            continue
        valid_mids.append(mid)
    if len(valid_mids) == 1:
        await _safe_delete_screen_message(bot, chat_id, valid_mids[0], session=session, kind="screen")
    elif valid_mids:
        await asyncio.gather(
            *(_safe_delete_screen_message(bot, chat_id, mid, session=session, kind="screen") for mid in valid_mids),
            return_exceptions=True,
        )


def _close_open_html_tags(snippet: str) -> str:
    """Close any unclosed Telegram HTML tags left after a hard length truncation."""
    # Drop any incomplete trailing '<...' tag fragment
    last_lt = snippet.rfind("<")
    last_gt = snippet.rfind(">")
    if last_lt > last_gt:
        snippet = snippet[:last_lt]
    # Drop any incomplete trailing HTML entity like '&am'
    snippet = re.sub(r"&[A-Za-z0-9#]{0,10}$", "", snippet)
    stack: list[str] = []
    for m in _SIMPLE_TAG_RE.finditer(snippet):
        is_close = m.group(1) == "/"
        tag = m.group(2).lower()
        if not is_close:
            stack.append(tag)
        elif stack and tag in stack:
            while stack:
                top = stack.pop()
                if top == tag:
                    break
    if stack:
        snippet += "".join(f"</{tag}>" for tag in reversed(stack))
    return snippet


def _cap_telegram_text(text: str, *, is_html: bool, max_len: int = TELEGRAM_MAX_MESSAGE_LEN) -> str:
    if len(text) <= max_len:
        return text
    suffix = "\n..."
    budget = max(64, max_len - len(suffix) - (32 if is_html else 0))
    cut = text[:budget]
    if "\n" in cut:
        cut = cut.rsplit("\n", 1)[0]
    if is_html:
        cut = _close_open_html_tags(cut)
    return (cut + suffix)[:max_len]


def _is_html_entity_error(exc: Exception) -> bool:
    err_low = str(exc).lower()
    return any(k in err_low for k in ("parse entities", "can't parse", "entity", "html"))


TELEGRAM_SEND_RETRY_DELAYS: tuple[float, ...] = (0.25, 0.60)
TELEGRAM_DELETE_TIMEOUT_SECONDS = 2.0
MAX_BG_DELETE_BACKLOG = 24
_BG_DELETE_LOOP_STATES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, Any]]" = (
    weakref.WeakKeyDictionary()
)


def _get_bg_delete_state(loop: asyncio.AbstractEventLoop | None = None) -> dict[str, Any]:
    eff_loop = loop or asyncio.get_running_loop()
    st = _BG_DELETE_LOOP_STATES.get(eff_loop)
    if st is None:
        st = {"sem": asyncio.Semaphore(2), "backlog": 0}
        _BG_DELETE_LOOP_STATES[eff_loop] = st
        GLOBAL_PERF.bg_delete_backlog = 0
    return st


async def _send_with_transient_retry(coro_factory: Any, *, component: str = "telegram") -> Any:
    """Retry transient Telegram TimedOut / NetworkError up to 2 times with bounded backoff & attribution."""
    attempts = 1 + len(TELEGRAM_SEND_RETRY_DELAYS)
    tm = get_current_tap()
    GLOBAL_PERF.tg_enter("interactive")
    try:
        for idx in range(attempts):
            if tm is not None:
                tm.send_attempts += 1
            t_req0 = time.monotonic()
            try:
                res = await coro_factory()
                req_ms = max(0.0, (time.monotonic() - t_req0) * 1000.0)
                if tm is not None:
                    if idx == 0:
                        tm.send_rtt_ms += req_ms
                    else:
                        tm.send_retry_ms += req_ms
                return res
            except (BadRequest, Forbidden):
                raise
            except (TimedOut, NetworkError) as exc:
                req_ms = max(0.0, (time.monotonic() - t_req0) * 1000.0)
                if tm is not None:
                    if idx == 0:
                        tm.send_rtt_ms += req_ms
                    else:
                        tm.send_retry_ms += req_ms
                if idx + 1 >= attempts:
                    raise
                delay = TELEGRAM_SEND_RETRY_DELAYS[idx]
                logger.warning(
                    "Telegram %s during %s send (attempt %d/%d); retrying in %.2fs",
                    type(exc).__name__,
                    component,
                    idx + 1,
                    attempts,
                    delay,
                )
                t_slp0 = time.monotonic()
                await asyncio.sleep(delay)
                if tm is not None:
                    tm.send_retry_ms += max(0.0, (time.monotonic() - t_slp0) * 1000.0)
    finally:
        GLOBAL_PERF.tg_exit("interactive")


async def send_html_reply_safe(
    message: Any,
    text: str,
    *,
    reply_markup: ReplyKeyboardMarkup | None = None,
    parse_mode: str | None = ParseMode.HTML,
    error_log: Any | None = None,
    component: str = "telegram",
) -> Any:
    """Send Telegram HTML reply with preview disabled; cap <=4096 chars, retry TimedOut, and fall back cleanly on entity error."""
    safe_text = _cap_telegram_text(text, is_html=(parse_mode == ParseMode.HTML))
    try:
        return await _send_with_transient_retry(
            lambda: message.reply_text(
                text=safe_text,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            ),
            component=component,
        )
    except BadRequest as exc:
        if parse_mode == ParseMode.HTML and _is_html_entity_error(exc):
            logger.warning(
                "Telegram HTML entity error in %s (%s); falling back to plain text without raw URL",
                component,
                exc,
            )
            if error_log is not None:
                try:
                    await error_log.log(
                        severity="WARNING",
                        component=component,
                        error_type="TelegramHtmlEntityError",
                        message=(
                            f"Telegram HTML entity error in {component}; "
                            f"sent plain-text fallback without raw URL: {exc}"
                        ),
                        exc=exc,
                        bot_action="stripped HTML tags and retried plain text (no raw URL)",
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("Could not write TelegramHtmlEntityError to error_log")
            plain_text = _cap_telegram_text(strip_html_to_plain_text(safe_text), is_html=False)
            return await _send_with_transient_retry(
                lambda: message.reply_text(
                    text=plain_text,
                    parse_mode=None,
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                ),
                component=component,
            )
        raise


def build_reply_keyboard(
    rows: list[list[str]],
    *,
    one_time: bool = False,
) -> ReplyKeyboardMarkup:
    """Build a persistent, resized Telegram ReplyKeyboardMarkup."""
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        one_time_keyboard=one_time,
        is_persistent=not one_time,
    )


def make_unique_button_labels(
    items: list[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Ensure every button label on a screen is unique while keeping labels mobile-friendly.

    Args:
        items: list of (base_label, item_id) pairs.
    Returns:
        list of (unique_label, item_id) pairs in the same order.
    """
    counts: dict[str, int] = {}
    for label, _ in items:
        counts[label] = counts.get(label, 0) + 1

    seen: set[str] = set()
    result: list[tuple[str, str]] = []
    for label, item_id in items:
        candidate = label
        if counts[label] > 1 or candidate in seen:
            short_code = str(item_id).replace("-", "")[:4].upper()
            # Keep compact for mobile reply keyboards
            trimmed = label[:46].rstrip()
            candidate = f"{trimmed} [{short_code}]"
            idx = 2
            while candidate in seen:
                candidate = f"{trimmed} [{short_code}-{idx}]"
                idx += 1
        seen.add(candidate)
        result.append((candidate, item_id))
    return result


async def load_user_session(
    db: Any,
    user_id: int,
    cache: Any | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any] | None:
    """Load user's active session from cache/DB; returns None if missing or expired."""
    session: dict[str, Any] | None = None
    if cache is not None:
        hit, cached = cache.get_session(user_id)
        if hit:
            session = cached
    if session is None:
        session = await db.get_user_session(user_id)
        if cache is not None and session is not None:
            cache.set_session(user_id, session)

    if session is None:
        return None

    now = now_utc or datetime.now(timezone.utc)
    expires_at = session.get("expires_at")
    if isinstance(expires_at, datetime):
        exp_utc = (
            expires_at.astimezone(timezone.utc)
            if expires_at.tzinfo
            else expires_at.replace(tzinfo=timezone.utc)
        )
        if now >= exp_utc:
            if cache is not None:
                cache.invalidate_session(user_id)
            return None
    return session


async def _save_session_with_screen_msg(
    db: Any,
    user_id: int,
    *,
    screen: str,
    language: str | None,
    button_map: dict[str, Any],
    keyboard_rows: list[list[str]],
    state_json: dict[str, Any],
    ttl_seconds: int,
    screen_message_id: int | None,
    screen_message_sent_at: datetime | None,
) -> dict[str, Any]:
    clean_state = dict(state_json or {})
    clean_state.pop("_extra_screen_msgs", None)
    if screen_message_id is not None:
        clean_state["_screen_msg_id"] = int(screen_message_id)
    else:
        clean_state.pop("_screen_msg_id", None)
    if isinstance(screen_message_sent_at, datetime):
        clean_state["_screen_msg_sent_at"] = screen_message_sent_at.astimezone(timezone.utc).isoformat()
    else:
        clean_state.pop("_screen_msg_sent_at", None)
    try:
        return await db.save_user_session(
            user_id,
            screen=screen,
            language=language,
            button_map=button_map,
            keyboard_rows=keyboard_rows,
            state_json=clean_state,
            ttl_seconds=ttl_seconds,
            screen_message_id=screen_message_id,
            screen_message_sent_at=screen_message_sent_at,
        )
    except TypeError:
        # Compatibility with minimal mock DBs in unit tests
        return await db.save_user_session(
            user_id,
            screen=screen,
            language=language,
            button_map=button_map,
            keyboard_rows=keyboard_rows,
            state_json=clean_state,
            ttl_seconds=ttl_seconds,
        )


def _parse_extra_screen_msgs(raw_extras: Any) -> list[tuple[int, datetime | None]]:
    out: list[tuple[int, datetime | None]] = []
    for item in raw_extras or []:
        if isinstance(item, dict) and item.get("id") is not None:
            try:
                out.append((int(item["id"]), _ensure_utc(item.get("sent_at"))))
            except (TypeError, ValueError):
                continue
        elif isinstance(item, int):
            out.append((item, None))
    return out


def is_single_screen_enabled(context: Any | None = None) -> bool:
    """Return True when single-screen replace/delete mode is active (SINGLE_SCREEN_ENABLED kill-switch)."""
    if context is not None and hasattr(context, "bot_data") and isinstance(context.bot_data, dict):
        settings = context.bot_data.get("settings")
        if settings is not None and hasattr(settings, "single_screen_enabled"):
            return bool(settings.single_screen_enabled)
    return parse_bool_env(os.getenv("SINGLE_SCREEN_ENABLED"), default=True)


async def show_screen(
    update: Update,
    context: Any,
    *,
    screen: str,
    text: str,
    rows: list[list[str]],
    button_map: dict[str, dict[str, Any]],
    lang: str | None,
    state_json: dict[str, Any] | None = None,
    ttl_seconds: int = 86_400,
    one_time: bool = False,
    parse_mode: str | None = ParseMode.HTML,
    prefer_edit: bool = False,
    delete_user_message: bool = True,
    now_utc: datetime | None = None,
    photo_bytes: bytes | None = None,
    photo_file_id_key: tuple[str, str, str, int] | None = None,
) -> Any:
    """Single-screen navigation (switchable via SINGLE_SCREEN_ENABLED env kill-switch).

    When SINGLE_SCREEN_ENABLED=false, sends normally without edit/delete or screen_message_id tracking.
    When enabled (default), prefers edit-in-place when requested & ReplyKeyboard unchanged, else sends
    new + deletes old concurrently (persisted across restarts with zero extra DB reads).
    """
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    bot = getattr(context, "bot", None)
    user_id = update.effective_user.id
    error_log = context.bot_data.get("error_log") if hasattr(context, "bot_data") else None
    market_data = context.bot_data.get("market_data") if hasattr(context, "bot_data") else None

    async def _send_reply_with_optional_photo(kb_markup: ReplyKeyboardMarkup) -> Any:
        if photo_bytes and hasattr(update.effective_message, "reply_photo"):
            cap = text[:1020] + "…" if len(text) > 1024 else text
            # Fast Telegram file_id reuse when cached for the same immutable chart/hourly candle bucket
            if (
                photo_file_id_key is not None
                and market_data is not None
                and hasattr(market_data, "get_cached_photo_file_id")
            ):
                cached_fid = market_data.get_cached_photo_file_id(*photo_file_id_key)
                if cached_fid:
                    try:
                        return await _send_with_transient_retry(
                            lambda: update.effective_message.reply_photo(
                                photo=cached_fid,
                                caption=cap,
                                parse_mode=parse_mode,
                                reply_markup=kb_markup,
                            ),
                            component="telegram",
                        )
                    except BadRequest:
                        pass
            buf = io.BytesIO(photo_bytes)
            buf.name = "chart.png"
            try:
                sent_p = await _send_with_transient_retry(
                    lambda: update.effective_message.reply_photo(
                        photo=buf,
                        caption=cap,
                        parse_mode=parse_mode,
                        reply_markup=kb_markup,
                    ),
                    component="telegram",
                )
            except BadRequest:
                plain_cap = strip_html_to_plain_text(cap)[:1024]
                buf2 = io.BytesIO(photo_bytes)
                buf2.name = "chart.png"
                sent_p = await _send_with_transient_retry(
                    lambda: update.effective_message.reply_photo(
                        photo=buf2,
                        caption=plain_cap,
                        parse_mode=None,
                        reply_markup=kb_markup,
                    ),
                    component="telegram",
                )
            if (
                photo_file_id_key is not None
                and market_data is not None
                and hasattr(market_data, "cache_photo_file_id")
            ):
                photos = getattr(sent_p, "photo", None)
                if isinstance(photos, (list, tuple)) and photos:
                    fid = getattr(photos[-1], "file_id", None)
                    if fid:
                        market_data.cache_photo_file_id(*photo_file_id_key, str(fid))
            return sent_p
        return await send_html_reply_safe(
            update.effective_message,
            text,
            parse_mode=parse_mode,
            reply_markup=kb_markup,
            error_log=error_log,
            component="telegram",
        )

    # Kill-switch: classic multi-message ReplyKeyboard mode (no edit, no delete, no screen tracking)
    if not is_single_screen_enabled(context):
        kb = build_reply_keyboard(rows, one_time=one_time)
        t_send0 = time.monotonic()
        try:
            sent_msg = await _send_reply_with_optional_photo(kb)
        finally:
            if (tm := get_current_tap()) is not None:
                tm.send_ms += max(0.0, (time.monotonic() - t_send0) * 1000.0)
        session = await db.save_user_session(
            user_id,
            screen=screen,
            language=lang,
            button_map=button_map,
            keyboard_rows=rows,
            state_json=dict(state_json or {}),
            ttl_seconds=ttl_seconds,
        )
        session.pop("_prev_screen_message_id", None)
        session.pop("_prev_screen_message_sent_at", None)
        session.pop("_prev_extra_screen_msgs", None)
        if cache is not None:
            cache.set_session(user_id, session)
        return sent_msg

    chat_id = _resolve_chat_id(update, user_id)
    now_dt = _ensure_utc(now_utc) or datetime.now(timezone.utc)
    incoming_txt = (getattr(update.effective_message, "text", None) or "").strip()
    is_slash_cmd = incoming_txt.startswith("/")

    t_lock0 = time.monotonic()
    async with _get_user_screen_lock(user_id):
        if (tm := get_current_tap()) is not None:
            lw = max(0.0, (time.monotonic() - t_lock0) * 1000.0)
            tm.lock_wait_ms += lw
            if lw > 1.0 and not tm.lock_name:
                tm.lock_name = "user_screen_lock"
        # Optional edit-in-place path (only possible when ReplyKeyboard does not change;
        # Telegram editMessageText cannot attach or modify ReplyKeyboardMarkup).
        if prefer_edit and not photo_bytes and not is_slash_cmd and not one_time and bot is not None and hasattr(bot, "edit_message_text"):
            prev_session = await _load_raw_user_session(db, user_id, cache)
            prev_mid, prev_sent_at, extra_msgs, prev_screen, prev_rows = _extract_screen_tracking(
                prev_session
            )
            if (
                prev_mid is not None
                and prev_screen == screen
                and prev_rows == rows
                and _is_within_delete_window(prev_sent_at, now_dt)
            ):
                edited_ok, edited_msg = await _try_edit_screen_in_place(
                    bot,
                    chat_id,
                    prev_mid,
                    text,
                    parse_mode=parse_mode,
                    error_log=error_log,
                    component="telegram",
                )
                if edited_ok:
                    if extra_msgs:
                        await _delete_previous_screen_messages(
                            bot,
                            chat_id,
                            candidates=extra_msgs,
                            keep_message_id=prev_mid,
                            now_utc=now_dt,
                        )
                    session = await _save_session_with_screen_msg(
                        db,
                        user_id,
                        screen=screen,
                        language=lang,
                        button_map=button_map,
                        keyboard_rows=rows,
                        state_json=state_json or {},
                        ttl_seconds=ttl_seconds,
                        screen_message_id=prev_mid,
                        screen_message_sent_at=prev_sent_at or now_dt,
                    )
                    session.pop("_prev_screen_message_id", None)
                    session.pop("_prev_screen_message_sent_at", None)
                    session.pop("_prev_extra_screen_msgs", None)
                    if cache is not None:
                        cache.set_session(user_id, session)
                    if delete_user_message:
                        await _safe_delete_user_trigger_message(
                            update,
                            bot,
                            chat_id,
                            keep_message_id=prev_mid,
                            now_utc=now_dt,
                            session=session,
                        )
                    return edited_msg

        # Capture any cached previous screen ID as fallback for minimal mock DBs (0 DB reads)
        cached_prev_session = None
        if cache is not None:
            hit, c_val = cache.get_session(user_id)
            if hit:
                cached_prev_session = c_val

        # Standard single-screen transition: send new screen FIRST, persist & atomically fetch previous ID, then delete old
        t_ren0 = time.monotonic()
        kb = build_reply_keyboard(rows, one_time=one_time)
        if (tm := get_current_tap()) is not None:
            tm.render_ms += max(0.0, (time.monotonic() - t_ren0) * 1000.0)
        t_send0 = time.monotonic()
        try:
            sent_msg = await _send_reply_with_optional_photo(kb)
        finally:
            if (tm := get_current_tap()) is not None:
                tm.send_ms += max(0.0, (time.monotonic() - t_send0) * 1000.0)
        new_mid = _extract_sent_message_id(sent_msg)
        new_sent_at = now_dt if new_mid is not None else None

        with GLOBAL_PERF.measure_tap_span("prep_ms"):
            session = await _save_session_with_screen_msg(
                db,
                user_id,
                screen=screen,
                language=lang,
                button_map=button_map,
                keyboard_rows=rows,
                state_json=state_json or {},
                ttl_seconds=ttl_seconds,
                screen_message_id=new_mid,
                screen_message_sent_at=new_sent_at,
            )

        # Pop atomic previous-screen metadata returned by DB CTE (0 extra DB reads, restart-safe!)
        has_db_prev = (
            "_prev_screen_message_id" in session
            or "_prev_screen_message_sent_at" in session
            or "_prev_extra_screen_msgs" in session
        )
        raw_prev_mid = session.pop("_prev_screen_message_id", None)
        raw_prev_ts = session.pop("_prev_screen_message_sent_at", None)
        raw_prev_extras = session.pop("_prev_extra_screen_msgs", None)

        prev_mid: int | None = None
        prev_sent_at: datetime | None = None
        extra_msgs: list[tuple[int, datetime | None]] = []
        if has_db_prev:
            if raw_prev_mid is not None:
                try:
                    prev_mid = int(raw_prev_mid)
                except (TypeError, ValueError):
                    prev_mid = None
            prev_sent_at = _ensure_utc(raw_prev_ts)
            extra_msgs = _parse_extra_screen_msgs(raw_prev_extras)
        elif cached_prev_session is not None:
            prev_mid, prev_sent_at, extra_msgs, _, _ = _extract_screen_tracking(cached_prev_session)

        if cache is not None:
            cache.set_session(user_id, session)

        to_delete: list[tuple[int, datetime | None]] = []
        if prev_mid is not None:
            to_delete.append((prev_mid, prev_sent_at))
        if extra_msgs:
            to_delete.extend(extra_msgs)
        del_coros: list[Any] = []
        if to_delete:
            del_coros.append(
                _delete_previous_screen_messages(
                    bot,
                    chat_id,
                    candidates=to_delete,
                    keep_message_id=new_mid,
                    now_utc=now_dt,
                    session=session,
                )
            )
        if delete_user_message:
            del_coros.append(
                _safe_delete_user_trigger_message(
                    update,
                    bot,
                    chat_id,
                    keep_message_id=new_mid,
                    now_utc=now_dt,
                    session=session,
                )
            )
        if del_coros:
            loop = asyncio.get_running_loop()
            del_state = _get_bg_delete_state(loop)
            # Cap & drop excess cosmetic deletes during backlog or severe loop stall so interactive sends NEVER wait
            if (
                del_state["backlog"] >= MAX_BG_DELETE_BACKLOG
                or GLOBAL_PERF.bg_delete_backlog >= MAX_BG_DELETE_BACKLOG
                or GLOBAL_LAG_WATCHDOG.last_lag_ms >= 500.0
            ):
                GLOBAL_PERF.bg_delete_dropped += len(del_coros)
                for c in del_coros:
                    try:
                        c.close()
                    except Exception:  # noqa: BLE001
                        pass
            else:
                del_state["backlog"] += 1
                GLOBAL_PERF.bg_delete_backlog = del_state["backlog"]
                del_sem: asyncio.Semaphore = del_state["sem"]

                async def _bg_cleanup() -> None:
                    cur_task = asyncio.current_task()
                    timer = loop.call_later(TELEGRAM_DELETE_TIMEOUT_SECONDS, lambda: cur_task.cancel() if cur_task and not cur_task.done() else None)
                    GLOBAL_PERF.tg_enter("delete")
                    try:
                        async with del_sem:
                            await asyncio.gather(*del_coros, return_exceptions=True)
                    except asyncio.CancelledError:
                        logger.debug(
                            "Single-screen delete exceeded %.1fs cap for uid=%s (non-fatal)",
                            TELEGRAM_DELETE_TIMEOUT_SECONDS,
                            user_id,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    finally:
                        GLOBAL_PERF.tg_exit("delete")
                        del_state["backlog"] = max(0, int(del_state["backlog"]) - 1)
                        GLOBAL_PERF.bg_delete_backlog = del_state["backlog"]
                        timer.cancel()

                try:
                    task = loop.create_task(_bg_cleanup(), name=f"bme-del-{user_id}")
                    bd_map = getattr(context, "bot_data", None)
                    if isinstance(bd_map, dict):
                        bg_set = bd_map.setdefault("_bg_delete_tasks", set())
                        if isinstance(bg_set, set):
                            bg_set.add(task)
                            task.add_done_callback(bg_set.discard)
                except RuntimeError:
                    await _bg_cleanup()

        return sent_msg


async def send_transient_screen(
    update: Update,
    context: Any,
    text: str,
    *,
    parse_mode: str | None = ParseMode.HTML,
    delete_user_message: bool = False,
    now_utc: datetime | None = None,
) -> Any:
    """Replace current bot screen with a transient progress or validation prompt WITHOUT changing session screen/button_map."""
    if update.effective_user is None or update.effective_message is None:
        return None
    bot_data = context.bot_data if hasattr(context, "bot_data") and isinstance(context.bot_data, dict) else {}
    error_log = bot_data.get("error_log")
    if not is_single_screen_enabled(context):
        return await send_html_reply_safe(
            update.effective_message,
            text,
            parse_mode=parse_mode,
            reply_markup=None,
            error_log=error_log,
            component="telegram",
        )
    db = bot_data.get("db")
    cache = bot_data.get("cache")
    bot = getattr(context, "bot", None)
    user_id = update.effective_user.id
    chat_id = _resolve_chat_id(update, user_id)
    now_dt = _ensure_utc(now_utc) or datetime.now(timezone.utc)

    t_lock0 = time.monotonic()
    async with _get_user_screen_lock(user_id):
        if (tm := get_current_tap()) is not None:
            lw = max(0.0, (time.monotonic() - t_lock0) * 1000.0)
            tm.lock_wait_ms += lw
            if lw > 1.0 and not tm.lock_name:
                tm.lock_name = "user_screen_lock"
        prev_session = await _load_raw_user_session(db, user_id, cache)
        prev_mid, prev_sent_at, extra_msgs, _, _ = _extract_screen_tracking(prev_session)

        sent_msg = await send_html_reply_safe(
            update.effective_message,
            text,
            parse_mode=parse_mode,
            reply_markup=None,
            error_log=error_log,
            component="telegram",
        )
        new_mid = _extract_sent_message_id(sent_msg)
        new_sent_at = now_dt if new_mid is not None else None

        to_delete: list[tuple[int, datetime | None]] = []
        if prev_mid is not None:
            to_delete.append((prev_mid, prev_sent_at))
        if extra_msgs:
            to_delete.extend(extra_msgs)
        if to_delete:
            await _delete_previous_screen_messages(
                bot,
                chat_id,
                candidates=to_delete,
                keep_message_id=new_mid,
                now_utc=now_dt,
                session=prev_session,
            )
        if delete_user_message:
            await _safe_delete_user_trigger_message(
                update,
                bot,
                chat_id,
                keep_message_id=new_mid,
                now_utc=now_dt,
                session=prev_session,
            )

        if db is not None and new_mid is not None and hasattr(db, "update_user_session_screen_message"):
            try:
                updated = await db.update_user_session_screen_message(
                    user_id,
                    screen_message_id=new_mid,
                    screen_message_sent_at=new_sent_at,
                    extra_delete_ids=[],
                )
                if cache is not None and updated is not None:
                    cache.set_session(user_id, updated)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Could not persist transient screen msg id (uid=%s): %s", user_id, type(exc).__name__)

        return sent_msg


async def drain_background_deletes(context: Any, *, timeout_seconds: float = 2.0) -> None:
    """Await any pending non-blocking screen-cleanup delete tasks cleanly (shutdown/test helper)."""
    bd_map = getattr(context, "bot_data", None)
    if not isinstance(bd_map, dict):
        return
    bg_set = bd_map.get("_bg_delete_tasks")
    if not isinstance(bg_set, set) or not bg_set:
        return
    tasks = [t for t in list(bg_set) if not t.done()]
    if not tasks:
        return
    try:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=max(0.05, float(timeout_seconds)))
    except (asyncio.TimeoutError, Exception):  # noqa: BLE001
        for t in tasks:
            if not t.done():
                t.cancel()


async def track_extra_screen_message(
    context: Any,
    user_id: int,
    sent_msg: Any,
    *,
    now_utc: datetime | None = None,
) -> None:
    """Register an auxiliary notice (e.g. rate-limit pause notice) for cleanup on the user's next screen navigation.

    Does NOT delete the user's current active screen and does NOT alter session screen/button_map.
    """
    if not is_single_screen_enabled(context):
        return
    mid = _extract_sent_message_id(sent_msg)
    if mid is None:
        return
    bot_data = context.bot_data if hasattr(context, "bot_data") and isinstance(context.bot_data, dict) else {}
    db = bot_data.get("db")
    cache = bot_data.get("cache")
    now_dt = _ensure_utc(now_utc) or datetime.now(timezone.utc)
    if db is None or not hasattr(db, "update_user_session_screen_message"):
        return
    t_lock0 = time.monotonic()
    async with _get_user_screen_lock(user_id):
        if (tm := get_current_tap()) is not None:
            lw = max(0.0, (time.monotonic() - t_lock0) * 1000.0)
            tm.lock_wait_ms += lw
            if lw > 1.0 and not tm.lock_name:
                tm.lock_name = "user_screen_lock"
        prev_session = await _load_raw_user_session(db, user_id, cache)
        _, _, extra_msgs, _, _ = _extract_screen_tracking(prev_session)
        new_extras: list[dict[str, Any]] = [
            {
                "id": int(em_id),
                "sent_at": em_ts.astimezone(timezone.utc).isoformat() if isinstance(em_ts, datetime) else None,
            }
            for em_id, em_ts in extra_msgs
            if em_id != mid
        ]
        new_extras.append({"id": int(mid), "sent_at": now_dt.isoformat()})
        try:
            updated = await db.update_user_session_screen_message(
                user_id,
                extra_delete_ids=new_extras[-10:],
            )
            if cache is not None and updated is not None:
                cache.set_session(user_id, updated)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not persist extra screen msg id (uid=%s): %s", user_id, type(exc).__name__)
