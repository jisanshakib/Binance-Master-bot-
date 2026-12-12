"""Profile / Settings handler: Language toggle, Notifications toggle, About (Reply Keyboard)."""

from __future__ import annotations

from typing import Any

from telegram import Update
from telegram.ext import Application, ContextTypes

from bot.handlers.start import (
    get_cached_user,
    show_language_choice,
)
from bot.i18n import normalize_lang, t
from bot.ui import show_screen


def _build_settings_rows_and_map(
    lang: str, notif_on: bool
) -> tuple[list[list[str]], dict[str, dict[str, Any]]]:
    notif_state = t(lang, "notif_on") if notif_on else t(lang, "notif_off")
    lang_lbl = t(lang, "btn_change_lang")
    notif_lbl = t(lang, "btn_toggle_notif", notif_state=notif_state)
    about_lbl = t(lang, "btn_about")
    back_lbl = t(lang, "btn_back")
    main_lbl = t(lang, "btn_main_menu")

    rows = [
        [lang_lbl],
        [notif_lbl],
        [about_lbl],
        [back_lbl, main_lbl],
    ]
    bmap = {
        lang_lbl: {"action": "settings_lang"},
        notif_lbl: {"action": "settings_toggle_notif"},
        about_lbl: {"action": "settings_about"},
        back_lbl: {"action": "main_menu"},
        main_lbl: {"action": "main_menu"},
    }
    return rows, bmap


async def show_settings(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    user = await get_cached_user(context, update.effective_user.id)
    if not user or not user.get("language"):
        await show_language_choice(update, context)
        return
    lang = normalize_lang(user["language"])
    notif_on = bool(user.get("notifications_on", True))
    notif_state = t(lang, "notif_on") if notif_on else t(lang, "notif_off")
    rows, bmap = _build_settings_rows_and_map(lang, notif_on)
    await show_screen(
        update,
        context,
        screen="settings",
        text=t(lang, "settings_title", notif_state=notif_state),
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def toggle_notifications(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    user = await get_cached_user(context, update.effective_user.id)
    if not user:
        user = await db.upsert_user(
            update.effective_user.id, update.effective_user.username
        )
    new_val = not bool(user.get("notifications_on", True))
    updated = await db.set_user_notifications(update.effective_user.id, new_val)
    if cache is not None:
        cache.set_user(update.effective_user.id, updated)
    lang = normalize_lang(updated.get("language"))
    notif_state = t(lang, "notif_on") if new_val else t(lang, "notif_off")
    rows, bmap = _build_settings_rows_and_map(lang, new_val)
    await show_screen(
        update,
        context,
        screen="settings",
        text=t(lang, "settings_title", notif_state=notif_state),
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def show_about(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    user = await get_cached_user(context, update.effective_user.id)
    lang = normalize_lang(user.get("language") if user else "en")
    back_lbl = t(lang, "btn_back")
    main_lbl = t(lang, "btn_main_menu")
    rows = [[back_lbl, main_lbl]]
    bmap = {
        back_lbl: {"action": "settings_open"},
        main_lbl: {"action": "main_menu"},
    }
    await show_screen(
        update,
        context,
        screen="about",
        text=t(lang, "about_text"),
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


def register_settings_handlers(app: Application) -> None:
    """Settings actions are routed via the central Reply-Keyboard dispatcher in start.py."""
    _ = app
