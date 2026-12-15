"""Profile / Settings handler: Language toggle, Notifications toggle, About (Reply Keyboard)."""

from __future__ import annotations

from typing import Any

from telegram import Update
from telegram.ext import Application, ContextTypes

from bot.formatting import escape
from bot.handlers.start import (
    get_cached_user,
    show_language_choice,
)
from bot.i18n import normalize_lang, t
from bot.security import resolve_user_role
from bot.services.subscription import mark_locked_label
from bot.ui import show_screen

SUBSCRIPTION_CATEGORIES: tuple[tuple[str, str, str, str], ...] = (
    ("binance_internal", "sub_binance_internal", "🏦", "Binance Internal"),
    ("binance_web3", "sub_binance_web3", "🌐", "Binance Web3"),
    ("binance_alpha", "sub_binance_alpha", "🔺", "Binance Alpha"),
)


def format_subscription_toggle_button(
    icon: str, name: str, enabled: bool
) -> str:
    state = "🟢 ON" if enabled else "🔴 OFF"
    return f"{icon} {name} {state}"


def _build_settings_rows_and_map(
    lang: str,
    notif_on: bool,
    *,
    lock_notifications: bool = False,
) -> tuple[list[list[str]], dict[str, dict[str, Any]]]:
    notif_state = t(lang, "notif_on") if notif_on else t(lang, "notif_off")
    profile_lbl = t(lang, "btn_profile")
    lang_lbl = t(lang, "btn_change_lang")
    notif_lbl = mark_locked_label(
        t(lang, "btn_toggle_notif", notif_state=notif_state),
        is_locked=lock_notifications,
    )
    subs_lbl = mark_locked_label(
        t(lang, "btn_notif_subscription"),
        is_locked=lock_notifications,
    )
    about_lbl = t(lang, "btn_about")
    back_lbl = t(lang, "btn_back")
    main_lbl = t(lang, "btn_main_menu")

    rows = [
        [profile_lbl],
        [lang_lbl],
        [notif_lbl],
        [subs_lbl],
        [about_lbl],
        [back_lbl, main_lbl],
    ]
    bmap = {
        profile_lbl: {"action": "profile_open"},
        lang_lbl: {"action": "settings_lang"},
        notif_lbl: {"action": "settings_toggle_notif"},
        subs_lbl: {"action": "settings_subs"},
        about_lbl: {"action": "settings_about"},
        back_lbl: {"action": "main_menu"},
        main_lbl: {"action": "main_menu"},
    }
    return rows, bmap


