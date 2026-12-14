"""Start, language selection, Main Menu, and central Reply-Keyboard action router (ZERO inline buttons)."""

from __future__ import annotations

import logging
from datetime import datetime
from html import escape as _html_escape
from typing import Any

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from bot.i18n import BTN_LANG_BN, BTN_LANG_EN, LANG_PROMPT, normalize_lang, t
from bot.security import (
    format_penalty_duration,
    get_configured_owner_id,
    resolve_user_role,
)
from bot.services.subscription import build_webapp_inline_markup
from bot.ui import (
    load_user_session,
    mark_protected_notification_message,
    show_screen,
    track_extra_screen_message,
)

logger = logging.getLogger(__name__)

# Public user screens that accept explicit numeric input (Spot Reward & Alpha Effective Volume Calculators)
USER_TEXT_INPUT_SCREENS = frozenset({"spot_calc_input", "alpha_calc_vol"})

# Admin screens that explicitly accept free-text input from verified admins/owner
ADMIN_TEXT_INPUT_SCREENS = frozenset(
    {
        "adm_add_admin_target",
        "adm_edit_value",
        "adm_after1000_input",
        "adm_evid_input",
        "wiz_title_bn",
        "wiz_title_en",
        "wiz_start_at",
        "wiz_end_at",
        "wiz_prize_pool",
        "wiz_type_fields",
        "wiz_booster_quests",
        "wiz_how_bn",
        "wiz_how_en",
        "wiz_official_url",
    }
)


