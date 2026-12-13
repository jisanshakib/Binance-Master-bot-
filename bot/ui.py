"""Reply Keyboard UI helpers & durable per-user session state (ZERO inline buttons)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from telegram import ReplyKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest

from bot.formatting import strip_html_to_plain_text

logger = logging.getLogger(__name__)


def _is_html_entity_error(exc: Exception) -> bool:
    err_low = str(exc).lower()
    return any(k in err_low for k in ("parse entities", "can't parse", "entity", "html"))


async def send_html_reply_safe(
    message: Any,
    text: str,
    *,
    reply_markup: ReplyKeyboardMarkup | None = None,
    parse_mode: str | None = ParseMode.HTML,
    error_log: Any | None = None,
    component: str = "telegram",
) -> Any:
    """Send Telegram HTML reply with preview disabled; on entity error, fall back to plain text without raw URL."""
    try:
        return await message.reply_text(
            text=text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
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
            plain_text = strip_html_to_plain_text(text)
            return await message.reply_text(
                text=plain_text,
                parse_mode=None,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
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
) -> Any:
    """Persist per-user screen + exact label->action mapping in DB/cache and send ReplyKeyboard."""
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    user_id = update.effective_user.id

    session = await db.save_user_session(
        user_id,
        screen=screen,
        language=lang,
        button_map=button_map,
        keyboard_rows=rows,
        state_json=state_json or {},
        ttl_seconds=ttl_seconds,
    )
    if cache is not None:
        cache.set_session(user_id, session)

    kb = build_reply_keyboard(rows, one_time=one_time)
    error_log = context.bot_data.get("error_log") if hasattr(context, "bot_data") else None
    return await send_html_reply_safe(
        update.effective_message,
        text,
        parse_mode=parse_mode,
        reply_markup=kb,
        error_log=error_log,
        component="telegram",
    )