async def _should_lock_notifications_in_settings(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    sub_svc = context.bot_data.get("subscription_service")
    if sub_svc is None or not getattr(sub_svc, "premium_enabled", False) or not update.effective_user:
        return False
    uid = int(update.effective_user.id)
    role = await resolve_user_role(context, uid, update=update)
    return not await sub_svc.has_feature_access(uid, "notifications", role=role)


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
    lock_notif = await _should_lock_notifications_in_settings(update, context)
    rows, bmap = _build_settings_rows_and_map(lang, notif_on, lock_notifications=lock_notif)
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
    lock_notif = await _should_lock_notifications_in_settings(update, context)
    rows, bmap = _build_settings_rows_and_map(lang, new_val, lock_notifications=lock_notif)
    await show_screen(
        update,
        context,
        screen="settings",
        text=t(lang, "settings_title", notif_state=notif_state),
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def _get_visible_category_keys(context: ContextTypes.DEFAULT_TYPE) -> set[str]:
    """Return set of category keys currently marked visible in DB/cache."""
    db = context.bot_data.get("db")
    cache = context.bot_data.get("cache")
    cats = None
    if cache is not None:
        hit, cached = cache.get_categories()
        if hit:
            cats = cached
    if cats is None and db is not None and hasattr(db, "list_categories"):
        cats = await db.list_categories()
        if cache is not None:
            cache.set_categories(cats)
    if not cats:
        return {row[0] for row in SUBSCRIPTION_CATEGORIES}
    return {str(c.get("key") or "") for c in cats if c.get("is_visible", True)}


async def show_notification_subscriptions(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    prefix_note: str | None = None,
) -> None:
    """Show independent per-category notification subscription toggles (respecting hidden categories)."""
    user = await get_cached_user(context, update.effective_user.id)
    if not user or not user.get("language"):
        await show_language_choice(update, context)
        return
    lang = normalize_lang(user["language"])
    visible_keys = await _get_visible_category_keys(context)

    sub_svc = context.bot_data.get("subscription_service")
    uid = int(update.effective_user.id)
    role = await resolve_user_role(context, uid, update=update)
    prem_on = sub_svc is not None and getattr(sub_svc, "premium_enabled", False)

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for cat_key, col_name, icon, disp_name in SUBSCRIPTION_CATEGORIES:
        if cat_key not in visible_keys:
            continue
        enabled = bool(user.get(col_name, True))
        cat_locked = prem_on and not await sub_svc.has_feature_access(uid, cat_key, role=role)
        btn_lbl = mark_locked_label(
            format_subscription_toggle_button(icon, disp_name, enabled),
            is_locked=cat_locked,
        )
        rows.append([btn_lbl])
        bmap[btn_lbl] = {
            "action": "settings_sub_toggle",
            "category_key": cat_key,
        }

    # Separate independent Alpha Claim Alert toggle (v1.9.0) — hidden if Binance Alpha category is hidden
    if "binance_alpha" in visible_keys:
        alpha_claim_on = bool(user.get("sub_alpha_claim", True))
        alpha_locked = prem_on and not await sub_svc.has_feature_access(uid, "alpha_points", role=role)
        alpha_claim_lbl = mark_locked_label(
            format_subscription_toggle_button(
                "🎁", t(lang, "alpha_claim_sub_label"), alpha_claim_on
            ),
            is_locked=alpha_locked,
        )
        rows.append([alpha_claim_lbl])
        bmap[alpha_claim_lbl] = {"action": "settings_alpha_claim_toggle"}

    back_lbl = t(lang, "btn_back")
    main_lbl = t(lang, "btn_main_menu")
    rows.append([back_lbl, main_lbl])
    bmap[back_lbl] = {"action": "settings_open"}
    bmap[main_lbl] = {"action": "main_menu"}

    text = t(lang, "notif_subs_title")
    if prefix_note:
        text = f"{prefix_note}\n\n{text}"

    await show_screen(
        update,
        context,
        screen="settings_subs",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def toggle_category_subscription(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    category_key: str,
) -> None:
    """Flip a user's per-category notification subscription (persisted in DB, immediate cache update)."""
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    user_id = update.effective_user.id
    user = await get_cached_user(context, user_id)
    if not user:
        user = await db.upsert_user(user_id, update.effective_user.username)

    cat_info = next(
        (row for row in SUBSCRIPTION_CATEGORIES if row[0] == category_key), None
    )
    visible_keys = await _get_visible_category_keys(context)
    if cat_info is None or category_key not in visible_keys:
        await show_notification_subscriptions(update, context)
        return

    _, col_name, _, disp_name = cat_info
    new_val = not bool(user.get(col_name, True))
    updated = await db.set_user_category_subscription(user_id, category_key, new_val)
    if cache is not None:
        cache.set_user(user_id, updated)

    lang = normalize_lang(updated.get("language"))
    confirm_key = "notif_sub_on_confirm" if new_val else "notif_sub_off_confirm"
    confirm = t(lang, confirm_key, category=escape(disp_name))
    await show_notification_subscriptions(update, context, prefix_note=confirm)


async def toggle_alpha_claim_subscription(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Flip independent Alpha Claim Alert subscription (separate from Binance Alpha category)."""
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    user_id = update.effective_user.id
    user = await get_cached_user(context, user_id)
    if not user:
        user = await db.upsert_user(user_id, update.effective_user.username)

    new_val = not bool(user.get("sub_alpha_claim", True))
    updated = await db.set_user_alpha_claim_subscription(user_id, new_val)
    if cache is not None:
        cache.set_user(user_id, updated)

    lang = normalize_lang(updated.get("language"))
    confirm_key = "alpha_claim_sub_on_confirm" if new_val else "alpha_claim_sub_off_confirm"
    await show_notification_subscriptions(
        update, context, prefix_note=t(lang, confirm_key)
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
