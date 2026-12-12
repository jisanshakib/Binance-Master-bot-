"""Admin panel, Owner Full Scan, Error Logs, Manage Admins, Edit+Lock, and 13-step Wizard (Reply Keyboard ONLY)."""

from __future__ import annotations

import io
import logging
import re
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

from bot.formatting import (
    escape,
    format_decimal,
    format_reward_estimate,
    format_usd_amount,
    format_utc_dhaka,
    render_event_detail,
)
from bot.handlers.start import show_main_menu
from bot.i18n import normalize_lang, t
from bot.security import invalidate_role_session, resolve_user_role, sanitize_text
from bot.services.error_log import (
    ERROR_LOGS_TXT_MAX_ENTRIES,
    ErrorSecretRedactor,
    format_copy_for_muse,
    format_copy_last_10,
    format_error_logs_txt_report,
)
from bot.services.events import (
    EventCandidate,
    is_official_binance_url,
    parse_money_amount_and_token,
    sum_rank_table_rewards,
    validate_event_candidate,
)
from bot.services.scanner import format_scan_summary
from bot.ui import (
    load_user_session,
    make_unique_button_labels,
    show_screen,
)

logger = logging.getLogger(__name__)

ERROR_LOGS_PER_PAGE = 10
ADMIN_EVENTS_PER_PAGE = 10
ERROR_TXT_DOWNLOAD_COOLDOWN_SECONDS = 10.0

_ERROR_TXT_LAST_DOWNLOAD: dict[int, float] = {}

_SEVERITY_ICON = {
    "CRITICAL": "🚨",
    "ERROR": "❌",
    "WARNING": "⚠️",
    "INFO": "ℹ️",
}

SUBCAT_TO_EVENT_TYPES: dict[str, list[tuple[str, str]]] = {
    "spot_trading_tournament": [("spot_tournament", "Spot Trading Tournament")],
    "defi_event": [("defi", "DeFi Event")],
    "booster_campaign": [("booster", "Booster Campaign")],
    "alpha_points_events": [("alpha_points", "Alpha Points Events")],
    "alpha_trading_competition": [("alpha_trading", "Alpha Trading Competition")],
}

SHARED_EDIT_FIELDS = (
    "start_at",
    "end_at",
    "prize_pool",
    "official_url",
    "leaderboard_resource_id",
)

EDIT_FIELDS_BY_TYPE: dict[str, list[tuple[str, str]]] = {
    "spot_tournament": [
        ("title", "Title"),
        ("short_title", "Short Title"),
        ("start_at", "Start Date (UTC)"),
        ("end_at", "End Date (UTC)"),
        ("prize_pool", "Prize Pool"),
        ("pairs", "Eligible Pairs"),
        ("min_volume", "Minimum Volume"),
        ("rank_table", "Rank Table"),
        ("leaderboard_resource_id", "Leaderboard Resource ID"),
        ("how_to_join", "How to Join"),
        ("official_url", "Official Link"),
    ],
    "alpha_trading": [
        ("title", "Title"),
        ("short_title", "Short Title"),
        ("start_at", "Start Date (UTC)"),
        ("end_at", "End Date (UTC)"),
        ("prize_pool", "Prize Pool"),
        ("pool_per_round", "Pool per Round"),
        ("per_winner", "Per Winner"),
        ("how_to_join", "How to Join"),
        ("official_url", "Official Link"),
    ],
    "alpha_points": [
        ("title", "Title"),
        ("short_title", "Short Title"),
        ("start_at", "Start Date (UTC)"),
        ("end_at", "End Date (UTC)"),
        ("prize_pool", "Allocation / Pool"),
        ("threshold", "Threshold"),
        ("cost_points", "Cost in Points"),
        ("how_to_join", "How to Claim"),
        ("official_url", "Official Link"),
    ],
    "defi": [
        ("title", "Title"),
        ("short_title", "Short Title"),
        ("start_at", "Start Date (UTC)"),
        ("end_at", "End Date (UTC)"),
        ("prize_pool", "Reward Pool"),
        ("apy", "APY"),
        ("min_deposit", "Minimum Deposit"),
        ("lock_period", "Hold / Lock Period"),
        ("redemption_rules", "Redemption Rules"),
        ("how_to_join", "How to Subscribe"),
        ("official_url", "Official Link"),
    ],
    "booster": [
        ("title", "Title"),
        ("short_title", "Short Title"),
        ("start_at", "Start Date (UTC)"),
        ("end_at", "End Date (UTC)"),
        ("prize_pool", "Reward Pool"),
        ("alpha_threshold", "Alpha Points Threshold"),
        ("unlock_date", "Unlock Date"),
        ("quests", "Quests"),
        ("how_to_join", "How to Claim"),
        ("official_url", "Official Link"),
    ],
}

# Serialize/deserialize wizard datetimes in durable JSON state
def _serialize_wiz(wiz: dict[str, Any]) -> dict[str, Any]:
    out = dict(wiz)
    for k in ("start_at", "end_at"):
        if isinstance(out.get(k), datetime):
            out[k] = out[k].astimezone(timezone.utc).isoformat()
    if isinstance(out.get("prize_pool_amount"), Decimal):
        out["prize_pool_amount"] = str(out["prize_pool_amount"])
    return out


def _deserialize_wiz(raw: dict[str, Any]) -> dict[str, Any]:
    out = dict(raw)
    for k in ("start_at", "end_at"):
        if isinstance(out.get(k), str):
            out[k] = datetime.fromisoformat(out[k]).astimezone(timezone.utc)
    if out.get("prize_pool_amount") is not None and not isinstance(
        out["prize_pool_amount"], Decimal
    ):
        out["prize_pool_amount"] = Decimal(str(out["prize_pool_amount"]))
    return out


