"""Start, language selection, Main Menu, and central Reply-Keyboard action router (ZERO inline buttons)."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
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

from bot.formatting import ensure_utc, format_dhaka_event_datetime
from bot.i18n import BTN_LANG_BN, BTN_LANG_EN, LANG_PROMPT, normalize_lang, t, to_bn_digits
from bot.perf import GLOBAL_PERF
from bot.security import (
    format_penalty_duration,
    get_configured_owner_id,
    resolve_user_role,
)
from bot.services.subscription import (
    EVENT_TYPE_TO_FEATURE,
    SUBCATEGORY_KEY_TO_FEATURE,
    build_webapp_inline_markup,
    compute_days_left,
    is_feature_free_in_flags,
    mark_locked_label,
    render_locked_feature_prompt,
)
from bot.ui import (
    load_user_session,
    mark_protected_notification_message,
    show_screen,
    track_extra_screen_message,
)

logger = logging.getLogger(__name__)

# Public user screens that accept explicit numeric/text input (Calculators + Tools/Alerts)
USER_TEXT_INPUT_SCREENS = frozenset({"spot_calc_input", "alpha_calc_vol"})
ADVISOR_INPUT_SCREENS = frozenset({"advisor_home", "advisor_clarify", "advisor_confirm"})
TAD_INPUT_SCREENS = frozenset(
    {
        "tad_search_input",
        "tad_price_alert_target_input",
        "tad_whale_amount_input",
        "tad_spike_pct_input",
        "tad_spike_mult_input",
    }
)

# Admin screens that explicitly accept free-text input from verified admins/owner
ADMIN_TEXT_INPUT_SCREENS = frozenset(
    {
        "adm_add_admin_target",
        "adm_edit_value",
        "adm_after1000_input",
        "adm_evid_input",
        "adm_curated_add_input",
        "adm_advisor_limit_input",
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
    if cache is not None and hasattr(cache, "get_menu_layout"):
        m_hit, m_val = cache.get_menu_layout("main", "public", lang)
        if m_hit and m_val is not None:
            return m_val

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

    # New 3 main destinations beside the 3 event sectors: Tools, Alerts, Details (v2.1.0; NO AI Advisor)
    tools_lbl = t(lang, "home_tools")
    alerts_lbl = t(lang, "home_alerts")
    details_lbl = t(lang, "home_details")
    rows.append([tools_lbl, alerts_lbl])
    rows.append([details_lbl])
    bmap[tools_lbl] = {"action": "tad_tools_menu"}
    bmap[alerts_lbl] = {"action": "tad_alerts_menu"}
    bmap[details_lbl] = {"action": "tad_details_menu"}

    calc_lbl = t(lang, "btn_reward_calculator")
    rows.append([calc_lbl])
    bmap[calc_lbl] = {"action": "calc_home", "page": 0}

    adv_lbl = t(lang, "btn_bme_advisor")
    rows.append([adv_lbl])
    bmap[adv_lbl] = {"action": "adv_home"}

    settings_lbl = t(lang, "btn_settings")
    rows.append([settings_lbl])
    bmap[settings_lbl] = {"action": "settings_open"}
    if cache is not None and hasattr(cache, "set_menu_layout"):
        cache.set_menu_layout("main", "public", lang, (rows, bmap))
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


def build_nonpremium_menu_layout(
    lang: str,
) -> tuple[list[list[str]], dict[str, dict[str, Any]]]:
    """Exact 2-button ReplyKeyboard for non-subscribers when PREMIUM_ENABLED=true."""
    norm = normalize_lang(lang)
    benefits_lbl = t(norm, "btn_view_premium_benefits")
    profile_lbl = t(norm, "btn_profile")
    rows = [[benefits_lbl], [profile_lbl]]
    bmap = {
        benefits_lbl: {"action": "nonprem_benefits"},
        profile_lbl: {"action": "profile_open"},
    }
    return rows, bmap


def _get_webapp_url(context: ContextTypes.DEFAULT_TYPE) -> str:
    sub_svc = context.bot_data.get("subscription_service")
    url = getattr(sub_svc, "webapp_url", "") if sub_svc is not None else ""
    if not url:
        settings_obj = context.bot_data.get("settings")
        url = getattr(settings_obj, "webapp_url", "") if settings_obj is not None else ""
    return str(url or "").strip()


async def is_non_premium_locked(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    *,
    role: str = "public",
    bypass_cache: bool = False,
) -> bool:
    """True iff PREMIUM_ENABLED=true and this public user does NOT have an active subscription
    (and global free_for_everyone is OFF).
    """
    if role in ("owner", "admin"):
        return False
    sub_svc = context.bot_data.get("subscription_service")
    if sub_svc is None or not getattr(sub_svc, "premium_enabled", False):
        return False
    if await sub_svc.is_user_premium(int(user_id), bypass_cache=bypass_cache):
        return False
    if hasattr(sub_svc, "get_settings"):
        cfg = await sub_svc.get_settings(bypass_cache=bypass_cache)
        if cfg.get("free_for_everyone"):
            return False
    return True


async def build_dynamic_nonpremium_menu_layout(
    db: Any,
    lang: str,
    *,
    sub_svc: Any | None = None,
    cache: Any | None = None,
) -> tuple[list[list[str]], dict[str, dict[str, Any]]]:
    """Build visible-locked non-premium ReplyKeyboard (v2.0.5):
    - Shows ALL visible categories, Reward Calculator, Settings, Premium Benefits & Profile.
    - Every Premium (locked) feature is marked with 🔒 beside its button label (BN & EN).
    - Every Free (unlocked) feature appears normal with NO lock marker.
    - All locked buttons are still strictly server-side gated on tap (zero data leak).
    """
    norm = normalize_lang(lang)
    flags: dict[str, bool] = (
        await sub_svc.get_feature_flags()
        if sub_svc is not None and hasattr(sub_svc, "get_feature_flags")
        else {}
    )
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}

    # 1. ALL visible categories (locked ones marked 🔒, free ones normal)
    categories: list[dict[str, Any]] | None = None
    if cache is not None:
        hit, cached = cache.get_categories()
        if hit:
            categories = cached
    if categories is None and db is not None and hasattr(db, "list_categories"):
        categories = await db.list_categories()
        if cache is not None:
            cache.set_categories(categories)

    for cat in categories or []:
        if not cat.get("is_visible", True):
            continue
        cat_key = str(cat.get("key") or "")
        is_free = is_feature_free_in_flags(flags, cat_key)
        name = cat["name_bn"] if norm == "bn" else cat["name_en"]
        icon = {
            "binance_internal": "🏦",
            "binance_web3": "🌐",
            "binance_alpha": "⚡",
        }.get(cat_key, "📂")
        label = mark_locked_label(f"{icon} {name}", is_locked=not is_free)
        rows.append([label])
        bmap[label] = {"action": "cat", "category_id": int(cat["id"])}

    # 1b. Tools, Alerts, Details (visible to non-premium; marked 🔒 if all child features are locked)
    tools_free = is_feature_free_in_flags(flags, "tools")
    alerts_free = is_feature_free_in_flags(flags, "alerts")
    details_free = is_feature_free_in_flags(flags, "details")
    tools_lbl = mark_locked_label(t(norm, "home_tools"), is_locked=not tools_free)
    alerts_lbl = mark_locked_label(t(norm, "home_alerts"), is_locked=not alerts_free)
    details_lbl = mark_locked_label(t(norm, "home_details"), is_locked=not details_free)
    rows.append([tools_lbl, alerts_lbl])
    rows.append([details_lbl])
    bmap[tools_lbl] = {"action": "tad_tools_menu"}
    bmap[alerts_lbl] = {"action": "tad_alerts_menu"}
    bmap[details_lbl] = {"action": "tad_details_menu"}

    # 2. Reward Calculator (marked 🔒 if Premium, normal if Free)
    calc_free = is_feature_free_in_flags(flags, "calculators")
    calc_lbl = mark_locked_label(t(norm, "btn_reward_calculator"), is_locked=not calc_free)
    rows.append([calc_lbl])
    bmap[calc_lbl] = {"action": "calc_home", "page": 0}

    # 3. Settings (always accessible for Language/Profile/About; notification rows inside carry 🔒 if locked)
    settings_lbl = t(norm, "btn_settings")
    rows.append([settings_lbl])
    bmap[settings_lbl] = {"action": "settings_open"}

    # 4. Direct Premium Benefits + Profile shortcuts
    benefits_lbl = t(norm, "btn_view_premium_benefits")
    profile_lbl = t(norm, "btn_profile")
    rows.append([benefits_lbl, profile_lbl])
    bmap[benefits_lbl] = {"action": "nonprem_benefits"}
    bmap[profile_lbl] = {"action": "profile_open"}
    return rows, bmap


def _format_plan_duration(sub: dict[str, Any], lang: str) -> str:
    """Format duration taken (days/months) cleanly in BN or EN."""
    norm = normalize_lang(lang)
    if sub.get("unlimited"):
        return "আনলিমিটেড" if norm == "bn" else "Unlimited"
    starts = sub.get("starts_at")
    expires = sub.get("expires_at")
    days: int | None = None
    if isinstance(starts, datetime) and isinstance(expires, datetime):
        delta_d = max(1, int(round((ensure_utc(expires) - ensure_utc(starts)).total_seconds() / 86400.0)))
        days = delta_d
    plan = str(sub.get("plan") or "").lower()
    if days is not None:
        if days == 365:
            return "১ বছর (৩৬৫ দিন)" if norm == "bn" else "1 Year (365 days)"
        if days % 30 == 0:
            months = max(1, days // 30)
            if norm == "bn":
                return f"{to_bn_digits(months)} মাস ({to_bn_digits(days)} দিন)"
            m_word = "Month" if months == 1 else "Months"
            return f"{months} {m_word} ({days} days)"
        return f"{to_bn_digits(days)} দিন" if norm == "bn" else f"{days} days"
    fallback_map = {
        "monthly": ("১ মাস (৩০ দিন)", "1 Month (30 days)"),
        "quarterly": ("৩ মাস (৯০ দিন)", "3 Months (90 days)"),
        "biannual": ("৬ মাস (১৮০ দিন)", "6 Months (180 days)"),
        "yearly": ("১ বছর (৩৬৫ দিন)", "1 Year (365 days)"),
    }
    if plan in fallback_map:
        return fallback_map[plan][0] if norm == "bn" else fallback_map[plan][1]
    return "—"


def render_user_profile_card(
    sub: dict[str, Any] | None,
    lang: str,
    *,
    now_utc: datetime | None = None,
) -> tuple[str, bool, bool]:
    """Render BN/EN Profile card. Returns (html_text, show_webapp_btn, is_expiring_renew)."""
    norm = normalize_lang(lang)
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)

    if not sub:
        if norm == "bn":
            text = (
                "👤 <b>আপনার প্রোফাইল</b>\n\n"
                "• স্ট্যাটাস: <b>⚪ কোনো সক্রিয় সাবস্ক্রিপশন নেই</b>\n"
                "• প্ল্যান মেয়াদ: <b>—</b>\n"
                "• শুরুর তারিখ: <b>—</b>\n"
                "• মেয়াদ শেষ (ঢাকা): <b>—</b>\n"
                "• বাকি দিন: <b>০ দিন</b>\n"
                "• আনলিমিটেড: <b>না</b>"
            )
        else:
            text = (
                "👤 <b>Your Profile</b>\n\n"
                "• Status: <b>⚪ No active subscription</b>\n"
                "• Plan Duration: <b>—</b>\n"
                "• Start Date: <b>—</b>\n"
                "• Expiry (Dhaka): <b>—</b>\n"
                "• Days Remaining: <b>0 days</b>\n"
                "• Unlimited: <b>No</b>"
            )
        return text, True, False

    is_unlim = bool(sub.get("unlimited"))
    starts = sub.get("starts_at")
    exp = sub.get("expires_at")
    raw_status = str(sub.get("status") or "expired").lower()
    is_active = raw_status == "active" and (
        is_unlim or (isinstance(exp, datetime) and ensure_utc(exp) > now_dt)
    )
    days_left = None if (is_active and is_unlim) else (compute_days_left(sub, now_utc=now_dt) if is_active else 0)
    dur_str = _format_plan_duration(sub, norm)
    start_str = f"{format_dhaka_event_datetime(starts, norm)} Dhaka" if isinstance(starts, datetime) else "—"
    if is_unlim and is_active:
        exp_str = "কখনো নয় (আনলিমিটেড)" if norm == "bn" else "Never (Unlimited)"
    elif isinstance(exp, datetime):
        exp_str = f"{format_dhaka_event_datetime(exp, norm)} Dhaka"
    else:
        exp_str = "—"

    if is_active and is_unlim:
        status_str = "👑 আনলিমিটেড (সক্রিয়)" if norm == "bn" else "👑 Unlimited (Active)"
        days_str = "∞ (আনলিমিটেড)" if norm == "bn" else "∞ (Unlimited)"
    elif is_active:
        status_str = "🟢 সক্রিয়" if norm == "bn" else "🟢 Active"
        d_val = int(days_left or 0)
        days_str = f"{to_bn_digits(d_val)} দিন" if norm == "bn" else f"{d_val} {'day' if d_val == 1 else 'days'}"
    elif raw_status == "cancelled":
        status_str = "🔴 বাতিল (কোনো সক্রিয় সাবস্ক্রিপশন নেই)" if norm == "bn" else "🔴 Cancelled (No active subscription)"
        days_str = "০ দিন" if norm == "bn" else "0 days"
    else:
        status_str = "⚪ মেয়াদ শেষ (কোনো সক্রিয় সাবস্ক্রিপশন নেই)" if norm == "bn" else "⚪ Expired (No active subscription)"
        days_str = "০ দিন" if norm == "bn" else "0 days"

    unlim_yes_no = ("হ্যাঁ" if is_unlim and is_active else "না") if norm == "bn" else ("Yes" if is_unlim and is_active else "No")
    is_expiring_soon = bool(is_active and not is_unlim and (days_left or 0) <= 7)
    show_webapp_btn = (not is_active) or is_expiring_soon

    if norm == "bn":
        text = (
            "👤 <b>আপনার প্রোফাইল</b>\n\n"
            f"• স্ট্যাটাস: <b>{status_str}</b>\n"
            f"• প্ল্যান মেয়াদ: <b>{dur_str}</b>\n"
            f"• শুরুর তারিখ: <b>{start_str}</b>\n"
            f"• মেয়াদ শেষ (ঢাকা): <b>{exp_str}</b>\n"
            f"• বাকি দিন: <b>{days_str}</b>\n"
            f"• আনলিমিটেড: <b>{unlim_yes_no}</b>"
        )
    else:
        text = (
            "👤 <b>Your Profile</b>\n\n"
            f"• Status: <b>{status_str}</b>\n"
            f"• Plan Duration: <b>{dur_str}</b>\n"
            f"• Start Date: <b>{start_str}</b>\n"
            f"• Expiry (Dhaka): <b>{exp_str}</b>\n"
            f"• Days Remaining: <b>{days_str}</b>\n"
            f"• Unlimited: <b>{unlim_yes_no}</b>"
        )
    return text, show_webapp_btn, is_expiring_soon


async def show_nonpremium_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    *,
    prefix_note: str | None = None,
    show_benefits_prompt: bool = False,
    is_gate_denial: bool = False,
    feature_key: str | None = None,
) -> None:
    """Show visible-locked non-premium Home menu (all buttons visible; premium marked 🔒)."""
    norm = normalize_lang(lang)
    db = context.bot_data.get("db")
    cache = context.bot_data.get("cache")
    sub_svc = context.bot_data.get("subscription_service")
    rows, bmap = await build_dynamic_nonpremium_menu_layout(
        db, norm, sub_svc=sub_svc, cache=cache
    )
    body = t(norm, "nonpremium_home_title")
    if prefix_note:
        body = f"{prefix_note}\n\n{body}"
    await show_screen(
        update,
        context,
        screen="nonpremium_menu",
        text=body,
        rows=rows,
        button_map=bmap,
        lang=norm,
    )
    if show_benefits_prompt:
        await send_premium_prompt(
            update,
            context,
            norm,
            is_gate_denial=is_gate_denial,
            feature_key=feature_key,
        )


async def show_profile(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    now_utc: datetime | None = None,
) -> None:
    """Show user's subscription Profile (non-premium keeps exact 2-button menu; premium gets Back/Main)."""
    if not update.effective_user or not update.effective_message:
        return
    user_id = int(update.effective_user.id)
    user = await get_cached_user(context, user_id)
    if not user or not user.get("language"):
        await show_language_choice(update, context)
        return
    norm = normalize_lang(user["language"])
    role = await resolve_user_role(context, user_id, update=update)
    sub_svc = context.bot_data.get("subscription_service")
    sub = await sub_svc.get_subscription(user_id, bypass_cache=True) if sub_svc is not None else None
    text, show_webapp_btn, is_expiring_soon = render_user_profile_card(sub, norm, now_utc=now_utc)

    nonprem = await is_non_premium_locked(context, user_id, role=role, bypass_cache=True)
    if nonprem:
        rows, bmap = await build_dynamic_nonpremium_menu_layout(
            context.bot_data.get("db"), norm, sub_svc=sub_svc, cache=context.bot_data.get("cache")
        )
        screen_name = "nonpremium_profile"
    else:
        back_lbl = t(norm, "btn_back")
        main_lbl = t(norm, "btn_main_menu")
        rows = [[back_lbl, main_lbl]]
        bmap = {
            back_lbl: {"action": "settings_open"},
            main_lbl: {"action": "main_menu"},
        }
        screen_name = "profile"

    await show_screen(
        update,
        context,
        screen=screen_name,
        text=text,
        rows=rows,
        button_map=bmap,
        lang=norm,
    )

    if show_webapp_btn:
        webapp_url = _get_webapp_url(context)
        btn_label = t(norm, "btn_renew_premium") if is_expiring_soon else t(norm, "btn_open_premium_webapp")
        prompt_text = t(norm, "profile_renew_prompt") if is_expiring_soon else t(norm, "profile_subscribe_prompt")
        markup = build_webapp_inline_markup(btn_label, webapp_url)
        if markup is not None:
            sent = await update.effective_message.reply_text(
                prompt_text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            await track_extra_screen_message(context, user_id, sent)


async def send_premium_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str,
    *,
    is_gate_denial: bool = False,
    feature_key: str | None = None,
) -> None:
    """Send persuasive BN/EN Premium prompt with inline WebApp button (sole approved inline exception)."""
    if not update.effective_message or not update.effective_user:
        return
    norm = normalize_lang(lang)
    webapp_url = _get_webapp_url(context)
    if is_gate_denial:
        text, markup = render_locked_feature_prompt(feature_key, norm, webapp_url=webapp_url)
    else:
        text = t(norm, "premium_pitch_message")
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
    """Strict server-side feature gate; refreshes visible-locked menu + sends locked prompt & WebApp button."""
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
    await show_nonpremium_menu(
        update,
        context,
        lang,
        show_benefits_prompt=True,
        is_gate_denial=True,
        feature_key=feature_key,
    )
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
        if sub:
            sub_key = str(sub.get("key") or "")
            if sub_key in SUBCATEGORY_KEY_TO_FEATURE:
                return SUBCATEGORY_KEY_TO_FEATURE[sub_key]
            if sub.get("category_key"):
                return str(sub["category_key"])
    except Exception:  # noqa: BLE001
        pass
    return "spot_tournament"