async def get_cached_user(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> dict[str, Any] | None:
    """Read user language/notification prefs from TTL cache, falling back to DB."""
    cache = context.bot_data.get("cache")
    if cache is not None:
        hit, cached = cache.get_user(user_id)
        if hit:
            return cached
    db = context.bot_data["db"]
    user = await db.get_user(user_id)
    if cache is not None and user is not None:
        cache.set_user(user_id, user)
    return user


async def get_cached_categories(
    context: ContextTypes.DEFAULT_TYPE,
) -> list[dict[str, Any]]:
    cache = context.bot_data.get("cache")
    if cache is not None:
        hit, cached = cache.get_categories()
        if hit and cached is not None:
            return cached
    db = context.bot_data["db"]
    cats = await db.list_categories()
    if cache is not None:
        cache.set_categories(cats)
    return cats


def check_rate_limit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Synchronous backwards-compatible helper (prefer enforce_rate_limit in async handlers)."""
    limiter = context.bot_data.get("rate_limiter")
    if limiter is None or update.effective_user is None:
        return True
    return limiter.allow(update.effective_user.id)


async def enforce_rate_limit(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    now_utc: datetime | None = None,
) -> bool:
    """Enforce 20/min per-public-user rate limit with escalating pauses, single BN/EN notice,
    Owner + Admin server-side exemption, DB persistence, and Owner alert on 24h penalty.

    Returns True if action is permitted; False if paused (handler must stop silently).
    """
    limiter = context.bot_data.get("rate_limiter")
    tg_user = update.effective_user
    if limiter is None or tg_user is None:
        return True

    user_id = int(tg_user.id)

    # Fast O(1) memory path: already-paused spammers (who already received their single notice)
    # are dropped silently BEFORE touching PostgreSQL (prevents DB pool exhaustion DoS!).
    # Owner/admins are never inserted into _penalties (and add_admin clears any prior penalty).
    if hasattr(limiter, "is_silently_paused") and limiter.is_silently_paused(
        user_id, now_utc=now_utc
    ):
        return False

    # Server-side exemption: Owner + appointed admins are NEVER rate-limited
    role = await resolve_user_role(context, user_id, update=update)
    if role in ("owner", "admin"):
        return True

    if not hasattr(limiter, "check"):
        return bool(limiter.allow(user_id))

    decision = limiter.check(user_id, now_utc=now_utc, username=tg_user.username)
    if decision.allowed:
        return True

    db = context.bot_data.get("db")
    # Persist penalty state so pauses & escalation survive restarts (non-fatal if schema not yet re-run)
    if decision.persist_state is not None and db is not None and hasattr(db, "upsert_rate_penalty"):
        try:
            ps = decision.persist_state
            await db.upsert_rate_penalty(
                user_id,
                username=ps.get("username"),
                violation_count=int(ps.get("violation_count") or 0),
                paused_until=ps.get("paused_until"),
                last_violation_at=ps.get("last_violation_at"),
                penalties_today=int(ps.get("penalties_today") or 0),
                penalties_today_date=ps.get("penalties_today_date"),
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Rate-penalty DB persistence skipped for user_id=%s: %s", user_id, exc)

    # Send AT MOST ONE polite BN/EN notice per pause (silent ignore on all subsequent taps during pause)
    if decision.should_notify_user and update.effective_message is not None:
        lang = "en"
        try:
            user_row = await get_cached_user(context, user_id) if db is not None else None
            if user_row and user_row.get("language"):
                lang = normalize_lang(user_row["language"])
        except Exception as exc:  # noqa: BLE001
            logger.debug("Rate-limit notice language fallback for user_id=%s: %s", user_id, type(exc).__name__)
            lang = "en"
        dur_str = format_penalty_duration(decision.penalty_seconds, lang)
        notice_text = t(lang, "rate_limit_paused_notice", duration=dur_str)
        try:
            notice_msg = await update.effective_message.reply_text(
                notice_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            await track_extra_screen_message(context, user_id, notice_msg, now_utc=now_utc)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Failed sending rate-limit notice to user_id=%s: %s", user_id, type(exc).__name__)

    # 24h penalty triggers Owner alert with user_id, username (if known), violation_count (no secrets)
    if decision.trigger_owner_alert:
        owner_id = get_configured_owner_id(context)
        if owner_id is None and db is not None and hasattr(db, "list_admins"):
            try:
                for adm in await db.list_admins():
                    if adm.get("role") == "owner":
                        owner_id = int(adm["user_id"])
                        break
            except Exception as exc:  # noqa: BLE001
                logger.debug("Owner lookup for rate-limit alert failed: %s", type(exc).__name__)
                owner_id = None

        uname_str = f"@{_html_escape(tg_user.username.lstrip('@'))}" if tg_user.username else "unknown"
        bot = getattr(context, "bot", None)
        if owner_id and bot is not None:
            owner_lang = "en"
            try:
                if db is not None:
                    o_row = await get_cached_user(context, owner_id)
                    if o_row and o_row.get("language"):
                        owner_lang = normalize_lang(o_row["language"])
            except Exception as exc:  # noqa: BLE001
                logger.debug("Owner language lookup for rate-limit alert failed: %s", type(exc).__name__)
                owner_lang = "en"
            alert_text = t(
                owner_lang,
                "rate_limit_owner_alert",
                user_id=user_id,
                username=uname_str,
                violations=decision.violation_count,
            )
            try:
                sent_owner_alert = await bot.send_message(
                    chat_id=owner_id,
                    text=alert_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                mark_protected_notification_message(owner_id, sent_owner_alert)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed sending 24h rate-limit owner alert: %s", type(exc).__name__)

        error_log = context.bot_data.get("error_log")
        if error_log is not None:
            try:
                await error_log.log(
                    severity="WARNING",
                    component="telegram",
                    error_type="RateLimit24hPenalty",
                    message=(
                        f"User {user_id} ({tg_user.username or 'no_username'}) "
                        f"hit 24h rate-limit pause (violations={decision.violation_count})"
                    ),
                    bot_action="paused user 24h and alerted owner",
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Failed logging 24h rate-limit penalty to error_log: %s", type(exc).__name__)

    return False


async def build_main_menu_layout(
    db: Any, lang: str, cache: Any | None = None
) -> tuple[list[list[str]], dict[str, dict[str, Any]]]:
    """Build ReplyKeyboard rows + exact label->action map for the Main Menu (§3)."""
    categories: list[dict[str, Any]] | None = None
    if cache is not None:
        hit, cached = cache.get_categories()
        if hit:
            categories = cached
    if categories is None:
        categories = await db.list_categories()
        if cache is not None:
            cache.set_categories(categories)

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for cat in categories:
        if not cat.get("is_visible", True):
            continue
        name = cat["name_bn"] if lang == "bn" else cat["name_en"]
        icon = {
            "binance_internal": "🏦",
            "binance_web3": "🌐",
            "binance_alpha": "⚡",
        }.get(cat["key"], "📂")
        label = f"{icon} {name}"
        rows.append([label])
        bmap[label] = {"action": "cat", "category_id": int(cat["id"])}

    calc_lbl = t(lang, "btn_reward_calculator")
    rows.append([calc_lbl])
    bmap[calc_lbl] = {"action": "calc_home", "page": 0}

    settings_lbl = t(lang, "btn_settings")
    rows.append([settings_lbl])
    bmap[settings_lbl] = {"action": "settings_open"}
    return rows, bmap


async def show_language_choice(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    rows = [[BTN_LANG_BN, BTN_LANG_EN]]
    bmap = {
        BTN_LANG_BN: {"action": "set_lang", "lang": "bn"},
        BTN_LANG_EN: {"action": "set_lang", "lang": "en"},
    }
    await show_screen(
        update,
        context,
        screen="choose_lang",
        text=LANG_PROMPT,
        rows=rows,
        button_map=bmap,
        lang=None,
    )


async def send_premium_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    *,
    is_gate_denial: bool = False,
) -> None:
    """Send persuasive BN/EN Premium prompt with inline WebApp button (sole approved inline exception)."""
    if not update.effective_message or not update.effective_user:
        return
    norm = normalize_lang(lang)
    sub_svc = context.bot_data.get("subscription_service")
    webapp_url = getattr(sub_svc, "webapp_url", "") if sub_svc is not None else ""
    if not webapp_url:
        settings_obj = context.bot_data.get("settings")
        webapp_url = getattr(settings_obj, "webapp_url", "") if settings_obj is not None else ""
    text = t(norm, "premium_gate_denied" if is_gate_denial else "premium_pitch_message")
    markup = build_webapp_inline_markup(t(norm, "btn_open_premium_webapp"), webapp_url)
    sent = await update.effective_message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
        disable_web_page_preview=True,
    )
    await track_extra_screen_message(context, update.effective_user.id, sent)


async def check_premium_access_or_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    feature_key: str,
    *,
    role: str = "public",
) -> bool:
    """Strict server-side feature gate; prompts with inline WebApp button when denied."""
    sub_svc = context.bot_data.get("subscription_service")
    if sub_svc is None or not getattr(sub_svc, "premium_enabled", False):
        return True
    if role in ("owner", "admin"):
        return True
    if not update.effective_user:
        return False
    user_id = int(update.effective_user.id)
    if await sub_svc.has_feature_access(user_id, feature_key, role=role):
        return True
    user = await get_cached_user(context, user_id)
    lang = normalize_lang((user or {}).get("language") or "en")
    await send_premium_prompt(update, context, lang, is_gate_denial=True)
    return False


async def _resolve_feature_for_category_id(db: Any, category_id: int) -> str:
    try:
        cats = await db.list_categories()
        for c in cats:
            if int(c["id"]) == int(category_id):
                return str(c.get("key") or "binance_internal")
    except Exception:  # noqa: BLE001
        pass
    return "binance_internal"


async def _resolve_feature_for_subcategory_id(db: Any, subcategory_id: int) -> str:
    try:
        sub = await db.get_subcategory(int(subcategory_id))
        if sub and sub.get("category_key"):
            return str(sub["category_key"])
    except Exception:  # noqa: BLE001
        pass
    return "binance_internal"


async def _resolve_feature_for_event_id(db: Any, event_id: str) -> str:
    try:
        ev = await db.get_event(event_id)
        if ev:
            et = str(ev.get("event_type") or "")
            if et == "spot_tournament":
                return "binance_internal"
            if et in ("defi", "booster", "pre_tge"):
                return "binance_web3"
            if et in ("alpha_trading", "alpha_points"):
                return "binance_alpha"
    except Exception:  # noqa: BLE001
        pass
    return "binance_internal"


async def show_main_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str | None = None,
    prefix_note: str | None = None,
    *,
    show_pitch_if_unsubscribed: bool = False,
) -> None:
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    user_id = update.effective_user.id
    if lang is None:
        user = await get_cached_user(context, user_id)
        if not user or not user.get("language"):
            await show_language_choice(update, context)
            return
        lang = user["language"]

    norm = normalize_lang(lang)
    rows, bmap = await build_main_menu_layout(db, norm, cache=cache)
    has_visible_cats = any(v.get("action") == "cat" for v in bmap.values())
    body = t(norm, "main_menu_title") if has_visible_cats else t(norm, "main_menu_all_hidden")
    if prefix_note:
        body = f"{prefix_note}\n\n{body}"
    await show_screen(
        update,
        context,
        screen="main_menu",
        text=body,
        rows=rows,
        button_map=bmap,
        lang=norm,
    )
    if show_pitch_if_unsubscribed:
        sub_svc = context.bot_data.get("subscription_service")
        if sub_svc is not None and getattr(sub_svc, "premium_enabled", False):
            if not await sub_svc.is_user_premium(user_id):
                await send_premium_prompt(update, context, norm, is_gate_denial=False)


async def show_role_home(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str | None = None,
    prefix_note: str | None = None,
    *,
    show_pitch_if_unsubscribed: bool = False,
) -> None:
    """Route to the exact home screen for the user's server-side role (owner/admin vs public)."""
    user_id = update.effective_user.id
    role = await resolve_user_role(context, user_id, update=update)
    if role in ("owner", "admin"):
        from bot.handlers import admin as admin_handlers

        await admin_handlers.show_admin_menu(update, context, prefix_note=prefix_note)
        return
    await show_main_menu(
        update,
        context,
        lang=lang,
        prefix_note=prefix_note,
        show_pitch_if_unsubscribed=show_pitch_if_unsubscribed,
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """First /start asks for language; then opens Owner Panel / Admin Panel / Public Main Menu by role."""
    if not update.effective_user or not update.effective_message:
        return
    if not await enforce_rate_limit(update, context):
        return
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    tg_user = update.effective_user
    user = await db.upsert_user(tg_user.id, tg_user.username)
    if cache is not None:
        cache.set_user(tg_user.id, user)
    if not user.get("language"):
        await show_language_choice(update, context)
        return
    await show_role_home(update, context, lang=user["language"], show_pitch_if_unsubscribed=True)


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.effective_message:
        return
    if not await enforce_rate_limit(update, context):
        return
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    tg_user = update.effective_user
    user = await get_cached_user(context, tg_user.id)
    if user is None:
        user = await db.upsert_user(tg_user.id, tg_user.username)
        if cache is not None:
            cache.set_user(tg_user.id, user)
    if not user.get("language"):
        await show_language_choice(update, context)
        return
    await show_role_home(update, context, lang=user["language"], show_pitch_if_unsubscribed=True)


async def handle_set_language(
    update: Update, context: ContextTypes.DEFAULT_TYPE, lang: str
) -> None:
    if lang not in ("bn", "en") or not update.effective_user:
        return
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    tg_user = update.effective_user
    await db.upsert_user(tg_user.id, tg_user.username)
    updated = await db.set_user_language(tg_user.id, lang)
    if cache is not None:
        cache.set_user(tg_user.id, updated)
    await show_role_home(update, context, lang=lang, show_pitch_if_unsubscribed=True)


async def dispatch_text_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Central Reply-Keyboard router: exact per-user screen lookup; free text -> Main Menu."""
    if not await enforce_rate_limit(update, context):
        return
    if not update.effective_user or not update.effective_message:
        return

    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    tg_user = update.effective_user
    user_id = tg_user.id
    text = (update.effective_message.text or "").strip()

    user = await get_cached_user(context, user_id)
    if user is None:
        user = await db.upsert_user(user_id, tg_user.username)
        if cache is not None:
            cache.set_user(user_id, user)

    session = await load_user_session(db, user_id, cache=cache)

    # 1. Exact button label match on THAT user's CURRENT screen ONLY
    if session is not None:
        bmap = session.get("button_map") or {}
        action_obj = bmap.get(text)
        if isinstance(action_obj, dict) and action_obj.get("action"):
            await _execute_mapped_action(update, context, session, action_obj)
            return

        # 2. Explicit free-text input screen for active admin wizard/edit/appoint flows
        if session.get("screen") in ADMIN_TEXT_INPUT_SCREENS:
            from bot.handlers import admin as admin_handlers

            await admin_handlers.handle_admin_text_input(update, context, session)
            return

        # 2b. Explicit numeric input screen for Spot Reward / Alpha Effective Volume Calculators (public only!)
        if session.get("screen") in USER_TEXT_INPUT_SCREENS:
            role_check = await resolve_user_role(context, user_id, update=update)
            if role_check in ("owner", "admin"):
                from bot.handlers import admin as admin_handlers

                await admin_handlers.show_admin_menu(update, context)
                return
            if not await check_premium_access_or_prompt(update, context, "calculators", role=role_check):
                return
            from bot.handlers import browse as browse_handlers

            if session.get("screen") == "alpha_calc_vol":
                await browse_handlers.handle_alpha_volume_input(update, context, session)
            else:
                await browse_handlers.handle_spot_calculator_input(update, context, session)
            return

    # 3. No match -> free text or stale button from an old screen (NO typed search!)
    # Log at INFO level only — never flood error_logs with normal free-text messages
    role = await resolve_user_role(context, user_id, update=update)
    logger.info(
        "Unmapped text / stale button on screen=%s (role=%s); returning role home",
        session.get("screen") if session else "none",
        role,
    )
    if not user.get("language"):
        await show_language_choice(update, context)
        return
    lang = normalize_lang(user["language"])
    if role in ("owner", "admin"):
        from bot.handlers import admin as admin_handlers

        await admin_handlers.show_admin_menu(
            update, context, prefix_note=t(lang, "admin_text_fallback_note")
        )
        return
    await show_main_menu(
        update,
        context,
        lang=lang,
        prefix_note=t(lang, "text_fallback_note"),
    )


async def _execute_mapped_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    action_obj: dict[str, Any],
) -> None:
    from bot.handlers import admin as admin_handlers
    from bot.handlers import browse as browse_handlers
    from bot.handlers import settings as settings_handlers

    act = str(action_obj.get("action"))
    user_id = update.effective_user.id
    role = await resolve_user_role(context, user_id, update=update)

    # Language picker works for all roles (routes back to role home after pick)
    if act == "set_lang":
        await handle_set_language(update, context, str(action_obj.get("lang", "en")))
        return
    if act in ("settings_lang", "adm_lang"):
        await show_language_choice(update, context)
        return

    # Strict role separation: owner/admin actions require owner/admin role
    if act.startswith("adm_") or act.startswith("wiz_"):
        if role not in ("owner", "admin"):
            await show_main_menu(update, context)
            return
        await admin_handlers.handle_admin_action(update, context, session, action_obj)
        return

    # Strict role separation: owner/admin NEVER enter public user menu/categories
    if role in ("owner", "admin"):
        await admin_handlers.show_admin_menu(update, context)
        return

    db = context.bot_data["db"]
    if act == "main_menu":
        await show_main_menu(update, context)
        return
    if act == "cat":
        cat_id = int(action_obj["category_id"])
        feat = await _resolve_feature_for_category_id(db, cat_id)
        if not await check_premium_access_or_prompt(update, context, feat, role=role):
            return
        await browse_handlers.show_category(update, context, cat_id)
        return
    if act in ("sub", "sub_ref"):
        sub_id = int(action_obj["subcategory_id"])
        feat = await _resolve_feature_for_subcategory_id(db, sub_id)
        if not await check_premium_access_or_prompt(update, context, feat, role=role):
            return
        await browse_handlers.show_subcategory(
            update,
            context,
            sub_id,
            page=int(action_obj.get("page", 0)),
            is_refresh=(act == "sub_ref"),
        )
        return
    if act in ("ev", "ev_ref"):
        ev_id = str(action_obj["event_id"])
        feat = await _resolve_feature_for_event_id(db, ev_id)
        if not await check_premium_access_or_prompt(update, context, feat, role=role):
            return
        await browse_handlers.show_event_detail(
            update,
            context,
            ev_id,
            is_refresh=(act == "ev_ref"),
        )
        return
    if act == "ev_official":
        ev_id = str(action_obj["event_id"])
        feat = await _resolve_feature_for_event_id(db, ev_id)
        if not await check_premium_access_or_prompt(update, context, feat, role=role):
            return
        await browse_handlers.show_event_official_link(update, context, ev_id)
        return
    if act == "ev_guide":
        ev_id = str(action_obj["event_id"])
        feat = await _resolve_feature_for_event_id(db, ev_id)
        if not await check_premium_access_or_prompt(update, context, feat, role=role):
            return
        await browse_handlers.show_event_join_guide(update, context, ev_id)
        return
    if act == "calc_home":
        if not await check_premium_access_or_prompt(update, context, "calculators", role=role):
            return
        await browse_handlers.show_spot_calculator_home_list(
            update, context, page=int(action_obj.get("page", 0))
        )
        return
    if act == "ev_calc":
        if not await check_premium_access_or_prompt(update, context, "calculators", role=role):
            return
        await browse_handlers.start_spot_reward_calculator(
            update,
            context,
            str(action_obj["event_id"]),
            origin=str(action_obj.get("origin", "detail")),
        )
        return
    if act == "alpha_calc":
        if not await check_premium_access_or_prompt(update, context, "calculators", role=role):
            return
        await browse_handlers.start_alpha_volume_calculator(
            update, context, str(action_obj["event_id"])
        )
        return
    if act == "alpha_calc_day":
        if not await check_premium_access_or_prompt(update, context, "calculators", role=role):
            return
        await browse_handlers.handle_alpha_volume_day_pick(
            update,
            context,
            session,
            int(action_obj["day_number"]),
            str(action_obj.get("day_label") or f"Day {action_obj['day_number']}"),
        )
        return
    if act == "alpha_calc_rising":
        if not await check_premium_access_or_prompt(update, context, "calculators", role=role):
            return
        await browse_handlers.handle_alpha_volume_rising_pick(
            update,
            context,
            session,
            bool(action_obj.get("is_rising", False)),
        )
        return
    if act == "ev_leaderboard":
        if not await check_premium_access_or_prompt(update, context, "live_data", role=role):
            return
        await browse_handlers.show_event_leaderboard(
            update, context, str(action_obj["event_id"])
        )
        return
    if act == "settings_open":
        await settings_handlers.show_settings(update, context)
        return
    if act == "settings_toggle_notif":
        await settings_handlers.toggle_notifications(update, context)
        return
    if act == "settings_subs":
        await settings_handlers.show_notification_subscriptions(update, context)
        return
    if act == "settings_sub_toggle":
        await settings_handlers.toggle_category_subscription(
            update, context, str(action_obj.get("category_key") or "")
        )
        return
    if act == "settings_alpha_claim_toggle":
        await settings_handlers.toggle_alpha_claim_subscription(update, context)
        return
    if act == "settings_about":
        await settings_handlers.show_about(update, context)
        return

    # Unknown action -> safely reset to Public Main Menu
    await show_main_menu(update, context)


def register_start_handlers(app: Application) -> None:
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("menu", menu_command))


def register_fallback_handler(app: Application) -> None:
    """Register the single Reply-Keyboard text dispatcher after command handlers."""
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, dispatch_text_message),
        group=10,
    )