def parse_admin_utc_datetime(raw: str) -> datetime | None:
    cleaned = raw.strip().upper().replace("UTC", "").strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def parse_rank_table_lines(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("ranks:"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 2:
            continue
        rng, reward = parts[0], parts[1]
        note = parts[2] if len(parts) >= 3 else ""
        amt, tok = parse_money_amount_and_token(reward)
        rows.append(
            {
                "rank_range": rng,
                "reward": reward,
                "amount": str(amt) if amt is not None else None,
                "token": tok,
                "note": note,
            }
        )
    return rows


def _parse_kv_lines(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            result[k.strip().lower()] = v.strip()
    return result


async def _get_admin_lang(db: Any, user_id: int) -> str:
    user = await db.get_user(user_id)
    return normalize_lang(user.get("language") if user else "en")


async def _is_live_owner(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    """Server-side owner check: env OWNER_TELEGRAM_ID is authoritative, checked first as int."""
    return (await resolve_user_role(context, user_id)) == "owner"


async def _is_live_admin(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    """Server-side admin/owner check: NEVER cached; owner env ID checked before DB admins."""
    return (await resolve_user_role(context, user_id)) in ("owner", "admin")


def _invalidate_event_cache(
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    subcategory_id: int | None = None,
) -> None:
    cache = context.bot_data.get("cache")
    if cache is not None:
        cache.invalidate_event(str(event_id), subcategory_id)


def _get_redactor(context: ContextTypes.DEFAULT_TYPE) -> ErrorSecretRedactor:
    err_svc = context.bot_data.get("error_log")
    if err_svc is not None and hasattr(err_svc, "redactor"):
        return err_svc.redactor
    settings = context.bot_data.get("settings")
    secrets = settings.secrets_for_redaction() if settings is not None else ()
    owner_id = (
        settings.owner_telegram_id
        if settings is not None
        else context.bot_data.get("owner_id")
    )
    return ErrorSecretRedactor(secrets, owner_telegram_id=owner_id)


async def _reply_owner_only(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    back_action: dict[str, Any],
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")
    await show_screen(
        update,
        context,
        screen="adm_denied",
        text=t("en", "admin_only_owner"),
        rows=[[back_lbl, panel_lbl]],
        button_map={back_lbl: back_action, panel_lbl: {"action": "adm_menu"}},
        lang=lang,
    )


# ------------------------------------------------------------------
# Owner / Admin Main Panel (strict role separation — no public menu)
# ------------------------------------------------------------------
async def show_admin_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    prefix_note: str | None = None,
) -> None:
    db = context.bot_data["db"]
    error_log = context.bot_data.get("error_log")
    user_id = update.effective_user.id
    role = await resolve_user_role(context, user_id)
    if role not in ("owner", "admin"):
        # Never reveal that an admin panel exists to public users
        await show_main_menu(update, context)
        return

    try:
        is_owner = role == "owner"
        lang = await _get_admin_lang(db, user_id)
        counts = await db.count_events_by_state()

        all_ev_lbl = t(lang, "btn_admin_all_events")
        rev_lbl = t(lang, "btn_admin_needs_review", count=counts["review_events"])
        add_lbl = t(lang, "btn_admin_manual_add")
        err_lbl = t(lang, "btn_admin_error_logs")
        stats_lbl = t(lang, "btn_admin_stats")
        lang_lbl = t(lang, "btn_panel_lang")

        rows: list[list[str]] = [
            [all_ev_lbl, rev_lbl],
            [add_lbl, err_lbl],
        ]
        bmap: dict[str, dict[str, Any]] = {
            all_ev_lbl: {"action": "adm_events"},
            rev_lbl: {"action": "adm_list", "filter": "review", "page": 0},
            add_lbl: {"action": "wiz_start"},
            err_lbl: {"action": "adm_err_home"},
            stats_lbl: {"action": "adm_stats"},
            lang_lbl: {"action": "adm_lang"},
        }

        if is_owner:
            scan_lbl = t(lang, "btn_owner_scan_all")
            mng_lbl = t(lang, "btn_admin_manage_admins")
            rows.append([scan_lbl])
            rows.append([mng_lbl])
            bmap[scan_lbl] = {"action": "adm_scan_all"}
            bmap[mng_lbl] = {"action": "adm_admins"}

        rows.append([stats_lbl, lang_lbl])

        text = (
            t(lang, "owner_menu_title")
            if is_owner
            else t(lang, "admin_menu_title", role=role.upper())
        )
        if prefix_note:
            text = f"{prefix_note}\n\n{text}"

        await show_screen(
            update,
            context,
            screen="owner_menu" if is_owner else "admin_menu",
            text=text,
            rows=rows,
            button_map=bmap,
            lang=lang,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed rendering %s panel: %s", role, type(exc).__name__)
        if error_log is not None:
            await error_log.log(
                severity="ERROR",
                component="admin",
                error_type=type(exc).__name__,
                message=f"Failed rendering {role} panel: {exc}",
                exc=exc,
                bot_action="sent fallback error message to owner/admin",
            )
        if update.effective_message is not None:
            await update.effective_message.reply_text(
                "⚠️ Panel error logged in Error Logs. Please try /start again."
            )


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_admin_menu(update, context)


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if await _is_live_admin(context, user_id):
        db = context.bot_data["db"]
        lang = await _get_admin_lang(db, user_id)
        await show_admin_menu(update, context, prefix_note=t(lang, "wiz_cancelled"))
    else:
        await show_main_menu(update, context)


async def done_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    session = await load_user_session(db, user_id, cache=cache)
    if session and session.get("screen") == "wiz_booster_quests":
        await _wiz_finish_booster_quests(update, context, session)
    else:
        await show_admin_menu(update, context)


# ------------------------------------------------------------------
# Admin Action Dispatcher (server-side auth check on EVERY call)
# ------------------------------------------------------------------
async def handle_admin_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    action_obj: dict[str, Any],
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    act = str(action_obj.get("action"))
    try:
        await _dispatch_admin_action(update, context, session, action_obj, act)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Admin action '%s' failed: %s", act, type(exc).__name__)
        error_log = context.bot_data.get("error_log")
        if error_log is not None:
            await error_log.log(
                severity="ERROR",
                component="admin",
                error_type=type(exc).__name__,
                message=f"Admin action '{act}' failed: {exc}",
                exc=exc,
                bot_action="returned admin to panel with error notice",
            )
        await show_admin_menu(
            update,
            context,
            prefix_note="⚠️ Action failed (logged in Error Logs). Please try again.",
        )


async def _dispatch_admin_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    action_obj: dict[str, Any],
    act: str,
) -> None:

    if act == "adm_menu":
        await show_admin_menu(update, context)
    elif act == "adm_stats":
        await _show_admin_stats(update, context)
    elif act == "adm_events":
        await _show_admin_events_filter(update, context)
    elif act == "adm_list":
        await _show_admin_events_list(
            update,
            context,
            status_filter=str(action_obj.get("filter", "running")),
            page=int(action_obj.get("page", 0)),
        )
    elif act == "adm_ev":
        await _show_admin_event_actions(update, context, str(action_obj["event_id"]))
    elif act == "adm_hide":
        await _admin_toggle_hide(update, context, str(action_obj["event_id"]), True)
    elif act == "adm_unhide":
        await _admin_toggle_hide(update, context, str(action_obj["event_id"]), False)
    elif act == "adm_del_ask":
        await _admin_delete_ask(update, context, str(action_obj["event_id"]))
    elif act == "adm_del_confirm":
        await _admin_delete_confirm(update, context, session, action_obj)
    elif act == "adm_restore":
        await _admin_restore_event(update, context, str(action_obj["event_id"]))
    elif act == "adm_approve":
        await _admin_approve_event(update, context, str(action_obj["event_id"]))
    elif act == "adm_refresh":
        await _admin_refresh_event(update, context, str(action_obj["event_id"]))
    elif act == "adm_update_lb":
        await _admin_update_leaderboard(update, context, str(action_obj["event_id"]))
    elif act == "adm_ai_bn_draft":
        await _admin_ai_bn_draft(update, context, str(action_obj["event_id"]))
    elif act == "adm_after1000_ask":
        await _admin_after_1000_prompt(update, context, str(action_obj["event_id"]))
    elif act == "adm_scan_all":
        await _owner_scan_all(update, context)
    # Manage Admins (Owner ONLY)
    elif act == "adm_admins":
        await _show_manage_admins(update, context)
    elif act == "adm_add_admin":
        await _add_admin_prompt(update, context)
    elif act == "adm_appoint_confirm":
        await _add_admin_confirm(update, context, session, action_obj)
    elif act == "adm_rm_admin":
        await _remove_admin(update, context, int(action_obj["target_user_id"]))
    # Edit Event Details
    elif act == "adm_edit_start":
        await _edit_pick_field_screen(update, context, str(action_obj["event_id"]))
    elif act == "adm_edit_field":
        await _edit_after_field_picked(
            update, context, str(action_obj["event_id"]), str(action_obj["field"])
        )
    elif act == "adm_edit_lang":
        await _edit_prompt_value(
            update,
            context,
            str(action_obj["event_id"]),
            str(action_obj["field"]),
            str(action_obj["lang"]),
        )
    # Error Logs
    elif act == "adm_err_home":
        await _show_error_logs_list(update, context, filter_key="all", page=0)
    elif act == "adm_err_list":
        await _show_error_logs_list(
            update,
            context,
            filter_key=str(action_obj.get("filter", "all")),
            page=int(action_obj.get("page", 0)),
        )
    elif act == "adm_err_download_txt":
        await _download_error_logs_txt(
            update,
            context,
            limit=int(action_obj.get("limit", ERROR_LOGS_TXT_MAX_ENTRIES)),
        )
    elif act == "adm_err_explain_bn":
        await _admin_explain_latest_error_bn(update, context)
    elif act == "adm_err_view":
        await _show_error_log_detail(update, context, str(action_obj["log_id"]))
    elif act == "adm_err_copy":
        await _copy_error_log_for_muse(update, context, str(action_obj["log_id"]))
    elif act == "adm_err_copy10":
        await _copy_last_10_error_logs(
            update, context, str(action_obj.get("filter", "all"))
        )
    elif act == "adm_err_clear_ask":
        await _error_logs_clear_ask(update, context)
    elif act == "adm_err_clear_confirm":
        await _error_logs_clear_confirm(update, context, session, action_obj)
    # Manual Add 13-Step Wizard
    elif act == "wiz_start":
        await _wiz_step_1_category(update, context)
    elif act == "wiz_cat":
        await _wiz_step_2_subcategory(
            update, context, int(action_obj["category_id"]), session
        )
    elif act == "wiz_sub":
        await _wiz_step_3_event_type(
            update,
            context,
            int(action_obj["subcategory_id"]),
            str(action_obj["subcategory_key"]),
            session,
        )
    elif act == "wiz_type":
        await _wiz_step_4_title_bn(update, context, str(action_obj["event_type"]), session)
    elif act == "wiz_back":
        await _wiz_go_to_step(update, context, int(action_obj["step"]), session)
    elif act == "wiz_prev":
        await _wiz_step_13_preview(
            update, context, session, preview_lang=str(action_obj.get("lang", "bn"))
        )
    elif act == "wiz_publish":
        await _wiz_publish(update, context, session, action_obj)
    elif act == "wiz_done_quests":
        await _wiz_finish_booster_quests(update, context, session)
    else:
        await show_admin_menu(update, context)


async def handle_admin_text_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
) -> None:
    """Handle free-text input ONLY on explicit admin input screens (always re-checks DB auth)."""
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    screen = session.get("screen")
    if screen == "adm_add_admin_target":
        await _add_admin_receive_target(update, context)
    elif screen == "adm_edit_value":
        await _edit_receive_value(update, context, session)
    elif screen == "adm_after1000_input":
        await _admin_after_1000_receive(update, context, session)
    elif screen == "wiz_title_bn":
        await _wiz_receive_title_bn(update, context, session)
    elif screen == "wiz_title_en":
        await _wiz_receive_title_en(update, context, session)
    elif screen == "wiz_start_at":
        await _wiz_receive_start_at(update, context, session)
    elif screen == "wiz_end_at":
        await _wiz_receive_end_at(update, context, session)
    elif screen == "wiz_prize_pool":
        await _wiz_receive_prize_pool(update, context, session)
    elif screen == "wiz_type_fields":
        await _wiz_receive_type_fields(update, context, session)
    elif screen == "wiz_booster_quests":
        await _wiz_receive_booster_quest(update, context, session)
    elif screen == "wiz_how_bn":
        await _wiz_receive_how_bn(update, context, session)
    elif screen == "wiz_how_en":
        await _wiz_receive_how_en(update, context, session)
    elif screen == "wiz_official_url":
        await _wiz_receive_official_url(update, context, session)
    else:
        await show_admin_menu(update, context)


# ------------------------------------------------------------------
# Stats & Events Management
# ------------------------------------------------------------------
async def _show_admin_stats(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    ustats = await db.get_user_stats()
    estats = await db.count_events_by_state()
    last_check = await db.get_last_check_time()
    text = t(
        lang,
        "admin_stats_text",
        total_users=ustats["total_users"],
        notif_on_users=ustats["notif_on_users"],
        blocked_users=ustats["blocked_users"],
        running_events=estats["running_events"],
        review_events=estats["review_events"],
        last_check=escape(format_utc_dhaka(last_check, lang)),
    )
    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")
    await show_screen(
        update,
        context,
        screen="adm_stats",
        text=text,
        rows=[[back_lbl, panel_lbl]],
        button_map={back_lbl: {"action": "adm_menu"}, panel_lbl: {"action": "adm_menu"}},
        lang=lang,
    )


async def _show_admin_events_filter(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    r_lbl = t(lang, "btn_filter_running")
    u_lbl = t(lang, "btn_filter_upcoming")
    h_lbl = t(lang, "btn_filter_hidden")
    e_lbl = t(lang, "btn_filter_ended")
    rev_lbl = t(lang, "btn_filter_review")
    d_lbl = t(lang, "btn_filter_deleted")
    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")

    rows = [
        [r_lbl, u_lbl],
        [h_lbl, e_lbl],
        [rev_lbl, d_lbl],
        [back_lbl, panel_lbl],
    ]
    bmap = {
        r_lbl: {"action": "adm_list", "filter": "running", "page": 0},
        u_lbl: {"action": "adm_list", "filter": "upcoming", "page": 0},
        h_lbl: {"action": "adm_list", "filter": "hidden", "page": 0},
        e_lbl: {"action": "adm_list", "filter": "ended", "page": 0},
        rev_lbl: {"action": "adm_list", "filter": "review", "page": 0},
        d_lbl: {"action": "adm_list", "filter": "deleted", "page": 0},
        back_lbl: {"action": "adm_menu"},
        panel_lbl: {"action": "adm_menu"},
    }
    await show_screen(
        update,
        context,
        screen="adm_events_filter",
        text=t(lang, "admin_events_filter"),
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def _show_admin_events_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status_filter: str = "running",
    page: int = 0,
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    events = await db.list_events_for_admin(status_filter, lang)

    raw_pairs = []
    for ev, det in events:
        title = (det.get("short_title") or det.get("title") or "Event")[:28]
        badge = "👁️ " if ev.get("is_hidden") else ("⚠️ " if ev.get("needs_review") else "")
        raw_pairs.append((f"{badge}{title} ({ev['status']})", str(ev["id"])))
    unique_pairs = make_unique_button_labels(raw_pairs)

    total_pages = max(1, (len(unique_pairs) + ADMIN_EVENTS_PER_PAGE - 1) // ADMIN_EVENTS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    page_items = unique_pairs[
        page * ADMIN_EVENTS_PER_PAGE : (page + 1) * ADMIN_EVENTS_PER_PAGE
    ]

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for lbl, ev_id in page_items:
        rows.append([lbl])
        bmap[lbl] = {"action": "adm_ev", "event_id": ev_id}

    if total_pages > 1:
        nav: list[str] = []
        if page > 0:
            p_lbl = t(lang, "btn_prev_page")
            nav.append(p_lbl)
            bmap[p_lbl] = {"action": "adm_list", "filter": status_filter, "page": page - 1}
        if page + 1 < total_pages:
            n_lbl = t(lang, "btn_next_page")
            nav.append(n_lbl)
            bmap[n_lbl] = {"action": "adm_list", "filter": status_filter, "page": page + 1}
        if nav:
            rows.append(nav)

    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")
    rows.append([back_lbl, panel_lbl])
    bmap[back_lbl] = {"action": "adm_events"}
    bmap[panel_lbl] = {"action": "adm_menu"}

    header = f"📋 <b>Events ({escape(status_filter)})</b> — {len(events)} found"
    if total_pages > 1:
        header += f" (Page {page + 1}/{total_pages})"

    await show_screen(
        update,
        context,
        screen="adm_events_list",
        text=header,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"filter": status_filter, "page": page},
    )


async def _show_admin_event_actions(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    prefix_note: str | None = None,
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    pair = await db.get_event_with_detail(event_id, lang)
    if not pair:
        await _show_admin_events_filter(update, context)
        return

    ev, det = pair
    locked = ev.get("locked_fields") or []
    locked_str = ", ".join(f"🔒{escape(str(f))}" for f in locked) if locked else "None"
    reason_line = (
        f"\n⚠️ Review reason: <i>{escape(str(ev['review_reason']))}</i>"
        if ev.get("review_reason")
        else ""
    )
    fetch_line = ""
    if ev.get("event_type") == "spot_tournament":
        checkers = context.bot_data.get("checkers") or {}
        lb_chk = checkers.get("leaderboard")
        meta = lb_chk.get_last_fetch_meta(event_id) if lb_chk and hasattr(lb_chk, "get_last_fetch_meta") else None
        if meta:
            fetch_line = (
                f"\n📊 Last leaderboard fetch: <code>{escape(str(meta.get('status', '-')))}</code> "
                f"at {escape(str(meta.get('last_fetch_at', '-'))[:19])} UTC"
            )
    text = (
        t(
            lang,
            "admin_event_actions",
            title=escape(det.get("title") or ""),
            event_type=ev["event_type"],
            status=ev["status"],
            is_hidden=str(bool(ev.get("is_hidden"))),
            needs_review=str(bool(ev.get("needs_review"))),
            locked=locked_str,
        )
        + reason_line
        + fetch_line
    )
    if prefix_note:
        text = f"{prefix_note}\n\n{text}"

    edit_lbl = t(lang, "btn_admin_edit")
    hide_lbl = t(lang, "btn_admin_unhide") if ev.get("is_hidden") else t(lang, "btn_admin_hide")
    del_lbl = t(lang, "btn_admin_restore") if ev["status"] == "deleted" else t(lang, "btn_admin_delete")
    ref_lbl = (
        t(lang, "btn_admin_update_leaderboard")
        if ev.get("event_type") == "spot_tournament"
        else t(lang, "btn_admin_refresh_now")
    )
    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")

    rows: list[list[str]] = [
        [edit_lbl, hide_lbl],
        [del_lbl, ref_lbl],
    ]
    bmap: dict[str, dict[str, Any]] = {
        edit_lbl: {"action": "adm_edit_start", "event_id": event_id},
        hide_lbl: {
            "action": "adm_unhide" if ev.get("is_hidden") else "adm_hide",
            "event_id": event_id,
        },
        del_lbl: {
            "action": "adm_restore" if ev["status"] == "deleted" else "adm_del_ask",
            "event_id": event_id,
        },
        ref_lbl: {
            "action": "adm_update_lb" if ev.get("event_type") == "spot_tournament" else "adm_refresh",
            "event_id": event_id,
        },
        back_lbl: {"action": "adm_events"},
        panel_lbl: {"action": "adm_menu"},
    }
    if ev.get("event_type") == "spot_tournament" and ev["status"] != "deleted":
        a1000_lbl = t(lang, "btn_admin_set_after_1000")
        rows.append([a1000_lbl])
        bmap[a1000_lbl] = {"action": "adm_after1000_ask", "event_id": event_id}
    gemini = context.bot_data.get("gemini")
    if gemini is not None and getattr(gemini, "enabled", False) and ev["status"] != "deleted":
        ai_bn_lbl = t(lang, "btn_admin_ai_bn_draft")
        rows.append([ai_bn_lbl])
        bmap[ai_bn_lbl] = {"action": "adm_ai_bn_draft", "event_id": event_id}
    if ev.get("needs_review") and ev["status"] != "deleted":
        app_lbl = t(lang, "btn_admin_approve_publish")
        rows.append([app_lbl])
        bmap[app_lbl] = {"action": "adm_approve", "event_id": event_id}

    rows.append([back_lbl, panel_lbl])

    await show_screen(
        update,
        context,
        screen="adm_event_actions",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"event_id": event_id},
    )


async def _admin_toggle_hide(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    hide: bool,
) -> None:
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    ev_upd = await db.update_event_fields(event_id, {"is_hidden": hide})
    _invalidate_event_cache(context, event_id, ev_upd.get("subcategory_id"))
    await db.log_audit(
        user_id,
        "hide_event" if hide else "unhide_event",
        event_id,
        {"is_hidden": hide},
    )
    note = t(lang, "admin_hidden_ok" if hide else "admin_unhidden_ok")
    await _show_admin_event_actions(update, context, event_id, prefix_note=note)


async def _admin_delete_ask(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    token = uuid.uuid4().hex[:12]
    yes_lbl = t(lang, "btn_yes_delete")
    no_lbl = t(lang, "btn_no")
    await show_screen(
        update,
        context,
        screen="adm_del_confirm",
        text=t(lang, "admin_confirm_delete"),
        rows=[[yes_lbl, no_lbl]],
        button_map={
            yes_lbl: {"action": "adm_del_confirm", "event_id": event_id, "token": token},
            no_lbl: {"action": "adm_ev", "event_id": event_id},
        },
        lang=lang,
        state_json={"pending": "delete_event", "event_id": event_id, "token": token},
        ttl_seconds=600,
    )


async def _admin_delete_confirm(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    action_obj: dict[str, Any],
) -> None:
    state = session.get("state_json") or {}
    if (
        session.get("screen") != "adm_del_confirm"
        or state.get("pending") != "delete_event"
        or state.get("token") != action_obj.get("token")
        or state.get("event_id") != action_obj.get("event_id")
    ):
        await show_admin_menu(update, context)
        return

    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    event_id = str(action_obj["event_id"])
    ev_upd = await db.update_event_fields(event_id, {"status": "deleted"})
    _invalidate_event_cache(context, event_id, ev_upd.get("subcategory_id"))
    await db.log_audit(user_id, "delete_event", event_id, {"status": "deleted"})
    await show_admin_menu(update, context, prefix_note=t(lang, "admin_deleted_ok"))


async def _admin_restore_event(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    ev = await db.get_event(event_id)
    if ev:
        now = datetime.now(timezone.utc)
        new_status = (
            "running"
            if ev["start_at"] <= now < ev["end_at"]
            else ("upcoming" if now < ev["start_at"] else "ended")
        )
        await db.update_event_fields(event_id, {"status": new_status})
        _invalidate_event_cache(context, event_id, ev.get("subcategory_id"))
        await db.log_audit(user_id, "restore_event", event_id, {"status": new_status})
    await _show_admin_event_actions(
        update, context, event_id, prefix_note=t(lang, "admin_restored_ok")
    )


async def _admin_approve_event(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    updated = await db.update_event_fields(
        event_id, {"needs_review": False, "review_reason": None}
    )
    _invalidate_event_cache(context, event_id, updated.get("subcategory_id"))
    await db.log_audit(user_id, "approve_event", event_id, {})
    notifier = context.bot_data.get("notifier")
    if notifier and updated.get("status") in ("running", "upcoming"):
        await notifier.notify_new_event(updated)
    await _show_admin_event_actions(
        update, context, event_id, prefix_note=t(lang, "admin_approved_ok")
    )


async def _admin_refresh_event(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    db = context.bot_data["db"]
    ev = await db.get_event(event_id)
    checkers = context.bot_data.get("checkers") or {}
    error_log = context.bot_data.get("error_log")
    prefix_note: str | None = None
    if ev:
        _invalidate_event_cache(context, event_id, ev.get("subcategory_id"))
        try:
            if ev["event_type"] == "spot_tournament" and "leaderboard" in checkers:
                await checkers["leaderboard"].check_event(ev, raise_on_error=True)
            elif ev["event_type"] == "defi" and "onchain" in checkers:
                await checkers["onchain"].scan_event_by_id(event_id)
            prefix_note = "🔄 Live refresh completed."
        except Exception as exc:  # noqa: BLE001
            logger.warning("Admin refresh failed for event_id=%s: %s", event_id, exc)
            if error_log is not None:
                await error_log.log(
                    severity="ERROR",
                    component="admin",
                    error_type=type(exc).__name__,
                    message=f"Admin refresh failed for event_id={event_id}: {exc}",
                    exc=exc,
                    event_id=event_id,
                    bot_action="kept last good data and returned to event actions",
                )
            prefix_note = "⚠️ Live refresh failed — kept last good data (logged in Error Logs)."
    await _show_admin_event_actions(update, context, event_id, prefix_note=prefix_note)


async def _admin_update_leaderboard(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    """Admin/Owner polite Update Leaderboard: progress -> fetch -> compute -> save -> BN/EN summary."""
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    ev = await db.get_event(event_id)
    checkers = context.bot_data.get("checkers") or {}
    lb = checkers.get("leaderboard")
    if not ev or lb is None:
        await _show_admin_event_actions(
            update, context, event_id, prefix_note="⚠️ Leaderboard checker unavailable."
        )
        return

    # Respect cooldown BEFORE sending a progress message (zero HTTP!)
    rem = lb.manual_cooldown_remaining(event_id) if hasattr(lb, "manual_cooldown_remaining") else 0
    if rem > 0:
        await _show_admin_event_actions(
            update,
            context,
            event_id,
            prefix_note=t(lang, "lb_update_cooldown", seconds=rem),
        )
        return

    if update.effective_message is not None:
        try:
            await update.effective_message.reply_text(
                text=t(lang, "lb_update_progress"),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception:  # noqa: BLE001
            pass

    res = await lb.manual_update_event(ev)
    status = res.get("status")
    if status == "cooldown":
        note = t(lang, "lb_update_cooldown", seconds=res.get("remaining_seconds", 60))
    elif status in ("updated", "unchanged"):
        if status == "updated":
            _invalidate_event_cache(context, event_id, ev.get("subcategory_id"))
        det = await db.get_event_detail(event_id, lang) or await db.get_event_detail(event_id, "en") or {}
        from bot.checkers.leaderboard import extract_proportional_tier

        pool_amt, token, cap = extract_proportional_tier(det, ev)
        headline = t(
            lang,
            "lb_update_summary_updated" if status == "updated" else "lb_update_summary_unchanged",
        )
        lines = [headline]
        ranked = res.get("ranked_total")
        a1000_cnt = res.get("after_1000_count")
        a1000_vol = res.get("after_1000_total_volume")
        if ranked is not None:
            if a1000_cnt is not None and a1000_cnt > 0 and a1000_vol is not None and a1000_vol > 0:
                lines.append(
                    f"• <b>{t(lang, 'label_after_1000')}:</b> "
                    f"{escape(t(lang, 'spot_after_1000_users', count=f'{int(a1000_cnt):,}'))}"
                    f"{escape(t(lang, 'spot_ranked_suffix', ranked=f'{int(ranked):,}'))}"
                )
                lines.append(
                    f"• <b>{t(lang, 'label_after_1000_volume')}:</b> {escape(format_usd_amount(a1000_vol))}"
                )
                if pool_amt is not None and pool_amt > 0 and token:
                    per_1000 = (pool_amt / a1000_vol) * Decimal("1000")
                    cap_part = (
                        t(lang, "spot_cap_suffix", cap=format_decimal(cap), token=token)
                        if cap is not None
                        else ""
                    )
                    lines.append(
                        f"• <b>{t(lang, 'label_per_1000_volume')}:</b> "
                        f"~{escape(format_reward_estimate(per_1000))} {escape(token)}{escape(cap_part)}"
                    )
            else:
                lines.append(
                    f"• <b>{t(lang, 'label_after_1000')}:</b> "
                    f"{escape(t(lang, 'spot_under_1000_notice', ranked=f'{int(ranked):,}'))}"
                )
        if res.get("binance_updated_at") is not None:
            lines.append(
                f"• <b>{t(lang, 'label_leaderboard_updated')}:</b> "
                f"{escape(format_utc_dhaka(res['binance_updated_at'], lang))}"
            )
        pages = int(res.get("pages_fetched") or 0)
        dur = float(res.get("duration_seconds") or 0.0)
        lines.append(f"• Pages: <b>{pages}</b> | Duration: <b>{dur:.2f}s</b>")
        note = "\n".join(lines)
    elif status == "blocked_202":
        note = t(lang, "lb_update_blocked_202")
    else:
        note = t(lang, "lb_update_failed")
    await _show_admin_event_actions(update, context, event_id, prefix_note=note)


async def _admin_ai_bn_draft(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    """Generate a guarded AI Bengali translation draft labelled 'AI সাজেশন — অ্যাডমিন রিভিউ'."""
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    gemini = context.bot_data.get("gemini")
    if gemini is None or not getattr(gemini, "enabled", False):
        await _show_admin_event_actions(
            update, context, event_id, prefix_note="ℹ️ Gemini AI advisor is OFF (GEMINI_API_KEY not set)."
        )
        return
    det_en = await db.get_event_detail(event_id, "en")
    if not det_en:
        await _show_admin_event_actions(update, context, event_id, prefix_note="⚠️ English detail not found.")
        return
    draft = await gemini.draft_bengali_translation(det_en, admin_id=user_id, event_id=event_id)
    if draft is None:
        await _show_admin_event_actions(
            update, context, event_id, prefix_note="⚠️ AI Bengali draft unavailable right now (non-blocking)."
        )
        return
    lines = [
        f"🤖 <b>{escape(draft.label_en)} / {escape(draft.label_bn)}</b>",
        f"<b>Title (BN):</b> {escape(draft.title_bn or '(discarded / unchanged)')}",
        f"<b>Short Title (BN):</b> {escape(draft.short_title_bn or '(discarded / unchanged)')}",
    ]
    if draft.how_to_join_bn:
        lines.append(f"<b>How to Join (BN):</b>\n{escape(draft.how_to_join_bn)}")
    if draft.discarded_unverified:
        lines.append(f"<i>Discarded unverified fields: {escape(', '.join(draft.discarded_unverified))}</i>")
    await _show_admin_event_actions(update, context, event_id, prefix_note="\n".join(lines))


# ------------------------------------------------------------------
# Owner-Only "Check All Events & Add"
# ------------------------------------------------------------------
async def _owner_scan_all(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_owner(context, user_id):
        await _reply_owner_only(update, context, {"action": "adm_menu"})
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    scanner = context.bot_data.get("scanner")
    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")

    if scanner is None:
        await show_screen(
            update,
            context,
            screen="adm_scan_done",
            text="Scanner service is not initialized.",
            rows=[[back_lbl, panel_lbl]],
            button_map={back_lbl: {"action": "adm_menu"}, panel_lbl: {"action": "adm_menu"}},
            lang=lang,
        )
        return

    if scanner.is_running:
        await show_screen(
            update,
            context,
            screen="adm_scan_done",
            text=t(lang, "scan_already_running"),
            rows=[[back_lbl, panel_lbl]],
            button_map={back_lbl: {"action": "adm_menu"}, panel_lbl: {"action": "adm_menu"}},
            lang=lang,
        )
        return

    progress_msg = await update.effective_message.reply_text(
        text=t(lang, "scan_progress_start"),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )

    async def _progress(stage: str) -> None:
        key = {
            "spot_alpha_web3": "scan_progress_start",
            "validating": "scan_progress_validating",
            "live_data": "scan_progress_live",
        }.get(stage, "scan_progress_start")
        if progress_msg is not None and hasattr(progress_msg, "edit_text"):
            try:
                await progress_msg.edit_text(
                    text=t(lang, key),
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            except Exception:  # noqa: BLE001
                pass

    report = await scanner.run_full_scan(owner_id=user_id, progress_cb=_progress)
    summary_text = format_scan_summary(report, lang)
    await show_screen(
        update,
        context,
        screen="adm_scan_done",
        text=summary_text,
        rows=[[back_lbl, panel_lbl]],
        button_map={back_lbl: {"action": "adm_menu"}, panel_lbl: {"action": "adm_menu"}},
        lang=lang,
    )


# ------------------------------------------------------------------
# Manage Admins (Owner ONLY)
# ------------------------------------------------------------------
async def _show_manage_admins(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    prefix_note: str | None = None,
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_owner(context, user_id):
        await _reply_owner_only(update, context, {"action": "adm_menu"})
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    admins = await db.list_admins()

    lines = [t(lang, "admin_manage_title")]
    add_lbl = t(lang, "btn_add_admin")
    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")

    rows: list[list[str]] = [[add_lbl]]
    bmap: dict[str, dict[str, Any]] = {
        add_lbl: {"action": "adm_add_admin"},
        back_lbl: {"action": "adm_menu"},
        panel_lbl: {"action": "adm_menu"},
    }

    rm_pairs: list[tuple[str, str]] = []
    for adm in admins:
        uname = f"@{adm['username']}" if adm.get("username") else "(no username)"
        lines.append(
            f"  • <code>{adm['user_id']}</code> {escape(uname)} — <b>{adm['role']}</b>"
        )
        if adm["role"] != "owner":
            label = uname if adm.get("username") else str(adm["user_id"])
            rm_pairs.append((t(lang, "btn_remove_admin", label=label), str(adm["user_id"])))

    for lbl, target_uid in make_unique_button_labels(rm_pairs):
        rows.append([lbl])
        bmap[lbl] = {"action": "adm_rm_admin", "target_user_id": int(target_uid)}

    rows.append([back_lbl, panel_lbl])
    body = "\n".join(lines)
    if prefix_note:
        body = f"{prefix_note}\n\n{body}"

    await show_screen(
        update,
        context,
        screen="adm_admins",
        text=body,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def _remove_admin(
    update: Update, context: ContextTypes.DEFAULT_TYPE, target_id: int
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_owner(context, user_id):
        await _reply_owner_only(update, context, {"action": "adm_menu"})
        return
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    lang = await _get_admin_lang(db, user_id)
    try:
        removed = await db.remove_admin(user_id, target_id)
        if removed:
            await invalidate_role_session(db, cache, target_id)
            await db.log_audit(user_id, "remove_admin", None, {"target_user_id": target_id})
            note = t(lang, "admin_removed_ok", user_id=target_id)
        else:
            note = None
    except PermissionError as exc:
        note = str(exc)
    await _show_manage_admins(update, context, prefix_note=note)


async def _add_admin_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_owner(context, user_id):
        await _reply_owner_only(update, context, {"action": "adm_menu"})
        return
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    cancel_lbl = t(lang, "btn_cancel")
    await show_screen(
        update,
        context,
        screen="adm_add_admin_target",
        text=t(lang, "admin_ask_target"),
        rows=[[cancel_lbl]],
        button_map={cancel_lbl: {"action": "adm_admins"}},
        lang=lang,
    )


async def _add_admin_receive_target(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_owner(context, user_id):
        await _reply_owner_only(update, context, {"action": "adm_menu"})
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    raw = sanitize_text(update.effective_message.text, max_length=64, allow_newlines=False)
    cancel_lbl = t(lang, "btn_cancel")

    target_id: int | None = None
    target_username: str | None = None

    if raw.startswith("@"):
        uname = raw.lstrip("@").strip()
        user_row = await db.get_user_by_username(uname)
        if user_row:
            target_id = int(user_row["id"])
            target_username = user_row.get("username") or uname
        else:
            try:
                chat = await context.bot.get_chat(f"@{uname}")
                target_id = int(chat.id)
                target_username = chat.username or uname
            except Exception:  # noqa: BLE001
                await show_screen(
                    update,
                    context,
                    screen="adm_add_admin_target",
                    text=t(lang, "admin_username_not_started"),
                    rows=[[cancel_lbl]],
                    button_map={cancel_lbl: {"action": "adm_admins"}},
                    lang=lang,
                )
                return
    elif re.fullmatch(r"\d{4,15}", raw):
        target_id = int(raw)
        existing_user = await db.get_user(target_id)
        if existing_user:
            target_username = existing_user.get("username")
    else:
        await show_screen(
            update,
            context,
            screen="adm_add_admin_target",
            text=t(lang, "admin_invalid_target"),
            rows=[[cancel_lbl]],
            button_map={cancel_lbl: {"action": "adm_admins"}},
            lang=lang,
        )
        return

    token = uuid.uuid4().hex[:12]
    yes_lbl = t(lang, "btn_confirm")
    no_lbl = t(lang, "btn_no")
    await show_screen(
        update,
        context,
        screen="adm_add_admin_confirm",
        text=t(
            lang,
            "admin_confirm_appoint",
            user_id=target_id,
            username=f"@{escape(target_username)}" if target_username else "(unknown)",
        ),
        rows=[[yes_lbl, no_lbl]],
        button_map={
            yes_lbl: {
                "action": "adm_appoint_confirm",
                "target_user_id": target_id,
                "target_username": target_username,
                "token": token,
            },
            no_lbl: {"action": "adm_admins"},
        },
        lang=lang,
        state_json={
            "pending": "appoint_admin",
            "target_user_id": target_id,
            "target_username": target_username,
            "token": token,
        },
        ttl_seconds=600,
    )


async def _add_admin_confirm(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    action_obj: dict[str, Any],
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_owner(context, user_id):
        await _reply_owner_only(update, context, {"action": "adm_menu"})
        return
    state = session.get("state_json") or {}
    if (
        session.get("screen") != "adm_add_admin_confirm"
        or state.get("pending") != "appoint_admin"
        or state.get("token") != action_obj.get("token")
    ):
        await _show_manage_admins(update, context)
        return

    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    lang = await _get_admin_lang(db, user_id)
    target_uid = int(state["target_user_id"])
    target_uname = state.get("target_username")

    await db.add_admin(user_id, target_uid, target_uname)
    await invalidate_role_session(db, cache, target_uid)
    await db.log_audit(
        user_id,
        "appoint_admin",
        None,
        {"user_id": target_uid, "username": target_uname},
    )
    try:
        await context.bot.send_message(
            chat_id=target_uid, text=t("en", "admin_appointed_notice")
        )
    except Exception:  # noqa: BLE001
        logger.info("Could not DM new admin %s", target_uid)

    await _show_manage_admins(
        update, context, prefix_note=t(lang, "admin_appointed_ok", user_id=target_uid)
    )


# ------------------------------------------------------------------
# Edit Details + Field Locking (§0.3, §11.5)
# ------------------------------------------------------------------
async def _edit_pick_field_screen(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    ev = await db.get_event(event_id)
    if not ev:
        await show_admin_menu(update, context)
        return

    locked = set(ev.get("locked_fields") or [])
    fields = EDIT_FIELDS_BY_TYPE.get(ev["event_type"], EDIT_FIELDS_BY_TYPE["spot_tournament"])
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    pair_row: list[str] = []
    for fkey, flabel in fields:
        is_locked = (
            fkey in locked
            or f"bn.{fkey}" in locked
            or f"en.{fkey}" in locked
            or f"bn.extra.{fkey}" in locked
            or f"en.extra.{fkey}" in locked
        )
        lbl = f"{flabel} 🔒" if is_locked else flabel
        pair_row.append(lbl)
        bmap[lbl] = {"action": "adm_edit_field", "event_id": event_id, "field": fkey}
        if len(pair_row) == 2:
            rows.append(pair_row)
            pair_row = []
    if pair_row:
        rows.append(pair_row)

    back_lbl = t(lang, "btn_back")
    cancel_lbl = t(lang, "btn_cancel")
    rows.append([back_lbl, cancel_lbl])
    bmap[back_lbl] = {"action": "adm_ev", "event_id": event_id}
    bmap[cancel_lbl] = {"action": "adm_ev", "event_id": event_id}

    await show_screen(
        update,
        context,
        screen="adm_edit_field",
        text=t(lang, "admin_edit_pick_field"),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"event_id": event_id},
    )


async def _edit_after_field_picked(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    fkey: str,
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    if fkey in SHARED_EDIT_FIELDS:
        await _edit_prompt_value(update, context, event_id, fkey, None)
        return

    bn_lbl = "বাংলা (BN)"
    en_lbl = "English (EN)"
    back_lbl = t(lang, "btn_back")
    cancel_lbl = t(lang, "btn_cancel")
    await show_screen(
        update,
        context,
        screen="adm_edit_lang",
        text=t(lang, "admin_edit_pick_lang", field=fkey),
        rows=[[bn_lbl, en_lbl], [back_lbl, cancel_lbl]],
        button_map={
            bn_lbl: {"action": "adm_edit_lang", "event_id": event_id, "field": fkey, "lang": "bn"},
            en_lbl: {"action": "adm_edit_lang", "event_id": event_id, "field": fkey, "lang": "en"},
            back_lbl: {"action": "adm_edit_start", "event_id": event_id},
            cancel_lbl: {"action": "adm_ev", "event_id": event_id},
        },
        lang=lang,
        state_json={"event_id": event_id, "field": fkey},
    )


async def _edit_prompt_value(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    fkey: str,
    target_lang: str | None,
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    hint = ""
    if fkey in ("start_at", "end_at"):
        hint = "Format: <code>YYYY-MM-DD HH:MM UTC</code>"
    elif fkey == "prize_pool":
        hint = "Example: <code>400 BNB</code>"
    elif fkey == "official_url":
        hint = "Must start with <code>https://www.binance.com/</code> or <code>https://web3.binance.com/</code>"
    elif fkey == "rank_table":
        hint = "One row per line: <code>1st | 4 BNB</code> (must sum to prize pool)"
    elif fkey == "pairs":
        hint = "Comma-separated pairs, e.g. <code>ETH/USDC, SIGN/USDT</code>"
    elif fkey == "quests":
        hint = "One quest per line, e.g. <code>Swap $50 on BNB Chain</code>"
    elif fkey == "leaderboard_resource_id":
        hint = "Numeric Main leaderboard resourceId (e.g. <code>100048970</code>). Do NOT enter a Sprint Round ID."

    lang_label = "All" if target_lang is None else ("বাংলা" if target_lang == "bn" else "English")
    back_lbl = t(lang, "btn_back")
    cancel_lbl = t(lang, "btn_cancel")
    await show_screen(
        update,
        context,
        screen="adm_edit_value",
        text=t(
            lang, "admin_edit_send_value", field=fkey, lang_label=lang_label, hint=hint
        ),
        rows=[[back_lbl, cancel_lbl]],
        button_map={
            back_lbl: {"action": "adm_edit_start", "event_id": event_id},
            cancel_lbl: {"action": "adm_ev", "event_id": event_id},
        },
        lang=lang,
        state_json={"event_id": event_id, "field": fkey, "target_lang": target_lang},
    )


async def _edit_receive_value(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
) -> None:
    db = context.bot_data["db"]
    event_service = context.bot_data["event_service"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    state = session.get("state_json") or {}
    event_id = state.get("event_id")
    fkey = state.get("field")
    target_lang = state.get("target_lang")
    if not event_id or not fkey:
        await show_admin_menu(update, context)
        return

    max_len = 200 if fkey in ("title", "short_title", "prize_pool") else 2500
    raw = sanitize_text(
        update.effective_message.text,
        max_length=max_len,
        allow_newlines=(
            fkey
            not in (
                "title",
                "short_title",
                "start_at",
                "end_at",
                "prize_pool",
                "official_url",
            )
        ),
    )

    parsed_val: Any = raw
    if fkey in ("start_at", "end_at"):
        dt = parse_admin_utc_datetime(raw)
        if not dt:
            await update.effective_message.reply_text(
                t(lang, "wiz_bad_date"), parse_mode=ParseMode.HTML
            )
            return
        parsed_val = dt
    elif fkey == "rank_table":
        rows = parse_rank_table_lines(raw)
        if not rows:
            await update.effective_message.reply_text(
                "No valid rows found. Use format: <code>1st | 4 BNB</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        parsed_val = rows
    elif fkey == "pairs":
        parsed_val = [p.strip().upper() for p in raw.split(",") if p.strip()]
    elif fkey == "quests":
        parsed_val = [
            {"action": ln.strip(), "verification": "Verified in Binance Wallet"}
            for ln in raw.splitlines()
            if ln.strip()
        ]

    ok, msg = await event_service.admin_edit_field(
        admin_id=user_id,
        event_id=event_id,
        field_name=fkey,
        language=target_lang,
        new_value=parsed_val,
    )
    if not ok:
        await update.effective_message.reply_text(
            f"❌ {escape(msg)}", parse_mode=ParseMode.HTML
        )
        return

    lang_label = "All" if target_lang is None else ("বাংলা" if target_lang == "bn" else "English")
    note = t(lang, "admin_edit_saved", field=fkey, lang_label=lang_label)
    await _show_admin_event_actions(update, context, event_id, prefix_note=note)


async def _admin_after_1000_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    back_lbl = t(lang, "btn_back")
    cancel_lbl = t(lang, "btn_cancel")
    await show_screen(
        update,
        context,
        screen="adm_after1000_input",
        text=t(lang, "admin_after_1000_prompt"),
        rows=[[back_lbl, cancel_lbl]],
        button_map={
            back_lbl: {"action": "adm_ev", "event_id": event_id},
            cancel_lbl: {"action": "adm_ev", "event_id": event_id},
        },
        lang=lang,
        state_json={"event_id": event_id},
    )


async def _admin_after_1000_receive(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
) -> None:
    db = context.bot_data["db"]
    event_service = context.bot_data["event_service"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    state = session.get("state_json") or {}
    event_id = state.get("event_id")
    if not event_id:
        await show_admin_menu(update, context)
        return

    raw = sanitize_text(update.effective_message.text, max_length=120, allow_newlines=False)
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) not in (2, 3):
        await update.effective_message.reply_text(
            t(lang, "admin_after_1000_bad_input"), parse_mode=ParseMode.HTML
        )
        return

    try:
        cnt = int(parts[0].replace(",", "").strip())
        vol_str = parts[1].replace(",", "").replace("$", "").strip()
        vol_dec = Decimal(vol_str)
        ranked_total = int(parts[2].replace(",", "").strip()) if len(parts) == 3 else None
    except Exception:  # noqa: BLE001
        await update.effective_message.reply_text(
            t(lang, "admin_after_1000_bad_input"), parse_mode=ParseMode.HTML
        )
        return

    ok, msg, summary = await event_service.admin_set_after_1000_stats(
        admin_id=user_id,
        event_id=str(event_id),
        after_1000_count=cnt,
        after_1000_total_volume=vol_dec,
        ranked_total=ranked_total,
    )
    if not ok or summary is None:
        await update.effective_message.reply_text(
            f"❌ {escape(msg)}", parse_mode=ParseMode.HTML
        )
        return

    per_1000_part = ""
    if summary.get("reward_per_1000") is not None and summary.get("token"):
        tok = str(summary["token"])
        per_fmt = format_reward_estimate(summary["reward_per_1000"])
        cap_part = ""
        if summary.get("cap_per_user") is not None:
            cap_part = t(lang, "spot_cap_suffix", cap=format_decimal(summary["cap_per_user"]), token=tok)
        per_1000_part = f" (~{per_fmt} {tok}{cap_part})"

    note = t(
        lang,
        "admin_after_1000_saved",
        count=f"{summary['after_1000_count']:,}",
        volume=format_usd_amount(summary["after_1000_total_volume"]),
        per_1000_part=escape(per_1000_part),
    )
    await _show_admin_event_actions(update, context, str(event_id), prefix_note=note)


# ------------------------------------------------------------------
# Admin-Only Error Logs UI (Summary + Downloadable .txt + Clear)
# ------------------------------------------------------------------
async def _show_error_logs_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    filter_key: str = "all",
    page: int = 0,
    prefix_note: str | None = None,
) -> None:
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    is_owner = await _is_live_owner(context, user_id)

    summary = await db.get_error_logs_summary()
    entries, total = await db.list_error_logs(
        filter_key=filter_key,
        limit=1,
        offset=0,
    )

    last_crit = (
        escape(format_utc_dhaka(summary["last_critical_at"], lang))
        if summary.get("last_critical_at")
        else "-"
    )
    last_err = (
        escape(format_utc_dhaka(entries[0].get("last_seen_at"), lang))
        if entries
        else "-"
    )
    checker_lines: list[str] = []
    for st in summary.get("checkers") or []:
        cname = escape(str(st.get("checker_name", "")))
        ok_time = (
            format_utc_dhaka(st.get("last_success_at"), lang)
            if st.get("last_success_at")
            else "-"
        )
        status_mark = "❌" if st.get("last_error") else "✅"
        checker_lines.append(f"  {status_mark} <code>{cname}</code>: ok={escape(ok_time)}")
    checkers_block = (
        f"<b>Last Error:</b> {last_err}\n"
        + ("<b>Checkers:</b>\n" + "\n".join(checker_lines) if checker_lines else "")
    )

    header = t(
        lang,
        "err_logs_header",
        filter=escape(filter_key.upper()),
        crit=summary.get("critical_24h", 0),
        err=summary.get("error_24h", 0),
        warn=summary.get("warning_24h", 0),
        info=summary.get("info_24h", 0),
        last_crit=last_crit,
        checkers_block=checkers_block,
        total=total,
    )
    if prefix_note:
        header = f"{prefix_note}\n\n{header}"
    if total == 0:
        header += f"\n\n<i>{escape(t(lang, 'err_logs_empty'))}</i>"

    dl_all_lbl = t(lang, "btn_err_download_txt")
    dl_50_lbl = t(lang, "btn_err_download_last50")
    copy10_lbl = t(lang, "btn_err_copy_last10")
    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")

    rows: list[list[str]] = [
        [dl_all_lbl],
        [dl_50_lbl],
    ]
    bmap: dict[str, dict[str, Any]] = {
        dl_all_lbl: {"action": "adm_err_download_txt", "limit": ERROR_LOGS_TXT_MAX_ENTRIES},
        dl_50_lbl: {"action": "adm_err_download_txt", "limit": 50},
        copy10_lbl: {"action": "adm_err_copy10", "filter": "all"},
        back_lbl: {"action": "adm_menu"},
        panel_lbl: {"action": "adm_menu"},
    }

    action_row = [copy10_lbl]
    if is_owner:
        clr_lbl = t(lang, "btn_err_clear")
        action_row.append(clr_lbl)
        bmap[clr_lbl] = {"action": "adm_err_clear_ask"}
    rows.append(action_row)

    gemini = context.bot_data.get("gemini")
    if gemini is not None and getattr(gemini, "enabled", False) and total > 0:
        exp_lbl = t(lang, "btn_err_explain_bn")
        rows.append([exp_lbl])
        bmap[exp_lbl] = {"action": "adm_err_explain_bn"}

    rows.append([back_lbl, panel_lbl])

    await show_screen(
        update,
        context,
        screen="adm_err_list",
        text=header,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"filter": filter_key, "page": page},
    )


async def _download_error_logs_txt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    limit: int = ERROR_LOGS_TXT_MAX_ENTRIES,
) -> None:
    """Generate a secret-redacted .txt error log report and send as a Telegram document to requester ONLY."""
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)

    cooldown = float(
        context.bot_data.get(
            "error_txt_download_cooldown", ERROR_TXT_DOWNLOAD_COOLDOWN_SECONDS
        )
    )
    last_dl = _ERROR_TXT_LAST_DOWNLOAD.get(user_id, 0.0)
    now_mono = time.monotonic()
    if cooldown > 0 and last_dl > 0 and (now_mono - last_dl) < cooldown:
        rem = max(1, int(cooldown - (now_mono - last_dl) + 0.999))
        await _show_error_logs_list(
            update,
            context,
            prefix_note=t(lang, "err_download_rate_limited", seconds=rem),
        )
        return

    capped_limit = max(1, min(int(limit), ERROR_LOGS_TXT_MAX_ENTRIES))
    summary = await db.get_error_logs_summary()
    entries, total = await db.list_error_logs(
        filter_key="all", limit=capped_limit, offset=0
    )
    if not entries:
        await _show_error_logs_list(
            update, context, prefix_note=t(lang, "err_download_empty")
        )
        return

    redactor = _get_redactor(context)
    filename, content_bytes, included_count, truncated = format_error_logs_txt_report(
        entries,
        summary=summary,
        total_in_db=total,
        max_entries=capped_limit,
        redactor=redactor,
    )
    doc_buf = io.BytesIO(content_bytes)
    doc_buf.name = filename

    await context.bot.send_document(
        chat_id=user_id,
        document=doc_buf,
        filename=filename,
        caption=t(lang, "err_download_caption", count=included_count),
    )
    _ERROR_TXT_LAST_DOWNLOAD[user_id] = now_mono
    await db.log_audit(
        user_id,
        "download_error_logs_txt",
        None,
        {
            "filename": filename,
            "included_count": included_count,
            "limit": capped_limit,
            "truncated": truncated,
        },
    )
    await _show_error_logs_list(
        update,
        context,
        prefix_note=f"📄 Sent <code>{escape(filename)}</code> ({included_count} errors).",
    )


async def _admin_explain_latest_error_bn(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Explain the latest Error Log entry in simple Bengali via guarded Gemini (admin-only)."""
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return
    db = context.bot_data["db"]
    gemini = context.bot_data.get("gemini")
    if gemini is None or not getattr(gemini, "enabled", False):
        await _show_error_logs_list(
            update, context, prefix_note="ℹ️ Gemini AI advisor is OFF."
        )
        return
    entries, _ = await db.list_error_logs(filter_key="all", limit=1, offset=0)
    if not entries:
        await _show_error_logs_list(update, context, prefix_note="ℹ️ No error logs found.")
        return
    latest = entries[0]
    exp = await gemini.explain_error_log_bn(latest, admin_id=user_id)
    if exp is None:
        await _show_error_logs_list(
            update, context, prefix_note="⚠️ AI explanation unavailable right now."
        )
        return
    note = (
        f"🤖 <b>{escape(exp.label_bn)}</b> (<code>{escape(latest['log_id'])}</code>)\n"
        f"<b>সারাংশ:</b> {escape(exp.summary_bn)}\n"
        f"<b>সম্ভাব্য কারণ:</b> {escape(exp.likely_cause_bn)}\n"
        f"<b>করণীয়:</b> {escape(exp.suggested_check_bn)}"
    )
    await _show_error_logs_list(update, context, prefix_note=note)


async def _show_error_log_detail(
    update: Update, context: ContextTypes.DEFAULT_TYPE, log_id: str
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    redactor = _get_redactor(context)
    entry = await db.get_error_log(log_id)
    if not entry:
        await _show_error_logs_list(
            update, context, prefix_note=t(lang, "err_logs_not_found")
        )
        return

    icon = _SEVERITY_ICON.get(entry.get("severity", "ERROR"), "❌")
    occ = int(entry.get("occurrence_count") or 1)
    retries = int(entry.get("retry_count") or 0)
    ev_label = (
        f"{redactor.redact(str(entry.get('event_name') or ''))} ({entry.get('event_id') or '-'})"
        if (entry.get("event_name") or entry.get("event_id"))
        else "-"
    )
    detail = (
        f"{icon} <b>{escape(entry['log_id'])}</b> — <b>{escape(entry['severity'])}</b>\n"
        f"<b>Component:</b> <code>{escape(entry['component'])}</code>\n"
        f"<b>Time:</b> {escape(format_utc_dhaka(entry.get('last_seen_at'), lang))}\n"
        f"<b>Seen:</b> seen {occ} time(s) | <b>Retries:</b> {retries}\n"
        f"<b>Event:</b> {escape(ev_label)}\n"
        f"<b>Error:</b> <code>{escape(redactor.redact(entry['error_type']))}</code>: "
        f"{escape(redactor.redact(entry['error_message']))}\n"
        f"<b>Traceback:</b> <code>{escape(redactor.redact(entry.get('traceback_short') or '-'))}</code>\n"
        f"<b>Bot action:</b> {escape(redactor.redact(entry.get('bot_action') or '-'))}"
    )
    copy_lbl = t(lang, "btn_err_copy_muse")
    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")
    await show_screen(
        update,
        context,
        screen="adm_err_detail",
        text=detail,
        rows=[[copy_lbl], [back_lbl, panel_lbl]],
        button_map={
            copy_lbl: {"action": "adm_err_copy", "log_id": log_id},
            back_lbl: {"action": "adm_err_home"},
            panel_lbl: {"action": "adm_menu"},
        },
        lang=lang,
        state_json={"log_id": log_id},
    )


async def _copy_error_log_for_muse(
    update: Update, context: ContextTypes.DEFAULT_TYPE, log_id: str
) -> None:
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    redactor = _get_redactor(context)
    entry = await db.get_error_log(log_id)
    if not entry:
        await _show_error_logs_list(
            update, context, prefix_note=t(lang, "err_logs_not_found")
        )
        return
    plain = format_copy_for_muse(entry, redactor=redactor)
    await context.bot.send_message(chat_id=user_id, text=plain)


async def _copy_last_10_error_logs(
    update: Update, context: ContextTypes.DEFAULT_TYPE, filter_key: str
) -> None:
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    redactor = _get_redactor(context)
    entries, _ = await db.list_error_logs(filter_key=filter_key, limit=10, offset=0)
    if not entries:
        await context.bot.send_message(chat_id=user_id, text=t(lang, "err_logs_empty"))
        return
    for chunk in format_copy_last_10(entries, redactor=redactor):
        await context.bot.send_message(chat_id=user_id, text=chunk)


async def _error_logs_clear_ask(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_owner(context, user_id):
        await _reply_owner_only(update, context, {"action": "adm_err_home"})
        return
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    token = uuid.uuid4().hex[:12]
    yes_lbl = t(lang, "btn_err_yes_clear")
    no_lbl = t(lang, "btn_no")
    await show_screen(
        update,
        context,
        screen="adm_err_clear_confirm",
        text=t(lang, "err_clear_confirm"),
        rows=[[yes_lbl, no_lbl]],
        button_map={
            yes_lbl: {"action": "adm_err_clear_confirm", "token": token},
            no_lbl: {"action": "adm_err_home"},
        },
        lang=lang,
        state_json={"pending": "clear_error_logs", "token": token},
        ttl_seconds=600,
    )


async def _error_logs_clear_confirm(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    action_obj: dict[str, Any],
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_owner(context, user_id):
        await _reply_owner_only(update, context, {"action": "adm_err_home"})
        return
    state = session.get("state_json") or {}
    if (
        session.get("screen") != "adm_err_clear_confirm"
        or state.get("pending") != "clear_error_logs"
        or state.get("token") != action_obj.get("token")
    ):
        await _show_error_logs_list(update, context)
        return
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    deleted = await db.clear_error_logs(user_id)
    await db.log_audit(user_id, "clear_error_logs", None, {"deleted_count": deleted})
    await _show_error_logs_list(
        update, context, prefix_note=t(lang, "err_cleared_ok", count=deleted)
    )


# ------------------------------------------------------------------
# Manual Event Add — 13-Step Guided Wizard (Reply Keyboard ONLY)
# ------------------------------------------------------------------
def _wiz_nav(
    lang: str, back_step: int | None = None
) -> tuple[list[list[str]], dict[str, dict[str, Any]]]:
    row: list[str] = []
    bmap: dict[str, dict[str, Any]] = {}
    if back_step is not None:
        back_lbl = t(lang, "btn_back")
        row.append(back_lbl)
        bmap[back_lbl] = {"action": "wiz_back", "step": back_step}
    cancel_lbl = t(lang, "btn_cancel")
    row.append(cancel_lbl)
    bmap[cancel_lbl] = {"action": "adm_menu"}
    return [row], bmap


async def _wiz_step_1_category(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    cats = await db.list_categories()
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for c in cats:
        lbl = c["name_bn"] if lang == "bn" else c["name_en"]
        rows.append([lbl])
        bmap[lbl] = {"action": "wiz_cat", "category_id": int(c["id"])}
    cancel_lbl = t(lang, "btn_cancel")
    rows.append([cancel_lbl])
    bmap[cancel_lbl] = {"action": "adm_menu"}
    await show_screen(
        update,
        context,
        screen="wiz_category",
        text=t(lang, "wiz_step_1"),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"wiz": {"quests": []}},
    )


async def _wiz_step_2_subcategory(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    cat_id: int,
    session: dict[str, Any],
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = dict((session.get("state_json") or {}).get("wiz") or {"quests": []})
    wiz["category_id"] = cat_id

    subcats = await db.list_subcategories(cat_id)
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for s in subcats:
        lbl = s["name_bn"] if lang == "bn" else s["name_en"]
        rows.append([lbl])
        bmap[lbl] = {
            "action": "wiz_sub",
            "subcategory_id": int(s["id"]),
            "subcategory_key": s["key"],
        }
    nav_rows, nav_map = _wiz_nav(lang, back_step=1)
    rows.extend(nav_rows)
    bmap.update(nav_map)
    await show_screen(
        update,
        context,
        screen="wiz_subcategory",
        text=t(lang, "wiz_step_2"),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


async def _wiz_step_3_event_type(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    sub_id: int,
    sub_key: str,
    session: dict[str, Any],
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = dict((session.get("state_json") or {}).get("wiz") or {"quests": []})
    wiz["subcategory_id"] = sub_id
    wiz["subcategory_key"] = sub_key

    etypes = SUBCAT_TO_EVENT_TYPES.get(
        sub_key, [("spot_tournament", "Spot Trading Tournament")]
    )
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for et, label in etypes:
        rows.append([label])
        bmap[label] = {"action": "wiz_type", "event_type": et}
    nav_rows, nav_map = _wiz_nav(lang, back_step=2)
    rows.extend(nav_rows)
    bmap.update(nav_map)
    await show_screen(
        update,
        context,
        screen="wiz_event_type",
        text=t(lang, "wiz_step_3"),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


async def _wiz_step_4_title_bn(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_type: str,
    session: dict[str, Any],
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = dict((session.get("state_json") or {}).get("wiz") or {"quests": []})
    wiz["event_type"] = event_type
    nav_rows, nav_map = _wiz_nav(lang, back_step=3)
    await show_screen(
        update,
        context,
        screen="wiz_title_bn",
        text=t(lang, "wiz_step_4"),
        rows=nav_rows,
        button_map=nav_map,
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


async def _wiz_receive_title_bn(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = dict((session.get("state_json") or {}).get("wiz") or {})
    wiz["title_bn"] = sanitize_text(
        update.effective_message.text, max_length=200, allow_newlines=False
    )
    nav_rows, nav_map = _wiz_nav(lang, back_step=4)
    await show_screen(
        update,
        context,
        screen="wiz_title_en",
        text=t(lang, "wiz_step_5"),
        rows=nav_rows,
        button_map=nav_map,
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


async def _wiz_receive_title_en(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = dict((session.get("state_json") or {}).get("wiz") or {})
    wiz["title_en"] = sanitize_text(
        update.effective_message.text, max_length=200, allow_newlines=False
    )
    nav_rows, nav_map = _wiz_nav(lang, back_step=5)
    await show_screen(
        update,
        context,
        screen="wiz_start_at",
        text=t(lang, "wiz_step_6"),
        rows=nav_rows,
        button_map=nav_map,
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


async def _wiz_receive_start_at(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = dict((session.get("state_json") or {}).get("wiz") or {})
    dt = parse_admin_utc_datetime(update.effective_message.text or "")
    if not dt:
        nav_rows, nav_map = _wiz_nav(lang, back_step=5)
        await show_screen(
            update,
            context,
            screen="wiz_start_at",
            text=t(lang, "wiz_bad_date"),
            rows=nav_rows,
            button_map=nav_map,
            lang=lang,
            state_json={"wiz": _serialize_wiz(wiz)},
        )
        return
    wiz["start_at"] = dt
    nav_rows, nav_map = _wiz_nav(lang, back_step=6)
    await show_screen(
        update,
        context,
        screen="wiz_end_at",
        text=t(lang, "wiz_step_7"),
        rows=nav_rows,
        button_map=nav_map,
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


async def _wiz_receive_end_at(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = _deserialize_wiz(dict((session.get("state_json") or {}).get("wiz") or {}))
    dt = parse_admin_utc_datetime(update.effective_message.text or "")
    nav_back6, map_back6 = _wiz_nav(lang, back_step=6)
    if not dt:
        await show_screen(
            update,
            context,
            screen="wiz_end_at",
            text=t(lang, "wiz_bad_date"),
            rows=nav_back6,
            button_map=map_back6,
            lang=lang,
            state_json={"wiz": _serialize_wiz(wiz)},
        )
        return
    if dt <= wiz["start_at"]:
        await show_screen(
            update,
            context,
            screen="wiz_end_at",
            text=t(lang, "wiz_end_before_start"),
            rows=nav_back6,
            button_map=map_back6,
            lang=lang,
            state_json={"wiz": _serialize_wiz(wiz)},
        )
        return
    wiz["end_at"] = dt
    nav_rows, nav_map = _wiz_nav(lang, back_step=7)
    await show_screen(
        update,
        context,
        screen="wiz_prize_pool",
        text=t(lang, "wiz_step_8"),
        rows=nav_rows,
        button_map=nav_map,
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


async def _wiz_receive_prize_pool(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = _deserialize_wiz(dict((session.get("state_json") or {}).get("wiz") or {}))
    raw = sanitize_text(update.effective_message.text, max_length=100, allow_newlines=False)
    amt, tok = parse_money_amount_and_token(raw)
    if amt is None or amt <= 0 or not tok:
        nav_rows, nav_map = _wiz_nav(lang, back_step=7)
        await show_screen(
            update,
            context,
            screen="wiz_prize_pool",
            text=t(lang, "wiz_bad_pool"),
            rows=nav_rows,
            button_map=nav_map,
            lang=lang,
            state_json={"wiz": _serialize_wiz(wiz)},
        )
        return

    wiz["prize_pool_text"] = raw
    wiz["prize_pool_amount"] = amt
    wiz["prize_token"] = tok

    prompt_key = {
        "spot_tournament": "wiz_step_9_spot",
        "alpha_trading": "wiz_step_9_alpha_trading",
        "alpha_points": "wiz_step_9_alpha_points",
        "defi": "wiz_step_9_defi",
        "booster": "wiz_step_9_booster",
    }[wiz["event_type"]]
    nav_rows, nav_map = _wiz_nav(lang, back_step=8)
    await show_screen(
        update,
        context,
        screen="wiz_type_fields",
        text=t(lang, prompt_key),
        rows=nav_rows,
        button_map=nav_map,
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


async def _wiz_receive_type_fields(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = _deserialize_wiz(dict((session.get("state_json") or {}).get("wiz") or {}))
    etype = wiz["event_type"]
    raw = sanitize_text(update.effective_message.text, max_length=2500, allow_newlines=True)
    kv = _parse_kv_lines(raw)

    extra: dict[str, Any] = {}
    rank_table: list[dict[str, Any]] = []
    nav_back8, map_back8 = _wiz_nav(lang, back_step=8)

    if etype == "spot_tournament":
        pairs = [p.strip().upper() for p in kv.get("pairs", "").split(",") if p.strip()]
        min_vol = kv.get("min_volume", "")
        rank_section = raw.split("ranks:", 1)[1] if "ranks:" in raw.lower() else ""
        if not rank_section and "|" in raw:
            rank_section = raw
        rank_table = parse_rank_table_lines(rank_section)
        if not pairs or not min_vol or not rank_table:
            await show_screen(
                update,
                context,
                screen="wiz_type_fields",
                text="Please include pairs, min_volume, and ranks (e.g. <code>1st | 4 BNB</code>).",
                rows=nav_back8,
                button_map=map_back8,
                lang=lang,
                state_json={"wiz": _serialize_wiz(wiz)},
            )
            return
        total_sum, sum_errs = sum_rank_table_rewards(
            rank_table, expected_token=wiz["prize_token"]
        )
        if sum_errs or abs(total_sum - Decimal(str(wiz["prize_pool_amount"]))) > Decimal("0.01"):
            await show_screen(
                update,
                context,
                screen="wiz_type_fields",
                text=t(
                    lang,
                    "admin_rank_sum_error",
                    actual=f"{total_sum} {wiz['prize_token']}",
                    expected=wiz["prize_pool_text"],
                ),
                rows=nav_back8,
                button_map=map_back8,
                lang=lang,
                state_json={"wiz": _serialize_wiz(wiz)},
            )
            return
        extra = {"variant": "individual", "pairs": pairs, "min_volume": min_vol}
    elif etype == "alpha_trading":
        eb_list = []
        for part in kv.get("early_bird", "").split(","):
            if ":" in part:
                d, m = part.split(":", 1)
                eb_list.append({"day": d.strip(), "multiplier": m.strip()})
        extra = {
            "token": kv.get("token", wiz["prize_token"]),
            "rounds": kv.get("rounds", "2"),
            "pool_per_round": kv.get("pool_per_round", wiz["prize_pool_text"]),
            "per_winner": kv.get("per_winner", ""),
            "winners_count": kv.get("winners_count", "Top 2,000"),
            "early_bird_multipliers": eb_list,
        }
    elif etype == "alpha_points":
        extra = {
            "token": kv.get("token", wiz["prize_token"]),
            "event_kind": kv.get("event_kind", "Airdrop"),
            "threshold": kv.get("threshold", ""),
            "cost_points": kv.get("cost_points", "15"),
            "allocation": kv.get("allocation", wiz["prize_pool_text"]),
            "confirm_window": "24 hours",
            "threshold_drop_rule": kv.get("drop_rule", ""),
        }
    elif etype == "defi":
        extra = {
            "vault_name": kv.get("vault_name", wiz["title_en"]),
            "protocol": kv.get("protocol", "Binance Wallet DeFi"),
            "deposit_token": kv.get("deposit_token", ""),
            "min_deposit": kv.get("min_deposit", ""),
            "apy": kv.get("apy", ""),
            "lock_period": kv.get("lock_period", ""),
            "redemption_rules": kv.get("redemption", ""),
        }
    elif etype == "booster":
        extra = {
            "project": kv.get("project", wiz["title_en"]),
            "token": kv.get("token", wiz["prize_token"]),
            "alpha_threshold": kv.get("threshold", ""),
            "vesting": kv.get("vesting", ""),
            "quests": [],
        }
        wiz["extra"] = extra
        wiz["rank_table"] = []
        wiz["quests"] = []
        done_lbl = "✅ Done adding quests"
        rows = [[done_lbl]] + nav_back8
        bmap = {done_lbl: {"action": "wiz_done_quests"}, **map_back8}
        await show_screen(
            update,
            context,
            screen="wiz_booster_quests",
            text=t(lang, "wiz_step_9_booster_quests"),
            rows=rows,
            button_map=bmap,
            lang=lang,
            state_json={"wiz": _serialize_wiz(wiz)},
        )
        return

    wiz["extra"] = extra
    wiz["rank_table"] = rank_table
    nav_rows, nav_map = _wiz_nav(lang, back_step=9)
    await show_screen(
        update,
        context,
        screen="wiz_how_bn",
        text=t(lang, "wiz_step_10"),
        rows=nav_rows,
        button_map=nav_map,
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


async def _wiz_receive_booster_quest(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = _deserialize_wiz(dict((session.get("state_json") or {}).get("wiz") or {}))
    text = sanitize_text(update.effective_message.text, max_length=300, allow_newlines=False)
    wiz.setdefault("quests", []).append(
        {"action": text, "verification": "Verified in Binance Wallet"}
    )
    done_lbl = "✅ Done adding quests"
    nav_rows, nav_map = _wiz_nav(lang, back_step=9)
    await show_screen(
        update,
        context,
        screen="wiz_booster_quests",
        text=f"✅ Quest #{len(wiz['quests'])} added. Send another quest, tap <b>{done_lbl}</b>, or send /done.",
        rows=[[done_lbl]] + nav_rows,
        button_map={done_lbl: {"action": "wiz_done_quests"}, **nav_map},
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


async def _wiz_finish_booster_quests(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = _deserialize_wiz(dict((session.get("state_json") or {}).get("wiz") or {}))
    quests = wiz.get("quests") or []
    if not quests:
        done_lbl = "✅ Done adding quests"
        nav_rows, nav_map = _wiz_nav(lang, back_step=9)
        await show_screen(
            update,
            context,
            screen="wiz_booster_quests",
            text=t(lang, "wiz_need_quest"),
            rows=[[done_lbl]] + nav_rows,
            button_map={done_lbl: {"action": "wiz_done_quests"}, **nav_map},
            lang=lang,
            state_json={"wiz": _serialize_wiz(wiz)},
        )
        return
    wiz["extra"]["quests"] = quests
    nav_rows, nav_map = _wiz_nav(lang, back_step=9)
    await show_screen(
        update,
        context,
        screen="wiz_how_bn",
        text=t(lang, "wiz_step_10"),
        rows=nav_rows,
        button_map=nav_map,
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


async def _wiz_receive_how_bn(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = dict((session.get("state_json") or {}).get("wiz") or {})
    wiz["how_bn"] = sanitize_text(
        update.effective_message.text, max_length=2000, allow_newlines=True
    )
    nav_rows, nav_map = _wiz_nav(lang, back_step=10)
    await show_screen(
        update,
        context,
        screen="wiz_how_en",
        text=t(lang, "wiz_step_11"),
        rows=nav_rows,
        button_map=nav_map,
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


async def _wiz_receive_how_en(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = dict((session.get("state_json") or {}).get("wiz") or {})
    wiz["how_en"] = sanitize_text(
        update.effective_message.text, max_length=2000, allow_newlines=True
    )
    nav_rows, nav_map = _wiz_nav(lang, back_step=11)
    await show_screen(
        update,
        context,
        screen="wiz_official_url",
        text=t(lang, "wiz_step_12"),
        rows=nav_rows,
        button_map=nav_map,
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


def _build_candidate_from_wiz(wiz: dict[str, Any]) -> EventCandidate:
    wiz = _deserialize_wiz(wiz)
    source_id = wiz.setdefault("source_event_id", f"manual-{uuid.uuid4().hex[:12]}")
    detail_en = {
        "title": wiz["title_en"],
        "short_title": wiz["title_en"][:28],
        "how_to_join": wiz["how_en"],
        "reward_text": wiz["prize_pool_text"],
        "rank_table_json": wiz.get("rank_table") or [],
        "extra_json": dict(wiz.get("extra") or {}),
    }
    detail_bn = {
        "title": wiz["title_bn"],
        "short_title": wiz["title_bn"][:28],
        "how_to_join": wiz["how_bn"],
        "reward_text": wiz["prize_pool_text"],
        "rank_table_json": wiz.get("rank_table") or [],
        "extra_json": dict(wiz.get("extra") or {}),
    }
    return EventCandidate(
        source="manual",
        source_event_id=source_id,
        event_type=wiz["event_type"],
        start_at=wiz["start_at"],
        end_at=wiz["end_at"],
        prize_pool_text=wiz["prize_pool_text"],
        prize_pool_amount=wiz["prize_pool_amount"],
        prize_token=wiz["prize_token"],
        official_url=wiz["official_url"],
        detail_en=detail_en,
        detail_bn=detail_bn,
        is_manual=True,
    )


async def _wiz_receive_official_url(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = dict((session.get("state_json") or {}).get("wiz") or {})
    url = sanitize_text(update.effective_message.text, max_length=1024, allow_newlines=False)
    if not is_official_binance_url(url):
        nav_rows, nav_map = _wiz_nav(lang, back_step=11)
        await show_screen(
            update,
            context,
            screen="wiz_official_url",
            text=t(lang, "wiz_bad_url"),
            rows=nav_rows,
            button_map=nav_map,
            lang=lang,
            state_json={"wiz": _serialize_wiz(wiz)},
        )
        return
    wiz["official_url"] = url
    updated_session = {**session, "state_json": {"wiz": _serialize_wiz(wiz)}}
    await _wiz_step_13_preview(update, context, updated_session, preview_lang="bn")


async def _wiz_step_13_preview(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    preview_lang: str = "bn",
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = _deserialize_wiz(dict((session.get("state_json") or {}).get("wiz") or {}))
    cand = _build_candidate_from_wiz(wiz)
    now = datetime.now(timezone.utc)
    fake_ev = {
        "event_type": cand.event_type,
        "status": "running" if cand.start_at <= now < cand.end_at else "upcoming",
        "start_at": cand.start_at,
        "end_at": cand.end_at,
        "prize_pool_text": cand.prize_pool_text,
        "prize_token": cand.prize_token,
        "official_url": cand.official_url,
        "updated_at": now,
    }
    det = cand.detail_bn if preview_lang == "bn" else cand.detail_en
    preview_text = render_event_detail(fake_ev, det, preview_lang)

    token = uuid.uuid4().hex[:12]
    switch_lbl = (
        t(lang, "wiz_btn_preview_en")
        if preview_lang == "bn"
        else t(lang, "wiz_btn_preview_bn")
    )
    yes_lbl = t(lang, "btn_publish")
    no_lbl = t(lang, "btn_no")
    edit_lbl = t(lang, "btn_edit_step")

    rows = [
        [switch_lbl],
        [yes_lbl, no_lbl],
        [edit_lbl],
    ]
    bmap = {
        switch_lbl: {"action": "wiz_prev", "lang": "en" if preview_lang == "bn" else "bn"},
        yes_lbl: {"action": "wiz_publish", "token": token},
        no_lbl: {"action": "adm_menu"},
        edit_lbl: {"action": "wiz_back", "step": 4},
    }
    full = t(
        lang,
        "wiz_step_13_preview",
        lang_label="বাংলা" if preview_lang == "bn" else "English",
        preview=preview_text,
    )
    await show_screen(
        update,
        context,
        screen="wiz_preview",
        text=full,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={
            "pending": "wiz_publish",
            "token": token,
            "wiz": _serialize_wiz(wiz),
        },
        ttl_seconds=600,
    )


async def _wiz_publish(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    action_obj: dict[str, Any],
) -> None:
    state = session.get("state_json") or {}
    if (
        session.get("screen") != "wiz_preview"
        or state.get("pending") != "wiz_publish"
        or state.get("token") != action_obj.get("token")
    ):
        await show_admin_menu(update, context)
        return

    db = context.bot_data["db"]
    event_service = context.bot_data["event_service"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    wiz = _deserialize_wiz(dict(state.get("wiz") or {}))
    cand = _build_candidate_from_wiz(wiz)

    val = validate_event_candidate(cand)
    if not val.ok:
        nav_rows, nav_map = _wiz_nav(lang, back_step=4)
        await show_screen(
            update,
            context,
            screen="wiz_preview",
            text=t(lang, "wiz_validation_failed", errors=escape("\n• ".join(val.errors))),
            rows=nav_rows,
            button_map=nav_map,
            lang=lang,
            state_json={"wiz": _serialize_wiz(wiz)},
        )
        return

    event_row, action = await event_service.ingest_candidate(cand, notify=True)
    if event_row:
        await db.log_audit(
            user_id,
            "manual_add_event",
            str(event_row["id"]),
            {"action": action, "title_en": wiz["title_en"]},
        )
    await show_admin_menu(update, context, prefix_note=t(lang, "wiz_published"))


async def _wiz_go_to_step(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    step: int,
    session: dict[str, Any],
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    wiz = dict((session.get("state_json") or {}).get("wiz") or {"quests": []})

    if step == 1:
        await _wiz_step_1_category(update, context)
        return
    if step == 2 and wiz.get("category_id"):
        await _wiz_step_2_subcategory(update, context, int(wiz["category_id"]), session)
        return
    if step == 3 and wiz.get("subcategory_id") and wiz.get("subcategory_key"):
        await _wiz_step_3_event_type(
            update, context, int(wiz["subcategory_id"]), str(wiz["subcategory_key"]), session
        )
        return

    step_meta = {
        4: ("wiz_title_bn", t(lang, "wiz_step_4"), 3),
        5: ("wiz_title_en", t(lang, "wiz_step_5"), 4),
        6: ("wiz_start_at", t(lang, "wiz_step_6"), 5),
        7: ("wiz_end_at", t(lang, "wiz_step_7"), 6),
        8: ("wiz_prize_pool", t(lang, "wiz_step_8"), 7),
        9: (
            "wiz_type_fields",
            t(
                lang,
                {
                    "spot_tournament": "wiz_step_9_spot",
                    "alpha_trading": "wiz_step_9_alpha_trading",
                    "alpha_points": "wiz_step_9_alpha_points",
                    "defi": "wiz_step_9_defi",
                    "booster": "wiz_step_9_booster",
                }.get(wiz.get("event_type", "spot_tournament"), "wiz_step_9_spot"),
            ),
            8,
        ),
        10: ("wiz_how_bn", t(lang, "wiz_step_10"), 9),
        11: ("wiz_how_en", t(lang, "wiz_step_11"), 10),
    }
    screen, prompt, prev_step = step_meta.get(step, ("wiz_title_bn", t(lang, "wiz_step_4"), 3))
    nav_rows, nav_map = _wiz_nav(lang, back_step=prev_step)
    await show_screen(
        update,
        context,
        screen=screen,
        text=prompt,
        rows=nav_rows,
        button_map=nav_map,
        lang=lang,
        state_json={"wiz": _serialize_wiz(wiz)},
    )


def register_admin_handlers(app: Application) -> None:
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("done", done_command))