async def _resolve_feature_for_event_id(db: Any, event_id: str) -> str:
    try:
        ev = await db.get_event(event_id)
        if ev:
            et = str(ev.get("event_type") or "")
            if et in EVENT_TYPE_TO_FEATURE:
                return EVENT_TYPE_TO_FEATURE[et]
    except Exception:  # noqa: BLE001
        pass
    return "spot_tournament"


async def show_main_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    lang: str | None = None,
    prefix_note: str | None = None,
    *,
    show_pitch_if_unsubscribed: bool = False,
    role: str | None = None,
) -> None:
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    user_id = update.effective_user.id
    with GLOBAL_PERF.measure_tap_span("resolve_ms"):
        if lang is None:
            user = await get_cached_user(context, user_id)
            if not user or not user.get("language"):
                await show_language_choice(update, context)
                return
            lang = user["language"]

        norm = normalize_lang(lang)
        eff_role = role if role is not None else await resolve_user_role(context, user_id, update=update)
        if await is_non_premium_locked(context, user_id, role=eff_role):
            await show_nonpremium_menu(
                update,
                context,
                norm,
                prefix_note=prefix_note,
                show_benefits_prompt=show_pitch_if_unsubscribed,
                is_gate_denial=False,
            )
            return

        rows, bmap = await build_main_menu_layout(db, norm, cache=cache)
        has_visible_cats = any(v.get("action") == "cat" for v in bmap.values())
        if not prefix_note and cache is not None and hasattr(cache, "get_rendered_screen"):
            rk = ("main_menu", norm, has_visible_cats, len(bmap))
            hit_r, r_val = cache.get_rendered_screen(rk)
            if hit_r and isinstance(r_val, str):
                GLOBAL_PERF.record_surface_cache("main_menu", hit=True)
                GLOBAL_PERF.record_cache("memory_hit", namespace="main_menu")
                body = r_val
            else:
                GLOBAL_PERF.record_surface_cache("main_menu", hit=False)
                GLOBAL_PERF.record_cache("cold_miss", namespace="main_menu")
                body = t(norm, "main_menu_title") if has_visible_cats else t(norm, "main_menu_all_hidden")
                cache.set_rendered_screen(rk, body)
        else:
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
    user = await db.upsert_user(
        tg_user.id,
        tg_user.username,
        first_name=getattr(tg_user, "first_name", None),
        last_name=getattr(tg_user, "last_name", None),
    )
    if cache is not None:
        cache.set_user(tg_user.id, user)
    if not user.get("language"):
        await show_language_choice(update, context)
        return
    await show_role_home(update, context, lang=user["language"], show_pitch_if_unsubscribed=True)


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.effective_message:
        return
    tg_user = update.effective_user
    tm, tok = GLOBAL_PERF.start_tap("main_menu", user_id=tg_user.id)
    try:
        with GLOBAL_PERF.measure_tap_span("rate_limit_ms"):
            if not await enforce_rate_limit(update, context):
                tm.outcome = "rate_limited"
                return
        db = context.bot_data["db"]
        cache = context.bot_data.get("cache")
        with GLOBAL_PERF.measure_tap_span("prep_ms"):
            user = await get_cached_user(context, tg_user.id)
            if user is None:
                user = await db.upsert_user(
                    tg_user.id,
                    tg_user.username,
                    first_name=getattr(tg_user, "first_name", None),
                    last_name=getattr(tg_user, "last_name", None),
                )
                if cache is not None:
                    cache.set_user(tg_user.id, user)
        if not user.get("language"):
            await show_language_choice(update, context)
            return
        tm.lang = normalize_lang(user["language"])
        await show_role_home(update, context, lang=user["language"], show_pitch_if_unsubscribed=True)
    except Exception:
        tm.outcome = "error"
        raise
    finally:
        GLOBAL_PERF.finish_tap(tm, tok)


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
    if not update.effective_user or not update.effective_message:
        return

    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    tg_user = update.effective_user
    user_id = tg_user.id
    text = (update.effective_message.text or "").strip()

    tm, tok = GLOBAL_PERF.start_tap("dispatch_text", user_id=user_id)
    try:
        with GLOBAL_PERF.measure_tap_span("rate_limit_ms"):
            if not await enforce_rate_limit(update, context):
                tm.outcome = "rate_limited"
                return

        with GLOBAL_PERF.measure_tap_span("prep_ms"):
            user, session = await asyncio.gather(
                get_cached_user(context, user_id),
                load_user_session(db, user_id, cache=cache),
            )
            if user is None:
                user = await db.upsert_user(
                    user_id,
                    tg_user.username,
                    first_name=getattr(tg_user, "first_name", None),
                    last_name=getattr(tg_user, "last_name", None),
                )
                if cache is not None:
                    cache.set_user(user_id, user)

            if user and user.get("language"):
                tm.lang = normalize_lang(user["language"])

        # 1. Exact button label match on THAT user's CURRENT screen ONLY
        if session is not None:
            bmap = session.get("button_map") or {}
            action_obj = bmap.get(text)
            if not isinstance(action_obj, dict):
                # Cross-language tolerance if user switched BN<->EN while holding an existing keyboard (Section 17.2)
                for key_name in (
                    "home_tools", "home_alerts", "home_details",
                    "tools_price", "tools_chart", "tools_hourly", "tools_search", "tools_info", "tools_top",
                    "alerts_price", "alerts_whale", "alerts_spike", "alerts_mine",
                    "details_airdrops", "details_upcoming", "details_project", "details_backers", "details_unlocks",
                    "common_back", "common_home", "common_cancel", "common_refresh",
                ):
                    en_l, bn_l = t("en", key_name), t("bn", key_name)
                    if text == en_l and bn_l in bmap:
                        action_obj = bmap[bn_l]
                        break
                    if text == bn_l and en_l in bmap:
                        action_obj = bmap[en_l]
                        break
            if isinstance(action_obj, dict) and action_obj.get("action"):
                tm.feature = str(action_obj.get("feature") or action_obj.get("action"))
                with GLOBAL_PERF.measure_tap_span("resolve_ms"):
                    await _execute_mapped_action(update, context, session, action_obj)
                return

            # 2. Explicit free-text input screen for active admin wizard/edit/appoint/curated flows
            if session.get("screen") in ADMIN_TEXT_INPUT_SCREENS:
                tm.feature = str(session.get("screen"))
                from bot.handlers import admin as admin_handlers

                with GLOBAL_PERF.measure_tap_span("resolve_ms"):
                    await admin_handlers.handle_admin_text_input(update, context, session)
                return

            # 2a. Explicit free-text input screen for Tools/Alerts flows (Search, Price/Whale/Spike thresholds)
            if session.get("screen") in TAD_INPUT_SCREENS:
                tm.feature = str(session.get("screen"))
                with GLOBAL_PERF.measure_tap_span("resolve_ms"):
                    role_check = await resolve_user_role(context, user_id, update=update)
                    if role_check in ("owner", "admin"):
                        from bot.handlers import admin as admin_handlers

                        await admin_handlers.show_admin_menu(update, context)
                        return
                    from bot.handlers import tools_alerts_details as tad_handlers

                    await tad_handlers.handle_tad_text_input(update, context, session)
                return

            # 2b. Explicit numeric input screen for Spot Reward / Alpha Effective Volume Calculators (public only!)
            if session.get("screen") in USER_TEXT_INPUT_SCREENS:
                tm.feature = str(session.get("screen"))
                with GLOBAL_PERF.measure_tap_span("resolve_ms"):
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

            # 2c. Explicit text input ONLY when user is inside BME Advisor screens
            if session.get("screen") in ADVISOR_INPUT_SCREENS:
                tm.feature = str(session.get("screen"))
                from bot.handlers import advisor as advisor_handlers

                with GLOBAL_PERF.measure_tap_span("resolve_ms"):
                    await advisor_handlers.handle_advisor_text_input(update, context, session)
                return

        # 3. No match -> free text or stale button from an old screen (NO typed search!)
        # Log at INFO level only — never flood error_logs with normal free-text messages
        tm.feature = "stale_or_unmapped"
        tm.outcome = "stale_rejected"
        with GLOBAL_PERF.measure_tap_span("resolve_ms"):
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
            if await is_non_premium_locked(context, user_id, role=role):
                await show_nonpremium_menu(
                    update,
                    context,
                    lang,
                    show_benefits_prompt=True,
                    is_gate_denial=True,
                )
                return
            await show_main_menu(
                update,
                context,
                lang=lang,
                prefix_note=t(lang, "text_fallback_note"),
                role=role,
            )
    except Exception:
        tm.outcome = "error"
        raise
    finally:
        GLOBAL_PERF.finish_tap(tm, tok)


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

    # BME Advisor actions (public when feature is free, premium/admin/owner otherwise)
    if act.startswith("adv_"):
        from bot.handlers import advisor as advisor_handlers

        await advisor_handlers.handle_advisor_action(update, context, session, action_obj)
        return

    # Strict role separation: owner/admin NEVER enter public user menu/categories
    if role in ("owner", "admin"):
        await admin_handlers.show_admin_menu(update, context)
        return

    if act.startswith("tad_"):
        from bot.handlers import tools_alerts_details as tad_handlers

        await tad_handlers.handle_tad_action(update, context, session, action_obj)
        return

    db = context.bot_data["db"]
    if act == "nonprem_benefits":
        if not await is_non_premium_locked(context, user_id, role=role, bypass_cache=True):
            await show_main_menu(update, context)
            return
        user_row = await get_cached_user(context, user_id)
        lang_cur = normalize_lang((user_row or {}).get("language") or "en")
        await show_nonpremium_menu(
            update, context, lang_cur, show_benefits_prompt=True, is_gate_denial=False
        )
        return
    if act == "profile_open":
        await show_profile(update, context)
        return
    if act == "main_menu":
        await show_main_menu(update, context, role=role)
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
        if not await check_premium_access_or_prompt(update, context, "join_guides", role=role):
            return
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
    if act == "settings_about":
        await settings_handlers.show_about(update, context)
        return
    if act == "settings_toggle_notif":
        if not await check_premium_access_or_prompt(update, context, "notifications", role=role):
            return
        await settings_handlers.toggle_notifications(update, context)
        return
    if act == "settings_subs":
        if not await check_premium_access_or_prompt(update, context, "notifications", role=role):
            return
        await settings_handlers.show_notification_subscriptions(update, context)
        return
    if act == "settings_sub_toggle":
        if not await check_premium_access_or_prompt(update, context, "notifications", role=role):
            return
        cat_k = str(action_obj.get("category_key") or "")
        if cat_k and not await check_premium_access_or_prompt(update, context, cat_k, role=role):
            return
        await settings_handlers.toggle_category_subscription(update, context, cat_k)
        return
    if act == "settings_alpha_claim_toggle":
        if not await check_premium_access_or_prompt(update, context, "notifications", role=role):
            return
        if not await check_premium_access_or_prompt(update, context, "alpha_points", role=role):
            return
        await settings_handlers.toggle_alpha_claim_subscription(update, context)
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
