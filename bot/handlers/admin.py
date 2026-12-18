"""Admin panel, Owner Full Scan, Error Logs, Manage Admins, Edit+Lock, and 13-step Wizard (Reply Keyboard ONLY)."""

from __future__ import annotations

import asyncio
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

from bot.checkers.leaderboard import (
    EventIdProbeResult,
    extract_proportional_tier,
    extract_resource_id_from_event,
    validate_event_id_format,
)
from bot.formatting import (
    escape,
    format_decimal,
    format_dhaka_time_short,
    format_official_hyperlink,
    format_per_1000_reward_text,
    format_reward_estimate,
    format_short_date,
    format_usd_amount,
    format_usd_value,
    format_utc_dhaka,
    render_event_detail,
)
from bot.handlers.start import enforce_rate_limit, get_cached_user, show_main_menu
from bot.i18n import normalize_lang, t, to_bn_digits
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
    REVIEW_SECTOR_SPECS,
    classify_review_sector,
    compute_status_from_dates,
    format_review_reason,
    is_event_already_ended,
    is_official_binance_url,
    parse_money_amount_and_token,
    review_sector_display,
    sum_rank_table_rewards,
    validate_event_candidate,
)
from bot.services.gemini import format_gemini_failure_message
from bot.services.scanner import format_scan_progress, format_scan_summary
from bot.services.prices import format_price_source_label
from bot.ui import (
    build_reply_keyboard,
    load_user_session,
    make_unique_button_labels,
    mark_protected_notification_message,
    send_transient_screen,
    show_screen,
)

logger = logging.getLogger(__name__)

ERROR_LOGS_PER_PAGE = 10
ADMIN_EVENTS_PER_PAGE = 10
EVENT_ID_EVENTS_PER_PAGE = 8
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
    "pre_tge": [("pre_tge", "Pre-TGE")],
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
        ("join_guide", "Join Guide (BN/EN)"),
        ("official_url", "Official Link"),
    ],
    "alpha_trading": [
        ("title", "Title"),
        ("short_title", "Short Title"),
        ("start_at", "Start Date (UTC)"),
        ("end_at", "End Date (UTC)"),
        ("prize_pool", "Prize Pool"),
        ("rounds", "Rounds"),
        ("pool_per_round", "Pool per Round"),
        ("per_winner", "Per Winner"),
        ("how_to_join", "How to Join"),
        ("join_guide", "Join Guide (BN/EN)"),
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
        ("join_guide", "Join Guide (BN/EN)"),
        ("official_url", "Official Link"),
    ],
    "defi": [
        ("title", "Title"),
        ("short_title", "Short Title"),
        ("start_at", "Start Date (UTC)"),
        ("end_at", "End Date (UTC)"),
        ("prize_pool", "Reward Pool"),
        ("deposit_token", "Deposit Token"),
        ("apy", "APY"),
        ("min_deposit", "Minimum Deposit"),
        ("lock_period", "Hold / Lock Period"),
        ("redemption_rules", "Redemption Rules"),
        ("how_to_join", "How to Subscribe"),
        ("join_guide", "Join Guide (BN/EN)"),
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
        ("join_guide", "Join Guide (BN/EN)"),
        ("official_url", "Official Link"),
    ],
    "pre_tge": [
        ("title", "Title"),
        ("short_title", "Short Title"),
        ("start_at", "Start Date (UTC)"),
        ("end_at", "End Date (UTC)"),
        ("prize_pool", "Total Allocation / Pool"),
        ("alpha_threshold", "Alpha Points Threshold"),
        ("tge_date", "TGE Date"),
        ("unlock_date", "Unlock Date"),
        ("how_to_join", "How to Join"),
        ("join_guide", "Join Guide (BN/EN)"),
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


async def _get_admin_lang(
    db: Any, user_id: int, cache: Any | None = None
) -> str:
    if cache is not None:
        hit, cached_u = cache.get_user(user_id)
        if hit and cached_u is not None:
            return normalize_lang(cached_u.get("language") or "en")
    user = await db.get_user(user_id)
    if cache is not None and user is not None:
        cache.set_user(user_id, user)
    return normalize_lang(user.get("language") if user else "en")


async def _is_live_owner(
    context: ContextTypes.DEFAULT_TYPE, user_id: int, *, update: Update | None = None
) -> bool:
    """Server-side owner check: env OWNER_TELEGRAM_ID is authoritative, checked first as int."""
    return (await resolve_user_role(context, user_id, update=update)) == "owner"


async def _is_live_admin(
    context: ContextTypes.DEFAULT_TYPE, user_id: int, *, update: Update | None = None
) -> bool:
    """Server-side admin/owner check: NEVER cached cross-request; owner env ID checked before DB admins."""
    return (await resolve_user_role(context, user_id, update=update)) in ("owner", "admin")


def _invalidate_event_cache(
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    subcategory_id: int | None = None,
) -> None:
    cache = context.bot_data.get("cache")
    if cache is not None:
        cache.invalidate_event(str(event_id), subcategory_id)
    try:
        from bot.services.advisor_analytics import invalidate_advisor_snapshot_cache

        invalidate_advisor_snapshot_cache()
    except Exception:  # noqa: BLE001
        pass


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
    if not update.effective_user or not update.effective_message:
        return
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    error_log = context.bot_data.get("error_log")
    user_id = update.effective_user.id
    role = await resolve_user_role(context, user_id, update=update)
    if role not in ("owner", "admin"):
        # Never reveal that an admin panel exists to public users
        await show_main_menu(update, context)
        return

    try:
        is_owner = role == "owner"
        lang = await _get_admin_lang(db, user_id)
        if cache is not None:
            cache.invalidate_user(user_id)
        counts, (missing_evid, _) = await asyncio.gather(
            db.count_events_by_state(),
            _split_spot_events_by_event_id(db, lang),
        )
        evid_lbl = _event_id_home_button_label(lang, len(missing_evid))

        all_ev_lbl = t(lang, "btn_admin_all_events")
        rev_lbl = t(lang, "btn_admin_needs_review", count=counts["review_events"])
        add_lbl = t(lang, "btn_admin_manual_add")
        err_lbl = t(lang, "btn_admin_error_logs")
        cat_vis_lbl = t(lang, "btn_admin_cat_visibility")
        feat_ctrl_lbl = t(lang, "btn_admin_feature_control")
        src_health_lbl = t(lang, "btn_admin_source_health")
        curated_lbl = t(lang, "btn_admin_curated_details")
        advisor_lbl = "🤖 BME Advisor"
        stats_lbl = t(lang, "btn_admin_stats")
        lang_lbl = t(lang, "btn_panel_lang")

        rows: list[list[str]] = [
            [evid_lbl],
            [all_ev_lbl, rev_lbl],
            [add_lbl, err_lbl],
            [cat_vis_lbl, feat_ctrl_lbl],
            [src_health_lbl, curated_lbl],
            [advisor_lbl],
        ]
        bmap: dict[str, dict[str, Any]] = {
            evid_lbl: {"action": "adm_evid_list", "page": 0},
            all_ev_lbl: {"action": "adm_events"},
            rev_lbl: {"action": "adm_rev_cats"},
            add_lbl: {"action": "wiz_start"},
            err_lbl: {"action": "adm_err_home"},
            cat_vis_lbl: {"action": "adm_cat_vis"},
            feat_ctrl_lbl: {"action": "adm_feat_list"},
            src_health_lbl: {"action": "adm_source_health"},
            curated_lbl: {"action": "adm_curated_menu"},
            advisor_lbl: {"action": "adm_advisor_home"},
            stats_lbl: {"action": "adm_stats"},
            lang_lbl: {"action": "adm_lang"},
        }

        if is_owner:
            scan_lbl = t(lang, "btn_owner_scan_all")
            mng_lbl = t(lang, "btn_admin_manage_admins")
            kill_lbl = t(lang, "btn_admin_kill_switches")
            rows.append([scan_lbl, kill_lbl])
            rows.append([mng_lbl])
            bmap[scan_lbl] = {"action": "adm_scan_all"}
            bmap[kill_lbl] = {"action": "adm_kill_switches"}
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
    if not update.effective_user or not update.effective_message:
        return
    if not await enforce_rate_limit(update, context):
        return
    await show_admin_menu(update, context)


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.effective_message:
        return
    if not await enforce_rate_limit(update, context):
        return
    user_id = update.effective_user.id
    if await _is_live_admin(context, user_id, update=update):
        db = context.bot_data["db"]
        lang = await _get_admin_lang(db, user_id, cache=context.bot_data.get("cache"))
        await show_admin_menu(update, context, prefix_note=t(lang, "wiz_cancelled"))
    else:
        await show_main_menu(update, context)


async def done_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.effective_message:
        return
    if not await enforce_rate_limit(update, context):
        return
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id, update=update):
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
    if not await _is_live_admin(context, user_id, update=update):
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

    if act in ("adm_menu", "adm_home"):
        await show_admin_menu(update, context)
    elif act in (
        "adm_source_health",
        "adm_kill_switches",
        "adm_kill_toggle",
        "adm_curated_menu",
        "adm_curated_list",
        "adm_curated_item",
        "adm_curated_toggle_pub",
        "adm_curated_add_start",
    ):
        from bot.handlers import tools_alerts_details as tad_handlers

        await tad_handlers.handle_admin_tad_action(update, context, session, action_obj)
    elif act == "adm_stats":
        await _show_admin_stats(update, context)
    elif act == "adm_cat_vis":
        await _show_admin_category_visibility(update, context)
    elif act == "adm_cat_toggle":
        await _admin_toggle_category_visibility(
            update, context, int(action_obj["category_id"])
        )
    elif act == "adm_feat_list":
        await _show_admin_feature_control(update, context)
    elif act == "adm_feat_ask":
        await _show_admin_feature_confirm(
            update,
            context,
            feature_key=str(action_obj["feature"]),
            target_free=bool(action_obj["target_free"]),
        )
    elif act == "adm_feat_apply":
        await _apply_admin_feature_toggle(
            update,
            context,
            feature_key=str(action_obj["feature"]),
            target_free=bool(action_obj["target_free"]),
        )
    elif act == "adm_events":
        await _show_admin_events_filter(update, context)
    elif act == "adm_rev_cats":
        await _show_pending_review_categories(update, context)
    elif act == "adm_rev_cat":
        await _show_pending_review_category_events(
            update,
            context,
            category_key=str(action_obj.get("category_key") or "binance_internal"),
            page=int(action_obj.get("page", 0)),
        )
    elif act == "adm_rev_card":
        await _show_pending_review_card(
            update,
            context,
            event_id=str(action_obj["event_id"]),
            category_key=action_obj.get("category_key"),
        )
    elif act == "adm_rev_complete":
        await _show_review_complete_screen(
            update,
            context,
            event_id=str(action_obj["event_id"]),
            category_key=action_obj.get("category_key"),
        )
    elif act == "adm_rev_publish":
        await _admin_publish_from_review(
            update,
            context,
            event_id=str(action_obj["event_id"]),
            category_key=action_obj.get("category_key"),
        )
    elif act == "adm_rev_hide":
        await _admin_hide_from_review(
            update,
            context,
            event_id=str(action_obj["event_id"]),
            category_key=action_obj.get("category_key"),
        )
    elif act == "adm_rev_del_ask":
        await _admin_delete_ask(
            update,
            context,
            str(action_obj["event_id"]),
            return_to="rev_cat",
            category_key=action_obj.get("category_key"),
        )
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
    elif act == "adm_retranslate_bn":
        await _admin_retranslate_bn(update, context, str(action_obj["event_id"]))
    elif act == "adm_guide_view":
        await _show_admin_join_guide_view(update, context, str(action_obj["event_id"]))
    elif act == "adm_preview_card":
        await _show_admin_preview_card(
            update,
            context,
            str(action_obj["event_id"]),
            preview_lang=str(action_obj.get("lang") or ""),
        )
    elif act == "adm_guide_regen":
        await _admin_regenerate_join_guide(update, context, str(action_obj["event_id"]))
    elif act == "adm_after1000_ask":
        await _admin_after_1000_prompt(update, context, str(action_obj["event_id"]))
    elif act == "adm_scan_all":
        await _owner_scan_all(update, context)
    elif act == "adm_scan_cancel":
        await _owner_scan_cancel(update, context)
    # Event ID Setup (Owner Panel home + Edit Details shared flow)
    elif act == "adm_evid_list":
        await _show_event_id_setup_list(
            update, context, page=int(action_obj.get("page", 0))
        )
    elif act == "adm_evid_open":
        await _show_event_id_entry(
            update,
            context,
            str(action_obj["event_id"]),
            return_to=str(action_obj.get("return_to", "list")),
        )
    elif act == "adm_evid_guide":
        await _show_event_id_guide(
            update,
            context,
            str(action_obj["event_id"]),
            return_to=str(action_obj.get("return_to", "list")),
        )
    elif act == "adm_evid_retry_probe":
        await _event_id_retry_probe(update, context, session, action_obj)
    elif act == "adm_evid_confirm":
        await _event_id_confirm_save(
            update, context, session, action_obj, verified=True
        )
    elif act == "adm_evid_save_unverified":
        await _event_id_confirm_save(
            update, context, session, action_obj, verified=False
        )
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
        await _edit_pick_field_screen(
            update,
            context,
            str(action_obj["event_id"]),
            return_to=str(action_obj.get("return_to") or "ev"),
            category_key=action_obj.get("category_key"),
        )
    elif act == "adm_edit_field":
        await _edit_after_field_picked(
            update,
            context,
            str(action_obj["event_id"]),
            str(action_obj["field"]),
            return_to=str(action_obj.get("return_to") or "ev"),
            category_key=action_obj.get("category_key"),
        )
    elif act == "adm_edit_lang":
        await _edit_prompt_value(
            update,
            context,
            str(action_obj["event_id"]),
            str(action_obj["field"]),
            str(action_obj["lang"]),
            return_to=str(action_obj.get("return_to") or "ev"),
            category_key=action_obj.get("category_key"),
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
    elif act == "wiz_ended_confirm":
        await _wiz_confirm_ended(update, context, session, action_obj)
    elif act == "wiz_ended_cancel":
        db = context.bot_data["db"]
        lang = await _get_admin_lang(
            db, update.effective_user.id, cache=context.bot_data.get("cache")
        )
        await show_admin_menu(update, context, prefix_note=t(lang, "wiz_cancelled"))
    elif act == "wiz_done_quests":
        await _wiz_finish_booster_quests(update, context, session)
    elif act == "adm_advisor_home":
        await _show_admin_advisor_panel(update, context)
    elif act == "adm_advisor_toggle":
        await _admin_advisor_toggle_enabled(update, context)
    elif act == "adm_advisor_limit_ask":
        await _admin_advisor_limit_ask(update, context, str(action_obj.get("tier") or "free"))
    elif act == "adm_advisor_reset_trending":
        await _admin_advisor_reset_trending(update, context)
    elif act == "adm_advisor_pins":
        await _admin_advisor_pins_screen(update, context)
    elif act == "adm_advisor_pin_toggle":
        await _admin_advisor_pin_toggle(
            update, context, str(action_obj.get("qt") or ""), str(action_obj.get("mode") or "pin")
        )
    else:
        await show_admin_menu(update, context)


async def handle_admin_text_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
) -> None:
    """Handle free-text input ONLY on explicit admin input screens (always re-checks DB auth)."""
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id, update=update):
        await show_main_menu(update, context)
        return

    screen = session.get("screen")
    try:
        if screen == "adm_add_admin_target":
            await _add_admin_receive_target(update, context)
        elif screen == "adm_edit_value":
            await _edit_receive_value(update, context, session)
        elif screen == "adm_after1000_input":
            await _admin_after_1000_receive(update, context, session)
        elif screen == "adm_evid_input":
            await _event_id_receive_input(update, context, session)
        elif screen == "adm_curated_add_input":
            from bot.handlers import tools_alerts_details as tad_handlers

            await tad_handlers.handle_admin_curated_text_input(update, context, session)
        elif screen == "adm_advisor_limit_input":
            await _admin_advisor_limit_receive(update, context, session)
        elif screen == "wiz_title_bn":
            await _wiz_receive_title_bn(update, context, session)
        elif screen == "wiz_title_en":
            await _wiz_receive_title_en(update, context, session)
        elif screen == "wiz_start_at":
            await _wiz_receive_start_at(update, context, session)
        elif screen == "wiz_end_at":
            await _wiz_receive_end_at(update, context, session)
        elif screen == "wiz_confirm_ended":
            # Rule 8: default is Cancel on any non-confirm input
            db = context.bot_data["db"]
            lang = await _get_admin_lang(db, user_id, cache=context.bot_data.get("cache"))
            await show_admin_menu(update, context, prefix_note=t(lang, "wiz_cancelled"))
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
    except Exception as exc:  # noqa: BLE001
        logger.exception("Admin text input on screen=%s failed: %s", screen, type(exc).__name__)
        error_log = context.bot_data.get("error_log")
        if error_log is not None:
            await error_log.log(
                severity="ERROR",
                component="admin",
                error_type=type(exc).__name__,
                message=f"Admin text input on screen '{screen}' failed: {exc}",
                exc=exc,
                bot_action="returned admin to panel with error notice",
            )
        await show_admin_menu(
            update,
            context,
            prefix_note="⚠️ Input failed (logged in Error Logs). Please try again.",
        )


# ------------------------------------------------------------------
# Category Visibility Controls (Owner + Appointed Admins, Public-Only Effect)
# ------------------------------------------------------------------
_CAT_VIS_ICONS: dict[str, str] = {
    "binance_internal": "🏦",
    "binance_web3": "🌐",
    "binance_alpha": "🔺",
}


def format_category_visibility_button(cat: dict[str, Any], lang: str) -> str:
    """Format an independent category visibility toggle button label in BN or EN."""
    icon = _CAT_VIS_ICONS.get(str(cat.get("key") or ""), "📂")
    cat_name = str(cat.get("name_en") or cat.get("name_bn") or cat.get("key") or "")
    is_visible = bool(cat.get("is_visible", True))
    state_lbl = t(
        lang,
        "cat_vis_state_showing" if is_visible else "cat_vis_state_hidden",
    )
    return f"{icon} {cat_name} — {state_lbl}"


async def _show_admin_category_visibility(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    prefix_note: str | None = None,
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    cats = await db.list_categories()

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for cat in cats:
        btn_lbl = format_category_visibility_button(cat, lang)
        rows.append([btn_lbl])
        bmap[btn_lbl] = {
            "action": "adm_cat_toggle",
            "category_id": int(cat["id"]),
        }

    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")
    rows.append([back_lbl, panel_lbl])
    bmap[back_lbl] = {"action": "adm_menu"}
    bmap[panel_lbl] = {"action": "adm_menu"}

    text = t(lang, "admin_cat_vis_header")
    if prefix_note:
        text = f"{prefix_note}\n\n{text}"

    await show_screen(
        update,
        context,
        screen="adm_cat_visibility",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def _admin_toggle_category_visibility(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    category_id: int,
) -> None:
    user_id = update.effective_user.id
    role = await resolve_user_role(context, user_id)
    if role not in ("owner", "admin"):
        await show_main_menu(update, context)
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    cat = await db.get_category(int(category_id))
    if not cat:
        await _show_admin_category_visibility(update, context)
        return

    old_visible = bool(cat.get("is_visible", True))
    new_visible = not old_visible
    updated = await db.set_category_visibility(int(cat["id"]), new_visible)
    if updated is None:
        await _show_admin_category_visibility(update, context)
        return

    cache = context.bot_data.get("cache")
    if cache is not None:
        if hasattr(cache, "invalidate_category_visibility"):
            cache.invalidate_category_visibility()
        else:
            cache.invalidate_categories()
    try:
        from bot.services.advisor_analytics import invalidate_advisor_snapshot_cache

        invalidate_advisor_snapshot_cache()
    except Exception:  # noqa: BLE001
        pass

    changed_at = datetime.now(timezone.utc)
    await db.log_audit(
        user_id,
        "category_visibility_change",
        None,
        {
            "admin_id": user_id,
            "admin_role": role,
            "admin_username": getattr(update.effective_user, "username", None),
            "category_id": int(cat["id"]),
            "category_key": str(cat.get("key") or ""),
            "category_name_en": str(cat.get("name_en") or ""),
            "old_visible": old_visible,
            "new_visible": new_visible,
            "new_state": "showing" if new_visible else "hidden",
            "changed_at_utc": changed_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    )

    display_name = (
        f"{cat.get('name_bn')} ({cat.get('name_en')})"
        if lang == "bn" and cat.get("name_bn") and cat.get("name_en")
        else str(cat.get("name_en") or cat.get("name_bn") or cat.get("key") or "")
    )
    confirm_key = (
        "admin_cat_vis_shown_confirm" if new_visible else "admin_cat_vis_hidden_confirm"
    )
    confirm_msg = t(lang, confirm_key, category=escape(display_name))
    await _show_admin_category_visibility(update, context, prefix_note=confirm_msg)


# ------------------------------------------------------------------
# Stats & Events Management
# ------------------------------------------------------------------
async def _show_admin_stats(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    lang = await _get_admin_lang(db, update.effective_user.id, cache=cache)

    exp_svc = context.bot_data.get("explanation_service")
    trans_svc = context.bot_data.get("translation_service")
    need_active_rows = (
        (exp_svc is not None and hasattr(exp_svc, "count_pending_explanations"))
        or (trans_svc is not None and hasattr(trans_svc, "count_missing_bn"))
    )

    async def _load_active_rows() -> list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]] | None:
        if not need_active_rows:
            return None
        if hasattr(db, "list_published_non_ended_events_with_both_details"):
            return await db.list_published_non_ended_events_with_both_details()
        return None

    async def _load_rl_stats() -> dict[str, int]:
        if not hasattr(db, "get_rate_penalty_stats"):
            return {}
        try:
            return await db.get_rate_penalty_stats()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Admin Stats rate-penalty DB query failed: %s", type(exc).__name__)
            return {}

    ustats, estats, last_check, (missing_evid, configured_evid), shared_active_rows, rl_db = await asyncio.gather(
        db.get_user_stats(),
        db.count_events_by_state(),
        db.get_last_check_time(),
        _split_spot_events_by_event_id(db, lang),
        _load_active_rows(),
        _load_rl_stats(),
    )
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
    if lang == "bn":
        text += (
            f"\n🆔 স্পট ইভেন্ট আইডি: <b>{len(configured_evid)}</b>টি সেট | "
            f"<b>{len(missing_evid)}</b>টি বাকি (প্রোব করা হয় না)"
        )
    else:
        text += (
            f"\n🆔 Spot Event IDs: <b>{len(configured_evid)}</b> set | "
            f"<b>{len(missing_evid)}</b> missing (not probed)"
        )
    checkers_map = context.bot_data.get("checkers") or {}
    lb_chk = checkers_map.get("leaderboard")
    settings_obj = context.bot_data.get("settings")
    eff_probe_s = (
        int(getattr(lb_chk, "probe_interval_seconds", 0) or 0)
        or int(getattr(settings_obj, "leaderboard_probe_seconds", 300) or 300)
    )
    if lang == "bn":
        text += f"\n⏱️ লিডারবোর্ড প্রোব ইন্টারভাল: <b>{eff_probe_s}s</b> ({eff_probe_s // 60} মি.)"
    else:
        text += f"\n⏱️ Leaderboard probe interval: <b>{eff_probe_s}s</b> ({eff_probe_s // 60}m)"
    if lb_chk is not None and (
        hasattr(lb_chk, "get_probe_telemetry") or hasattr(lb_chk, "get_last_cycle_summary")
    ):
        ptel = (
            lb_chk.get_probe_telemetry()
            if hasattr(lb_chk, "get_probe_telemetry")
            else lb_chk.get_last_cycle_summary()
        )
        p_at_raw = ptel.get("last_probe_at") or ptel.get("last_cycle_at")
        p_at_dt: datetime | None = None
        if isinstance(p_at_raw, datetime):
            p_at_dt = p_at_raw
        elif isinstance(p_at_raw, str) and p_at_raw.strip():
            try:
                p_at_dt = datetime.fromisoformat(p_at_raw.replace("Z", "+00:00"))
            except ValueError:
                p_at_dt = None
        if p_at_dt is not None:
            p_time_str = escape(format_dhaka_time_short(p_at_dt, lang))
            p_res = str(ptel.get("last_result") or "ok")
            p_probed = int(ptel.get("probed") or 0)
            p_upd = int(ptel.get("updated") or 0)
            p_err = int(ptel.get("errors") or 0)
            p_paused = int(ptel.get("paused") or 0)
            p_err_reason = str(ptel.get("last_error") or "").strip()
            err_tail = f": {escape(p_err_reason)}" if p_err_reason else ""
            if lang == "bn":
                if p_res == "updated":
                    res_txt = f"আপডেট হয়েছে ({p_upd}/{max(p_probed, p_upd)})"
                elif p_res == "unchanged":
                    res_txt = f"সফল, পরিবর্তন নেই ({p_probed}টি)"
                elif p_res == "error":
                    res_txt = f"ত্রুটি ({max(p_err, 1)}টি{err_tail})"
                elif p_res == "paused":
                    res_txt = f"বিরতিতে ({max(p_paused, 1)}টি{err_tail})"
                elif p_res == "no_events":
                    res_txt = "প্রোবযোগ্য ইভেন্ট নেই"
                else:
                    res_txt = escape(p_res)
                if ptel.get("data_stale_over_2h"):
                    res_txt += " · ⚠️ Binance ডেটা &gt;২ ঘণ্টা পুরনো"
                text += f"\n🔎 শেষ লিডারবোর্ড প্রোব: <b>{p_time_str}</b> · {res_txt}"
            else:
                if p_res == "updated":
                    res_txt = f"updated ({p_upd}/{max(p_probed, p_upd)})"
                elif p_res == "unchanged":
                    res_txt = f"ok, unchanged ({p_probed})"
                elif p_res == "error":
                    res_txt = f"error ({max(p_err, 1)}{err_tail})"
                elif p_res == "paused":
                    res_txt = f"paused ({max(p_paused, 1)}{err_tail})"
                elif p_res == "no_events":
                    res_txt = "no probeable events"
                else:
                    res_txt = escape(p_res)
                if ptel.get("data_stale_over_2h"):
                    res_txt += " · ⚠️ Binance data &gt;2h stale"
                text += f"\n🔎 Last leaderboard probe: <b>{p_time_str}</b> · {res_txt}"
        else:
            if lang == "bn":
                text += "\n🔎 শেষ লিডারবোর্ড প্রোব: <i>এখনো চলেনি</i>"
            else:
                text += "\n🔎 Last leaderboard probe: <i>not run yet</i>"

        # Per running Spot event probe telemetry (zero extra DB reads; uses already-loaded Spot list)
        running_spot_items: list[tuple[dict[str, Any], dict[str, Any], int | None]] = [
            (ev_s, det_s, rid_s)
            for ev_s, det_s, rid_s in configured_evid
            if str(ev_s.get("status") or "").lower() == "running"
        ] + [
            (ev_s, det_s, None)
            for ev_s, det_s in missing_evid
            if str(ev_s.get("status") or "").lower() == "running"
        ]
        if running_spot_items and hasattr(lb_chk, "get_probe_status"):
            def _fmt_iso_dhaka(raw_val: Any) -> str:
                if raw_val is None:
                    return "—"
                if isinstance(raw_val, datetime):
                    return format_dhaka_time_short(raw_val, lang)
                try:
                    dt_p = datetime.fromisoformat(str(raw_val).replace("Z", "+00:00"))
                    return format_dhaka_time_short(dt_p, lang)
                except ValueError:
                    return str(raw_val)[:16]

            if lang == "bn":
                text += "\n📡 <b>চলমান স্পট প্রোব (ইভেন্ট অনুযায়ী):</b>"
            else:
                text += "\n📡 <b>Running Spot probes:</b>"
            for ev_s, det_s, rid_s in running_spot_items[:8]:
                ev_title = escape(
                    str(det_s.get("short_title") or det_s.get("title") or ev_s.get("id") or "Spot")[:32]
                )
                pst = lb_chk.get_probe_status(str(ev_s["id"]), event=ev_s, detail=det_s)
                lp_str = (
                    escape(_fmt_iso_dhaka(pst.get("last_probe_at")))
                    if pst.get("last_probe_at")
                    else ("এখনো চলেনি" if lang == "bn" else "not run yet")
                )
                raw_st = str(pst.get("last_probe_status") or "pending")
                if rid_s is None:
                    res_part = "ইভেন্ট আইডি বাকি" if lang == "bn" else "missing Event ID"
                elif pst.get("paused"):
                    p_reason = escape(str(pst.get("pause_reason") or "error"))
                    p_rem = int(pst.get("paused_remaining_minutes") or 1)
                    p_until = escape(_fmt_iso_dhaka(pst.get("paused_until_at")))
                    if lang == "bn":
                        res_part = f"বিরতিতে ({p_reason}, শুরু {p_until} / ~{p_rem} মি.)"
                    else:
                        res_part = f"paused ({p_reason}, resumes {p_until} / ~{p_rem}m)"
                else:
                    if lang == "bn":
                        res_part = {
                            "unchanged": "পরিবর্তন নেই",
                            "signal_updated": "আপডেট হয়েছে",
                            "catchup_notified": "আপডেট হয়েছে",
                            "signal_same_hash": "একই হ্যাশ",
                            "signal_triggered": "ফেচ চলছে",
                            "paused_blocked": "ত্রুটি",
                            "missing_event_id": "ইভেন্ট আইডি বাকি",
                            "pending": "অপেক্ষমাণ",
                        }.get(raw_st, escape(raw_st))
                    else:
                        res_part = {
                            "unchanged": "ok, unchanged",
                            "signal_updated": "updated",
                            "catchup_notified": "updated",
                            "signal_same_hash": "ok, same hash",
                            "signal_triggered": "fetching",
                            "paused_blocked": "error",
                            "missing_event_id": "missing Event ID",
                            "pending": "pending",
                        }.get(raw_st, escape(raw_st))

                data_str = (
                    escape(_fmt_iso_dhaka(pst.get("binance_data_at")))
                    if pst.get("binance_data_at")
                    else ("নেই" if lang == "bn" else "none")
                )
                recv_str = (
                    escape(_fmt_iso_dhaka(pst.get("received_at")))
                    if pst.get("received_at")
                    else ("নেই" if lang == "bn" else "none")
                )
                stale_tag = (
                    " · ⚠️ &gt;২ ঘণ্টা পুরনো"
                    if (pst.get("data_stale_over_2h") and lang == "bn")
                    else (" · ⚠️ &gt;2h stale" if pst.get("data_stale_over_2h") else "")
                )
                if lang == "bn":
                    text += (
                        f"\n  • <b>{ev_title}</b>: প্রোব {lp_str} ({res_part}) · "
                        f"ডেটা {data_str} · পেয়েছি {recv_str}{stale_tag}"
                    )
                else:
                    text += (
                        f"\n  • <b>{ev_title}</b>: probe {lp_str} ({res_part}) · "
                        f"data {data_str} · recv {recv_str}{stale_tag}"
                    )
    if lb_chk is not None and hasattr(lb_chk, "get_last_delay_metrics"):
        dm = lb_chk.get_last_delay_metrics()
        if dm:
            s2n = dm.get("stamp_to_notify_seconds")
            d2n = dm.get("detect_to_notify_seconds")
            s2n_str = f"{float(s2n):.1f}s" if s2n is not None else "n/a"
            d2n_str = f"{float(d2n):.1f}s" if d2n is not None else "n/a"
            if lang == "bn":
                text += (
                    f"\n⚡ শেষ নোটিফাই দেরি: stamp→notify <b>{s2n_str}</b> · "
                    f"detect→notify <b>{d2n_str}</b>"
                )
            else:
                text += (
                    f"\n⚡ Last notify delay: stamp→notify <b>{s2n_str}</b> · "
                    f"detect→notify <b>{d2n_str}</b>"
                )
    if settings_obj is not None and getattr(settings_obj, "legacy_leaderboard_poll_env_value", None):
        leg_v = escape(str(settings_obj.legacy_leaderboard_poll_env_value))
        if lang == "bn":
            text += (
                f"\n⚠️ <b>সতর্কতা:</b> পুরনো <code>LEADERBOARD_POLL_SECONDS={leg_v}</code> "
                "env-এ সেট আছে (উপেক্ষা করা হয়েছে) — এটি মুছে ফেলুন।"
            )
        else:
            text += (
                f"\n⚠️ <b>Warning:</b> legacy <code>LEADERBOARD_POLL_SECONDS={leg_v}</code> "
                "is set (ignored) — please remove it from env."
            )
    missing_cols = list(getattr(db, "missing_columns", None) or [])
    if missing_cols:
        cols_preview = escape(", ".join(missing_cols[:4]))
        extra_cnt = f" (+{len(missing_cols) - 4})" if len(missing_cols) > 4 else ""
        if lang == "bn":
            text += (
                f"\n⚠️ <b>স্কিমা কলাম অনুপস্থিত:</b> <code>{cols_preview}{extra_cnt}</code> — "
                "Supabase SQL Editor-এ <code>db/schema.sql</code> পুনরায় রান করুন (নোটিফিকেশন fallback-এ চালু আছে)।"
            )
        else:
            text += (
                f"\n⚠️ <b>Missing schema columns:</b> <code>{cols_preview}{extra_cnt}</code> — "
                "re-run <code>db/schema.sql</code> in Supabase SQL Editor (notifications running on fallback)."
            )
    if exp_svc is not None and hasattr(exp_svc, "count_pending_explanations"):
        try:
            p_counts = await exp_svc.count_pending_explanations(rows=shared_active_rows)
        except TypeError:
            p_counts = await exp_svc.count_pending_explanations()
        if lang == "bn":
            text += (
                f"\n📘 জয়েন গাইড পেন্ডিং: BN=<b>{p_counts['pending_bn']}</b> | "
                f"EN=<b>{p_counts['pending_en']}</b>"
            )
        else:
            text += (
                f"\n📘 Join guides pending: BN=<b>{p_counts['pending_bn']}</b> | "
                f"EN=<b>{p_counts['pending_en']}</b>"
            )
    if trans_svc is not None and hasattr(trans_svc, "count_missing_bn"):
        try:
            bn_counts = await trans_svc.count_missing_bn(rows=shared_active_rows)
        except TypeError:
            bn_counts = await trans_svc.count_missing_bn()
        miss_n = bn_counts["missing_bn"]
        fail_n = bn_counts["failed_bn"]
        if lang == "bn":
            fail_part = f" (ব্যর্থ: {fail_n})" if fail_n > 0 else ""
            text += f"\n🌐 বাংলা অনুবাদ বাকি: <b>{miss_n}</b>টি{fail_part}"
        else:
            fail_part = f" (failed: {fail_n})" if fail_n > 0 else ""
            text += f"\n🌐 Events missing BN: <b>{miss_n}</b>{fail_part}"
    gemini_svc = context.bot_data.get("gemini")
    if gemini_svc is not None and hasattr(gemini_svc, "calls_today"):
        calls_n = int(gemini_svc.calls_today)
        if lang == "bn":
            text += f"\n🤖 আজকের Gemini কল: <b>{calls_n}</b>"
        else:
            text += f"\n🤖 Gemini calls today: <b>{calls_n}</b>"
    price_svc = context.bot_data.get("price_service")
    if price_svc is not None and hasattr(price_svc, "status_summary"):
        p_sum = price_svc.status_summary()
        src_lbl = p_sum.get("last_success_source_label")
        src_at = p_sum.get("last_success_at")
        if src_lbl and src_at is not None:
            t_str = escape(format_dhaka_time_short(src_at, lang))
            if lang == "bn":
                text += f"\n💱 প্রাইস সোর্স: <b>{escape(src_lbl)}</b> ({t_str})"
            else:
                text += f"\n💱 Price source: <b>{escape(src_lbl)}</b> ({t_str})"
        else:
            any_resting = any(
                s.get("rest_seconds", 0) > 0 for s in (p_sum.get("sources") or {}).values()
            )
            if lang == "bn":
                st_txt = "ব্লকের কারণে বিরতিতে" if any_resting else "এখনো ফেচ হয়নি"
                text += f"\n💱 প্রাইস সোর্স: <i>{st_txt}</i>"
            else:
                st_txt = "resting after block" if any_resting else "none yet"
                text += f"\n💱 Price source: <i>{st_txt}</i>"
    rl_paused = 0
    rl_today = 0
    rate_limiter = context.bot_data.get("rate_limiter")
    if rate_limiter is not None and hasattr(rate_limiter, "stats"):
        rl_mem = rate_limiter.stats()
        rl_paused = max(rl_paused, int(rl_mem.get("currently_paused") or 0))
        rl_today = max(rl_today, int(rl_mem.get("penalties_today") or 0))
    if rl_db:
        rl_paused = max(rl_paused, int(rl_db.get("currently_paused") or 0))
        rl_today = max(rl_today, int(rl_db.get("penalties_today") or 0))
    if lang == "bn":
        text += f"\n🛡️ রেট লিমিট: বর্তমানে পজ <b>{rl_paused}</b> জন | আজকের পেনাল্টি <b>{rl_today}</b>টি"
    else:
        text += f"\n🛡️ Rate limit: currently paused <b>{rl_paused}</b> | penalties today <b>{rl_today}</b>"
    booster_chk = (context.bot_data.get("checkers") or {}).get("booster")
    if booster_chk is not None and hasattr(booster_chk, "get_stats"):
        b_st = booster_chk.get_stats()
        avg_s = b_st.get("avg_interval_seconds")
        min_s = b_st.get("min_interval_seconds")
        max_s = b_st.get("max_interval_seconds")
        samples = int(b_st.get("sample_count") or 0)
        b_fail = int(b_st.get("failed_checks") or 0)
        if avg_s is not None and samples > 0:
            freq_txt = f"avg {avg_s:.0f}s (min {min_s:.0f}s / max {max_s:.0f}s, n={samples})"
        else:
            freq_txt = "এখনো লাইভ পরিবর্তনের ডেটা নেই" if lang == "bn" else "no live change samples yet"
        if lang == "bn":
            text += f"\n🚀 Booster পোলার: {escape(freq_txt)} · ব্যর্থ চেক: <b>{b_fail}</b>"
        else:
            text += f"\n🚀 Booster poller: {escape(freq_txt)} · failed checks: <b>{b_fail}</b>"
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
    if ev.get("event_type") == "alpha_trading":
        unparsed_rules = (det.get("extra_json") or {}).get("unparsed_rules") or []
        if isinstance(unparsed_rules, list) and unparsed_rules:
            rules_csv = escape(", ".join(str(r) for r in unparsed_rules))
            if lang == "bn":
                reason_line += (
                    f"\n⚠️ আনপার্সড রুলস (কার্ডে বাদ দেওয়া হয়েছে, রিভিউ প্রয়োজন): <code>{rules_csv}</code>"
                )
            else:
                reason_line += (
                    f"\n⚠️ Unparsed rules (omitted from card, needs review): <code>{rules_csv}</code>"
                )
    fetch_line = ""
    if ev.get("event_type") == "spot_tournament":
        checkers = context.bot_data.get("checkers") or {}
        lb_chk = checkers.get("leaderboard")
        if lb_chk is not None and hasattr(lb_chk, "get_probe_status"):
            snap = (
                await db.get_latest_leaderboard(event_id)
                if hasattr(db, "get_latest_leaderboard")
                else None
            )
            pstat = lb_chk.get_probe_status(event_id, event=ev, detail=det, snapshot=snap)

            def _fmt_dhaka(val: Any) -> str | None:
                if val is None:
                    return None
                if isinstance(val, datetime):
                    return format_dhaka_time_short(val, lang)
                try:
                    dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
                    return format_dhaka_time_short(dt, lang)
                except ValueError:
                    return str(val)[:19]

            def _probe_status_label(raw_st: str) -> str:
                if lang == "bn":
                    return {
                        "unchanged": "পরিবর্তন নেই",
                        "signal_updated": "আপডেট হয়েছে",
                        "signal_same_hash": "সিগন্যাল (একই হ্যাশ)",
                        "signal_triggered": "ফেচ চলছে",
                        "paused_blocked": "ব্লক/ত্রুটিতে বিরতি",
                        "missing_event_id": "ইভেন্ট আইডি বাকি",
                        "pending": "অপেক্ষমাণ",
                    }.get(raw_st, raw_st)
                return {
                    "unchanged": "unchanged",
                    "signal_updated": "updated",
                    "signal_same_hash": "signal (same hash)",
                    "signal_triggered": "fetching",
                    "paused_blocked": "paused on error",
                    "missing_event_id": "missing Event ID",
                    "pending": "pending",
                }.get(raw_st, raw_st)

            def _fetch_status_label(raw_st: str) -> str:
                if lang == "bn":
                    return {
                        "updated": "আপডেট হয়েছে",
                        "unchanged": "পরিবর্তন নেই",
                        "stored_snapshot": "সংরক্ষিত স্ন্যাপশট",
                        "error": "ত্রুটি",
                    }.get(raw_st, raw_st)
                return {
                    "updated": "updated",
                    "unchanged": "unchanged",
                    "stored_snapshot": "stored snapshot",
                    "error": "error",
                }.get(raw_st, raw_st)

            probe_t = _fmt_dhaka(pstat.get("last_probe_at"))
            probe_st_lbl = _probe_status_label(str(pstat.get("last_probe_status") or "pending"))
            if probe_t:
                last_probe = f"{probe_t} ({probe_st_lbl})"
            else:
                last_probe = "এখনো প্রোব হয়নি" if lang == "bn" else "not probed yet"

            sig_t = _fmt_dhaka(pstat.get("last_signal_at"))
            if sig_t:
                if pstat.get("last_signal_restored"):
                    last_sig = (
                        f"{sig_t} (DB স্ন্যাপশট থেকে)"
                        if lang == "bn"
                        else f"{sig_t} (from DB snapshot)"
                    )
                else:
                    last_sig = sig_t
            else:
                last_sig = "এখনো স্ন্যাপশট নেই" if lang == "bn" else "no snapshot yet"

            fetch_t = _fmt_dhaka(pstat.get("last_fetch_at"))
            if fetch_t:
                f_lbl = _fetch_status_label(str(pstat.get("last_fetch_status") or "stored_snapshot"))
                last_fetch = f"{f_lbl} ({fetch_t})"
            else:
                last_fetch = "এখনো পূর্ণ ফেচ হয়নি" if lang == "bn" else "no full fetch yet"

            if not pstat.get("has_verified_id"):
                next_probe = (
                    "শিডিউল করা নেই (ইভেন্ট আইডি বাকি)"
                    if lang == "bn"
                    else "not scheduled (missing Event ID)"
                )
            elif pstat.get("paused"):
                mins = int(pstat.get("paused_remaining_minutes") or 1)
                reason = str(pstat.get("pause_reason") or "probe error")
                resume_t = _fmt_dhaka(pstat.get("paused_until_at"))
                if lang == "bn":
                    resume_part = f" — পুনরায় শুরু {resume_t}" if resume_t else ""
                    next_probe = (
                        f"বিরতিতে ({reason}){resume_part} (~{to_bn_digits(mins)} মিনিটে)"
                    )
                else:
                    resume_part = f" — resumes {resume_t}" if resume_t else ""
                    next_probe = f"paused ({reason}){resume_part} (in ~{mins} min)"
            else:
                mins = int(pstat.get("next_probe_in_minutes") or 5)
                next_t = _fmt_dhaka(pstat.get("next_probe_at"))
                if lang == "bn":
                    next_probe = (
                        f"{next_t} (~{to_bn_digits(mins)} মিনিটে)"
                        if next_t
                        else f"~{to_bn_digits(mins)} মিনিটে"
                    )
                else:
                    next_probe = f"{next_t} (in ~{mins} min)" if next_t else f"in ~{mins} min"

            if lang == "bn":
                fetch_line = (
                    f"\n🔎 সর্বশেষ লাইট প্রোব: <code>{escape(last_probe)}</code>"
                    f"\n⚡ সর্বশেষ পরিবর্তন/সিগন্যাল: <code>{escape(last_sig)}</code>"
                    f"\n📊 সর্বশেষ পূর্ণ লিডারবোর্ড ফেচ: <code>{escape(last_fetch)}</code>"
                    f"\n⏱️ পরবর্তী প্রোব: <b>{escape(next_probe)}</b>"
                )
            else:
                fetch_line = (
                    f"\n🔎 Last probe: <code>{escape(last_probe)}</code>"
                    f"\n⚡ Last signal/change: <code>{escape(last_sig)}</code>"
                    f"\n📊 Last full fetch: <code>{escape(last_fetch)}</code>"
                    f"\n⏱️ Next probe: <b>{escape(next_probe)}</b>"
                )
        else:
            meta = lb_chk.get_last_fetch_meta(event_id) if lb_chk and hasattr(lb_chk, "get_last_fetch_meta") else None
            if meta:
                fetch_line = (
                    f"\n📊 Last leaderboard fetch: <code>{escape(str(meta.get('status', '-')))}</code> "
                    f"at {escape(str(meta.get('last_fetch_at', '-'))[:19])} UTC"
                )
    det_en_g = await db.get_event_detail(event_id, "en") or {}
    det_bn_g = await db.get_event_detail(event_id, "bn") or {}
    g_en_meta = (det_en_g.get("extra_json") or {}).get("join_guide_meta") or {}
    g_bn_meta = (det_bn_g.get("extra_json") or {}).get("join_guide_meta") or {}
    g_en_stat = (
        "🔒 locked"
        if "en.join_guide" in locked
        else ("ready ✅" if (det_en_g.get("extra_json") or {}).get("join_guide_text") else str(g_en_meta.get("status") or "pending"))
    )
    g_bn_stat = (
        "🔒 locked"
        if "bn.join_guide" in locked
        else ("ready ✅" if (det_bn_g.get("extra_json") or {}).get("join_guide_text") else str(g_bn_meta.get("status") or "pending"))
    )
    guide_line = f"\n📘 Join Guide: EN=<code>{escape(g_en_stat)}</code> | BN=<code>{escape(g_bn_stat)}</code>"

    trans_svc = context.bot_data.get("translation_service")
    bn_meta = (det_bn_g.get("extra_json") or {}).get("bn_translation_meta") or {}
    if trans_svc is not None and hasattr(trans_svc, "get_event_bn_status"):
        bn_info = trans_svc.get_event_bn_status(ev, det_en_g, det_bn_g)
    else:
        bn_raw_st = str(bn_meta.get("status") or "").strip().lower()
        if bn_raw_st == "ready" and not (det_bn_g.get("extra_json") or {}).get("bn_translation_pending"):
            bn_st_key = "ready"
        elif bn_raw_st == "failed":
            bn_st_key = "failed"
        elif "bn.title" in locked and "bn.how_to_join" in locked:
            bn_st_key = "admin_locked"
        else:
            bn_st_key = "pending"
        bn_info = {
            "status": bn_st_key,
            "translated_at": bn_meta.get("translated_at"),
            "model": bn_meta.get("model"),
            "last_error": bn_meta.get("last_error"),
        }
    bn_st_map = (
        {
            "ready": "প্রস্তুত ✅",
            "pending": "অপেক্ষমাণ ⏳",
            "failed": "ব্যর্থ ❌",
            "admin_locked": "অ্যাডমিন লক 🔒",
        }
        if lang == "bn"
        else {
            "ready": "ready ✅",
            "pending": "pending ⏳",
            "failed": "failed ❌",
            "admin_locked": "admin-locked 🔒",
        }
    )
    bn_st_lbl = bn_st_map.get(bn_info["status"], str(bn_info["status"]))
    bn_time_part = ""
    if bn_info.get("translated_at"):
        try:
            t_dt = datetime.fromisoformat(str(bn_info["translated_at"]).replace("Z", "+00:00"))
            bn_time_part = f" ({format_dhaka_time_short(t_dt, lang)})"
        except ValueError:
            bn_time_part = f" ({str(bn_info['translated_at'])[:19]})"
    bn_err_part = (
        f" — <i>{escape(str(bn_info['last_error'])[:120])}</i>"
        if bn_info.get("last_error") and bn_info["status"] in ("failed", "pending")
        else ""
    )
    if lang == "bn":
        bn_trans_line = f"\n🌐 বাংলা অনুবাদ: <code>{escape(bn_st_lbl)}</code>{escape(bn_time_part)}{bn_err_part}"
    else:
        bn_trans_line = f"\n🌐 BN Translation: <code>{escape(bn_st_lbl)}</code>{escape(bn_time_part)}{bn_err_part}"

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
        + guide_line
        + bn_trans_line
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
    if ev["status"] != "deleted":
        guide_adm_lbl = t(lang, "btn_admin_join_guide")
        prev_adm_lbl = t(lang, "btn_admin_preview_card")
        rows.append([prev_adm_lbl, guide_adm_lbl])
        bmap[prev_adm_lbl] = {"action": "adm_preview_card", "event_id": event_id}
        bmap[guide_adm_lbl] = {"action": "adm_guide_view", "event_id": event_id}
    gemini = context.bot_data.get("gemini")
    if ev["status"] != "deleted":
        retrans_lbl = t(lang, "btn_admin_retranslate_bn")
        if gemini is not None and getattr(gemini, "enabled", False):
            ai_bn_lbl = t(lang, "btn_admin_ai_bn_draft")
            rows.append([retrans_lbl, ai_bn_lbl])
            bmap[retrans_lbl] = {"action": "adm_retranslate_bn", "event_id": event_id}
            bmap[ai_bn_lbl] = {"action": "adm_ai_bn_draft", "event_id": event_id}
        elif trans_svc is not None:
            rows.append([retrans_lbl])
            bmap[retrans_lbl] = {"action": "adm_retranslate_bn", "event_id": event_id}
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


async def _show_admin_preview_card(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    preview_lang: str = "",
) -> None:
    """Preview the EXACT user-facing event card in BN or EN directly from Admin Event Actions."""
    db = context.bot_data["db"]
    admin_lang = await _get_admin_lang(db, update.effective_user.id)
    eff_lang = normalize_lang(preview_lang or admin_lang)

    pair = await db.get_event_with_detail(event_id, eff_lang)
    if not pair:
        await _show_admin_events_filter(update, context)
        return
    ev, det = pair
    snapshot = await db.get_latest_leaderboard(event_id)
    vault = None
    onchain_stats = None
    if ev.get("event_type") == "defi":
        vault = await db.get_defi_vault(event_id)
        if vault:
            onchain_stats = await db.get_defi_onchain_stats(event_id)

    price_quote = None
    price_service = context.bot_data.get("price_service")
    if price_service is not None:
        tok = None
        if ev.get("event_type") == "spot_tournament":
            _, prop_tok, _ = extract_proportional_tier(det, ev)
            tok = prop_tok or ev.get("prize_token")
        elif ev.get("event_type") in ("alpha_trading", "alpha_points", "booster", "defi", "pre_tge"):
            extra_adm = (det or {}).get("extra_json") or {}
            tok = extra_adm.get("token") or extra_adm.get("raise_asset") or ev.get("prize_token")
        if tok:
            if hasattr(price_service, "resolve_reward_quote"):
                price_quote = await price_service.resolve_reward_quote(
                    str(tok), surface="admin_preview", market_data=context.bot_data.get("market_data")
                )
            else:
                price_quote = price_service.get_cached_quote(str(tok))

    card_text = render_event_detail(
        event=ev,
        detail=det,
        lang=eff_lang,
        snapshot=snapshot,
        vault=vault,
        onchain_stats=onchain_stats,
        price_quote=price_quote,
        show_price_unavailable=(price_service is not None),
    )
    switch_lbl = (
        t(admin_lang, "wiz_btn_preview_en")
        if eff_lang == "bn"
        else t(admin_lang, "wiz_btn_preview_bn")
    )
    back_lbl = t(admin_lang, "btn_back")
    panel_lbl = t(admin_lang, "btn_admin_panel")
    rows = [[switch_lbl], [back_lbl, panel_lbl]]
    bmap = {
        switch_lbl: {
            "action": "adm_preview_card",
            "event_id": event_id,
            "lang": "en" if eff_lang == "bn" else "bn",
        },
        back_lbl: {"action": "adm_ev", "event_id": event_id},
        panel_lbl: {"action": "adm_menu"},
    }
    await show_screen(
        update,
        context,
        screen="adm_preview_card",
        text=card_text,
        rows=rows,
        button_map=bmap,
        lang=admin_lang,
        state_json={"event_id": event_id, "lang": eff_lang},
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
    fields: dict[str, Any] = {"is_hidden": hide}
    if hide:
        # Hiding a pending-review event removes it from the review queue
        fields["needs_review"] = False
        fields["review_reason"] = None
    ev_upd = await db.update_event_fields(event_id, fields)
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
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    *,
    return_to: str = "ev",
    category_key: str | None = None,
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    token = uuid.uuid4().hex[:12]
    yes_lbl = t(lang, "btn_yes_delete")
    no_lbl = t(lang, "btn_no")
    no_action: dict[str, Any] = (
        {"action": "adm_rev_card", "event_id": event_id, "category_key": category_key}
        if return_to == "rev_cat"
        else {"action": "adm_ev", "event_id": event_id}
    )
    await show_screen(
        update,
        context,
        screen="adm_del_confirm",
        text=t(lang, "admin_confirm_delete"),
        rows=[[yes_lbl, no_lbl]],
        button_map={
            yes_lbl: {
                "action": "adm_del_confirm",
                "event_id": event_id,
                "token": token,
                "return_to": return_to,
                "category_key": category_key,
            },
            no_lbl: no_action,
        },
        lang=lang,
        state_json={
            "pending": "delete_event",
            "event_id": event_id,
            "token": token,
            "return_to": return_to,
            "category_key": category_key,
        },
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
    ev_upd = await db.update_event_fields(
        event_id, {"status": "deleted", "needs_review": False, "review_reason": None}
    )
    # Record tombstone so deleted events (including deleted pending-review events) never re-detect
    if hasattr(db, "record_event_tombstone"):
        try:
            await db.record_event_tombstone(
                str(ev_upd.get("source") or ""),
                str(ev_upd.get("source_event_id") or ""),
                official_url=ev_upd.get("official_url"),
                event_type=ev_upd.get("event_type"),
                ended_at=ev_upd.get("end_at"),
            )
        except Exception as tb_exc:  # noqa: BLE001
            logger.warning("Failed recording tombstone on admin delete: %s", type(tb_exc).__name__)
    _invalidate_event_cache(context, event_id, ev_upd.get("subcategory_id"))
    await db.log_audit(user_id, "delete_event", event_id, {"status": "deleted"})
    ret = state.get("return_to") or action_obj.get("return_to")
    cat_key = state.get("category_key") or action_obj.get("category_key")
    if ret == "rev_cat" and cat_key:
        await _show_pending_review_category_events(
            update,
            context,
            category_key=str(cat_key),
            page=0,
            prefix_note=t(lang, "rev_deleted_ok"),
        )
        return
    await show_admin_menu(update, context, prefix_note=t(lang, "admin_deleted_ok"))


async def _admin_restore_event(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    ev = await db.get_event(event_id)
    if ev and ev.get("start_at") is not None and ev.get("end_at") is not None:
        new_status = compute_status_from_dates(ev["start_at"], ev["end_at"])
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
    event_service = context.bot_data.get("event_service")
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    # Enforce pre-publish checklist before approving any flagged event
    if event_service is not None and hasattr(event_service, "validate_stored_event"):
        val, ev_chk, _, _ = await event_service.validate_stored_event(event_id)
        if not val.ok:
            reason_str = "; ".join(val.errors)
            if ev_chk is not None:
                await db.update_event_fields(event_id, {"review_reason": reason_str})
            err_lines = "\n".join(f"• {escape(e)}" for e in val.errors)
            note = t(lang, "rev_checklist_blocked", errors=err_lines)
            await _show_admin_event_actions(update, context, event_id, prefix_note=note)
            return

    ev_cur = await db.get_event(event_id)
    upd_fields: dict[str, Any] = {"needs_review": False, "review_reason": None}
    if ev_cur and ev_cur.get("start_at") and ev_cur.get("end_at") and ev_cur.get("status") not in ("hidden", "deleted"):
        upd_fields["status"] = compute_status_from_dates(ev_cur["start_at"], ev_cur["end_at"])
    updated = await db.update_event_fields(event_id, upd_fields)
    _invalidate_event_cache(context, event_id, updated.get("subcategory_id"))
    await db.log_audit(user_id, "approve_event", event_id, {})
    notifier = context.bot_data.get("notifier")
    if notifier and updated.get("status") in ("running", "upcoming"):
        await notifier.notify_new_event(updated)
    await _show_admin_event_actions(
        update, context, event_id, prefix_note=t(lang, "admin_approved_ok")
    )


# ------------------------------------------------------------------
# Categorized Pending Review Queue (Owner + Appointed Admins Only)
# ------------------------------------------------------------------
_REVIEW_CATEGORY_SPECS: tuple[tuple[str, str, str, str], ...] = REVIEW_SECTOR_SPECS

_EVENT_TYPE_LABELS: dict[str, tuple[str, str]] = {
    "spot_tournament": ("Spot Trading Tournament", "স্পট ট্রেডিং টুর্নামেন্ট"),
    "defi": ("DeFi Event", "DeFi ইভেন্ট"),
    "booster": ("Booster Campaign", "বুস্টার ক্যাম্পেইন"),
    "pre_tge": ("Pre-TGE", "Pre-TGE"),
    "alpha_points": ("Alpha Points Events", "আলফা পয়েন্টস ইভেন্ট"),
    "alpha_trading": ("Alpha Trading Competition", "আলফা ট্রেডিং কম্পিটিশন"),
}

_REVIEW_SHARED_EXTRA_FIELDS = frozenset(
    {
        "pairs",
        "min_volume",
        "rank_table",
        "rounds",
        "pool_per_round",
        "per_winner",
        "threshold",
        "cost_points",
        "deposit_token",
        "min_deposit",
        "apy",
        "lock_period",
        "redemption_rules",
        "alpha_threshold",
        "unlock_date",
        "quests",
    }
)


def _review_category_display(category_key: str, lang: str) -> tuple[str, str]:
    return review_sector_display(category_key, lang)


async def _show_pending_review_categories(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    prefix_note: str | None = None,
) -> None:
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    if hasattr(db, "count_pending_review_by_sector"):
        sec_counts = await db.count_pending_review_by_sector()
    elif hasattr(db, "count_pending_review_by_category"):
        legacy = await db.count_pending_review_by_category()
        sec_counts = {
            "internal": int(legacy.get("binance_internal", 0)),
            "alpha": int(legacy.get("binance_alpha", 0)),
            "web3_defi": int(legacy.get("binance_web3", 0)),
            "web3_booster": 0,
            "web3_pre_tge": 0,
            "web3_unclassified": 0,
        }
    else:
        sec_counts = {}
    total = sum(int(sec_counts.get(k, 0)) for k, _, _, _ in _REVIEW_CATEGORY_SPECS)

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for key, icon, name_en, name_bn in _REVIEW_CATEGORY_SPECS:
        cnt = int(sec_counts.get(key, 0))
        cat_name = name_bn if lang == "bn" else name_en
        lbl = f"{icon} {cat_name} ({cnt})"
        rows.append([lbl])
        bmap[lbl] = {"action": "adm_rev_cat", "category_key": key, "page": 0}

    back_lbl = t(lang, "btn_rev_back")
    rows.append([back_lbl])
    bmap[back_lbl] = {"action": "adm_menu"}

    text = t(lang, "rev_cats_title", total=total)
    if prefix_note:
        text = f"{prefix_note}\n\n{text}"

    await show_screen(
        update,
        context,
        screen="adm_rev_cats",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def _show_pending_review_category_events(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    category_key: str,
    page: int = 0,
    prefix_note: str | None = None,
) -> None:
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    icon, cat_name = _review_category_display(category_key, lang)
    cat_title = f"{icon} {cat_name}"

    if hasattr(db, "list_pending_review_events_by_sector"):
        pairs = await db.list_pending_review_events_by_sector(category_key, language=lang)
    elif hasattr(db, "list_pending_review_events_by_category"):
        pairs = await db.list_pending_review_events_by_category(category_key, language=lang)
    else:
        pairs = []
    total = len(pairs)
    total_pages = max(1, (total + ADMIN_EVENTS_PER_PAGE - 1) // ADMIN_EVENTS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    slice_pairs = pairs[page * ADMIN_EVENTS_PER_PAGE : (page + 1) * ADMIN_EVENTS_PER_PAGE]

    # Disambiguate pending events sharing the same title by appending end date or source_event_id
    base_titles = [
        (det.get("short_title") or det.get("title") or ev.get("source_event_id") or "Untitled").strip()
        for ev, det in slice_pairs
    ]
    title_counts: dict[str, int] = {}
    for bt in base_titles:
        title_counts[bt] = title_counts.get(bt, 0) + 1

    raw_items: list[tuple[str, str]] = []
    for (ev, det), bt in zip(slice_pairs, base_titles):
        ev_id = str(ev["id"])
        lbl_base = bt[:38].rstrip()
        if title_counts.get(bt, 0) > 1:
            end_at = ev.get("end_at")
            if isinstance(end_at, datetime) and not (det.get("extra_json") or {}).get("dates_missing"):
                suffix = end_at.astimezone(timezone.utc).strftime("%Y-%m-%d")
            else:
                suffix = str(ev.get("source_event_id") or ev_id[:6])[:12]
            lbl = f"⚠️ {lbl_base[:28].rstrip()} ({suffix})"
        else:
            lbl = f"⚠️ {lbl_base}"
        raw_items.append((lbl, ev_id))

    unique_items = make_unique_button_labels(raw_items)
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for lbl, ev_id in unique_items:
        rows.append([lbl])
        bmap[lbl] = {"action": "adm_rev_card", "event_id": ev_id, "category_key": category_key}

    nav_row: list[str] = []
    if page > 0:
        p_lbl = t(lang, "btn_prev_page")
        nav_row.append(p_lbl)
        bmap[p_lbl] = {"action": "adm_rev_cat", "category_key": category_key, "page": page - 1}
    if page + 1 < total_pages:
        n_lbl = t(lang, "btn_next_page")
        nav_row.append(n_lbl)
        bmap[n_lbl] = {"action": "adm_rev_cat", "category_key": category_key, "page": page + 1}
    if nav_row:
        rows.append(nav_row)

    back_lbl = t(lang, "btn_rev_back")
    panel_lbl = t(lang, "btn_admin_panel")
    rows.append([back_lbl, panel_lbl])
    bmap[back_lbl] = {"action": "adm_rev_cats"}
    bmap[panel_lbl] = {"action": "adm_menu"}

    text = (
        t(lang, "rev_cat_empty", category=escape(cat_title))
        if total == 0
        else t(lang, "rev_cat_list_title", category=escape(cat_title), count=total)
    )
    if prefix_note:
        text = f"{prefix_note}\n\n{text}"

    await show_screen(
        update,
        context,
        screen="adm_rev_list",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"category_key": category_key, "page": page},
    )


async def _show_pending_review_card(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    category_key: str | None = None,
    prefix_note: str | None = None,
) -> None:
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    pair = await db.get_event_with_detail(event_id, lang)
    if not pair:
        await _show_pending_review_categories(update, context, prefix_note=t(lang, "event_not_found"))
        return
    ev, det = pair
    sub_cat_key = str(ev.get("category_key") or "")
    sub_key = str(ev.get("subcategory_key") or "")
    if not sub_cat_key and ev.get("subcategory_id") is not None:
        sub = await db.get_subcategory(int(ev["subcategory_id"]))
        if sub:
            sub_cat_key = str(sub.get("category_key") or "")
            sub_key = str(sub.get("key") or "")
    if category_key and category_key in {k for k, _, _, _ in _REVIEW_CATEGORY_SPECS}:
        eff_cat_key = str(category_key)
    else:
        eff_cat_key = classify_review_sector(
            ev,
            category_key=sub_cat_key,
            subcategory_key=sub_key,
            detail=det,
        )
    icon, cat_name = _review_category_display(eff_cat_key, lang)
    etype = str(ev.get("event_type") or "")
    et_pair = _EVENT_TYPE_LABELS.get(etype, (etype, etype))
    etype_disp = et_pair[1] if lang == "bn" else et_pair[0]

    title = (det.get("title") or det.get("short_title") or ev.get("source_event_id") or "Untitled").strip()
    reason_disp = format_review_reason(ev.get("review_reason"), lang)
    raw_url = str(ev.get("official_url") or "").strip()
    if is_official_binance_url(raw_url):
        link_line = format_official_hyperlink(raw_url, lang, with_icon=True)
    else:
        link_line = t(lang, "rev_link_missing")

    text = t(
        lang,
        "rev_card_template",
        title=escape(title),
        category=escape(f"{icon} {cat_name}"),
        event_type=escape(etype_disp),
        reason=escape(reason_disp),
        official_link=link_line,
    )
    if prefix_note:
        text = f"{prefix_note}\n\n{text}"

    complete_lbl = t(lang, "btn_rev_complete_publish")
    hide_lbl = t(lang, "btn_rev_hide")
    del_lbl = t(lang, "btn_rev_delete")
    back_lbl = t(lang, "btn_rev_back")

    rows = [
        [complete_lbl],
        [hide_lbl, del_lbl],
        [back_lbl],
    ]
    bmap = {
        complete_lbl: {"action": "adm_rev_complete", "event_id": event_id, "category_key": eff_cat_key},
        hide_lbl: {"action": "adm_rev_hide", "event_id": event_id, "category_key": eff_cat_key},
        del_lbl: {"action": "adm_rev_del_ask", "event_id": event_id, "category_key": eff_cat_key},
        back_lbl: {"action": "adm_rev_cat", "category_key": eff_cat_key, "page": 0},
    }
    await show_screen(
        update,
        context,
        screen="adm_rev_card",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"event_id": event_id, "category_key": eff_cat_key},
    )


async def _show_review_complete_screen(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    category_key: str | None = None,
    prefix_note: str | None = None,
) -> None:
    """Guided pre-filled Complete info & Publish screen for a pending-review event."""
    db = context.bot_data["db"]
    event_service = context.bot_data["event_service"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)

    val, ev, det_en, det_bn = await event_service.validate_stored_event(event_id)
    if ev is None:
        await _show_pending_review_categories(update, context, prefix_note=t(lang, "event_not_found"))
        return
    det = (det_bn or det_en or {}) if lang == "bn" else (det_en or det_bn or {})
    extra_en = (det_en or {}).get("extra_json") or {}

    eff_cat_key = str(category_key or "binance_internal")
    if not category_key:
        sub = await db.get_subcategory(int(ev["subcategory_id"]))
        if sub and sub.get("category_key"):
            eff_cat_key = str(sub["category_key"])

    title = (det.get("title") or ev.get("source_event_id") or "Untitled").strip()
    start_disp = (
        "<i>missing</i>"
        if extra_en.get("dates_missing") or not ev.get("start_at")
        else escape(format_utc_dhaka(ev.get("start_at"), lang))
    )
    end_disp = (
        "<i>missing</i>"
        if extra_en.get("dates_missing") or not ev.get("end_at")
        else escape(format_utc_dhaka(ev.get("end_at"), lang))
    )
    pool_disp = escape(str(ev.get("prize_pool_text") or "—"))
    raw_url = str(ev.get("official_url") or "").strip()
    link_disp = (
        format_official_hyperlink(raw_url, lang, with_icon=False)
        if is_official_binance_url(raw_url)
        else "<i>invalid/missing</i>"
    )

    summary_lines = [
        f"• Start: {start_disp}",
        f"• End: {end_disp}",
        f"• Pool: <b>{pool_disp}</b>",
        f"• Link: {link_disp}",
    ]
    etype = str(ev.get("event_type") or "")
    if etype == "spot_tournament":
        pairs_v = ", ".join(extra_en.get("pairs") or []) or "missing"
        min_v = str(extra_en.get("min_volume") or "missing")
        rt_cnt = len((det_en or {}).get("rank_table_json") or [])
        summary_lines.append(f"• Pairs: <code>{escape(pairs_v)}</code> | Min Vol: <code>{escape(min_v)}</code> | Ranks: {rt_cnt}")
    elif etype == "alpha_trading":
        summary_lines.append(
            f"• Rounds: <code>{escape(str(extra_en.get('rounds') or extra_en.get('rounds_schedule') or 'missing'))}</code>"
            f" | Pool/Round: <code>{escape(str(extra_en.get('pool_per_round') or 'missing'))}</code>"
            f" | Per Winner: <code>{escape(str(extra_en.get('per_winner') or 'missing'))}</code>"
        )
    elif etype == "alpha_points":
        summary_lines.append(
            f"• Threshold: <code>{escape(str(extra_en.get('threshold') if extra_en.get('threshold') is not None else 'missing'))}</code>"
            f" | Cost: <code>{escape(str(extra_en.get('cost_points') if extra_en.get('cost_points') is not None else 'missing'))}</code>"
        )
    elif etype == "defi":
        summary_lines.append(
            f"• Token: <code>{escape(str(extra_en.get('deposit_token') or 'missing'))}</code>"
            f" | Min: <code>{escape(str(extra_en.get('min_deposit') or 'missing'))}</code>"
            f" | Lock: <code>{escape(str(extra_en.get('lock_period') or extra_en.get('redemption_rules') or 'missing'))}</code>"
        )
    elif etype == "booster":
        q_cnt = len(extra_en.get("quests") or [])
        summary_lines.append(f"• Quests: <b>{q_cnt}</b>")

    if val.ok:
        checklist_block = t(lang, "rev_checklist_ready")
    else:
        err_lines = "\n".join(f"• {escape(e)}" for e in val.errors)
        checklist_block = t(lang, "rev_checklist_blocked", errors=err_lines)

    text = t(
        lang,
        "rev_complete_header",
        title=escape(title),
        fields_summary="\n".join(summary_lines),
        checklist_block=checklist_block,
    )
    if prefix_note:
        text = f"{prefix_note}\n\n{text}"

    fields = EDIT_FIELDS_BY_TYPE.get(etype, EDIT_FIELDS_BY_TYPE["spot_tournament"])
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}

    pub_lbl = t(lang, "btn_rev_publish_now")
    rows.append([pub_lbl])
    bmap[pub_lbl] = {"action": "adm_rev_publish", "event_id": event_id, "category_key": eff_cat_key}

    pair_row: list[str] = []
    for fkey, flabel in fields:
        if fkey in ("leaderboard_resource_id", "join_guide"):
            continue
        btn_lbl = f"✏️ {flabel}"
        pair_row.append(btn_lbl)
        bmap[btn_lbl] = {
            "action": "adm_edit_field",
            "event_id": event_id,
            "field": fkey,
            "return_to": "rev_complete",
            "category_key": eff_cat_key,
        }
        if len(pair_row) == 2:
            rows.append(pair_row)
            pair_row = []
    if pair_row:
        rows.append(pair_row)

    back_lbl = t(lang, "btn_rev_back")
    rows.append([back_lbl])
    bmap[back_lbl] = {"action": "adm_rev_card", "event_id": event_id, "category_key": eff_cat_key}

    await show_screen(
        update,
        context,
        screen="adm_rev_complete",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"event_id": event_id, "category_key": eff_cat_key},
    )


async def _admin_publish_from_review(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    category_key: str | None = None,
) -> None:
    """Publish a pending-review event ONLY after the full pre-publish checklist passes."""
    db = context.bot_data["db"]
    event_service = context.bot_data["event_service"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)

    val, ev, _, _ = await event_service.validate_stored_event(event_id)
    if ev is None:
        await _show_pending_review_categories(update, context, prefix_note=t(lang, "event_not_found"))
        return

    eff_cat_key = str(category_key or "binance_internal")
    if not category_key:
        sub = await db.get_subcategory(int(ev["subcategory_id"]))
        if sub and sub.get("category_key"):
            eff_cat_key = str(sub["category_key"])

    if not val.ok:
        reason_str = "; ".join(val.errors)
        await db.update_event_fields(event_id, {"review_reason": reason_str})
        err_lines = "\n".join(f"• {escape(e)}" for e in val.errors)
        await _show_review_complete_screen(
            update,
            context,
            event_id,
            category_key=eff_cat_key,
            prefix_note=t(lang, "rev_checklist_blocked", errors=err_lines),
        )
        return

    new_status = compute_status_from_dates(ev["start_at"], ev["end_at"])
    updated = await db.update_event_fields(
        event_id,
        {
            "needs_review": False,
            "review_reason": None,
            "status": new_status,
            "is_hidden": False,
        },
    )
    _invalidate_event_cache(context, event_id, updated.get("subcategory_id"))
    await db.log_audit(user_id, "approve_event", event_id, {"from_review_queue": True, "status": new_status})

    notifier = context.bot_data.get("notifier")
    if notifier is not None and updated.get("status") in ("running", "upcoming"):
        # NotificationService automatically respects hidden categories (logs suppressed=True, sends 0 to public)
        await notifier.notify_new_event(updated)

    exp_svc = context.bot_data.get("explanation_service")
    if exp_svc is not None and updated.get("status") in ("running", "upcoming"):
        try:
            await exp_svc.mark_pending(event_id, reason="published_from_review")
            exp_svc.enqueue_event(event_id)
        except Exception:  # noqa: BLE001
            pass
    tr_svc = context.bot_data.get("translation_service")
    if tr_svc is not None and updated.get("status") in ("running", "upcoming"):
        try:
            await tr_svc.mark_pending(event_id, reason="published_from_review")
            tr_svc.enqueue_event(event_id)
        except Exception:  # noqa: BLE001
            pass

    await _show_pending_review_category_events(
        update,
        context,
        category_key=eff_cat_key,
        page=0,
        prefix_note=t(lang, "rev_published_ok"),
    )


async def _admin_hide_from_review(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    category_key: str | None = None,
) -> None:
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    ev_upd = await db.update_event_fields(
        event_id, {"is_hidden": True, "needs_review": False, "review_reason": None}
    )
    _invalidate_event_cache(context, event_id, ev_upd.get("subcategory_id"))
    await db.log_audit(user_id, "hide_event", event_id, {"is_hidden": True, "from_review_queue": True})
    eff_cat_key = str(category_key or "binance_internal")
    if not category_key:
        sub = await db.get_subcategory(int(ev_upd["subcategory_id"]))
        if sub and sub.get("category_key"):
            eff_cat_key = str(sub["category_key"])
    await _show_pending_review_category_events(
        update,
        context,
        category_key=eff_cat_key,
        page=0,
        prefix_note=t(lang, "rev_hidden_ok"),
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
            await send_transient_screen(
                update,
                context,
                t(lang, "lb_update_progress"),
                parse_mode=ParseMode.HTML,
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
                r1001_v = res.get("rank_1001_volume")
                if r1001_v is not None:
                    lines.append(f"• <b>Rank 1,001 volume:</b> {escape(format_usd_amount(r1001_v))}")
                if pool_amt is not None and pool_amt > 0 and token:
                    per_1000 = (pool_amt / a1000_vol) * Decimal("1000")
                    price_service = context.bot_data.get("price_service")
                    p_quote = (
                        price_service.get_cached_quote(token)
                        if price_service is not None
                        else None
                    )
                    val_str = format_per_1000_reward_text(
                        per_1000,
                        str(token),
                        cap_per_user=cap,
                        price_quote=p_quote,
                        include_cap_usd=True,
                    )
                    lines.append(
                        f"• <b>{t(lang, 'label_per_1000_volume')}:</b> {escape(val_str)}"
                    )
                    if p_quote is not None and not p_quote.is_stable and p_quote.price_usdt > 0:
                        p_time = escape(format_dhaka_time_short(p_quote.fetched_at, lang))
                        src_part = (
                            f" • {escape(format_price_source_label(p_quote.source))}"
                            if p_quote.source
                            else ""
                        )
                        lines.append(
                            f"• <b>{escape(p_quote.token)} price:</b> "
                            f"{escape(format_usd_value(p_quote.price_usdt))} ({p_time}{src_part})"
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
    lang = await _get_admin_lang(db, user_id)
    gemini = context.bot_data.get("gemini")
    if gemini is None or not getattr(gemini, "enabled", False):
        if gemini is not None and hasattr(gemini, "record_not_configured"):
            failure = await gemini.record_not_configured("bn_draft", event_id=event_id)
            note = escape(format_gemini_failure_message(failure, lang))
        else:
            note = escape(t(lang, "gemini_err_not_configured"))
        await _show_admin_event_actions(update, context, event_id, prefix_note=note)
        return
    det_en = await db.get_event_detail(event_id, "en")
    if not det_en:
        await _show_admin_event_actions(update, context, event_id, prefix_note="⚠️ English detail not found.")
        return
    draft = await gemini.draft_bengali_translation(det_en, admin_id=user_id, event_id=event_id)
    if draft is None:
        failure = gemini.get_last_failure("bn_draft") if hasattr(gemini, "get_last_failure") else None
        note = escape(
            format_gemini_failure_message(
                failure, lang, model=getattr(gemini, "model", "")
            )
        )
        await _show_admin_event_actions(update, context, event_id, prefix_note=note)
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


async def _admin_retranslate_bn(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    """Admin-triggered re-translate / retry for all unlocked BN event detail fields."""
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    trans_svc = context.bot_data.get("translation_service")
    gemini = context.bot_data.get("gemini")
    if trans_svc is None:
        from bot.services.translation import EventTranslationService

        trans_svc = EventTranslationService(
            db=db,
            gemini=gemini,
            cache=context.bot_data.get("cache"),
            error_log=context.bot_data.get("error_log"),
        )

    res = await trans_svc.translate_for_event(event_id, force=True, admin_id=user_id)
    st = res.get("status")
    if st == "translated":
        n_fields = len(res.get("updated_fields") or [])
        skipped = res.get("skipped_locked") or []
        if lang == "bn":
            lock_note = f" (অ্যাডমিন-লক অপরিবর্তিত: {len(skipped)})" if skipped else ""
            note = f"✅ বাংলা অনুবাদ সম্পন্ন হয়েছে ({n_fields}টি ফিল্ড আপডেট){lock_note}।"
        else:
            lock_note = f" (admin-locked preserved: {len(skipped)})" if skipped else ""
            note = f"✅ Bengali translation updated ({n_fields} fields){lock_note}."
    elif st == "admin_locked":
        note = (
            "🔒 সব বাংলা ফিল্ড অ্যাডমিন-লক করা আছে — কোনো পরিবর্তন করা হয়নি।"
            if lang == "bn"
            else "🔒 All Bengali fields are admin-locked — nothing overwritten."
        )
    else:
        failure = res.get("failure") or (
            gemini.get_last_failure("bn_translate")
            if gemini and hasattr(gemini, "get_last_failure")
            else None
        )
        if failure is not None:
            note = escape(
                format_gemini_failure_message(
                    failure, lang, model=getattr(gemini, "model", "")
                )
            )
        elif res.get("reason") == "not_configured":
            note = escape(t(lang, "gemini_err_not_configured"))
        else:
            note = f"⚠️ BN translation failed: {escape(str(res.get('reason') or 'unknown')[:180])}"
    await _show_admin_event_actions(update, context, event_id, prefix_note=note)


async def _show_admin_join_guide_view(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    prefix_note: str | None = None,
) -> None:
    """Admin view for BN + EN 'How to Join & Earn' explanations with separate edit + regenerate."""
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    ev = await db.get_event(event_id)
    if not ev:
        await show_admin_menu(update, context)
        return

    det_en = await db.get_event_detail(event_id, "en") or {}
    det_bn = await db.get_event_detail(event_id, "bn") or {}
    locked = set(ev.get("locked_fields") or [])
    en_ex = det_en.get("extra_json") or {}
    bn_ex = det_bn.get("extra_json") or {}
    en_txt = str(en_ex.get("join_guide_text") or "").strip()
    bn_txt = str(bn_ex.get("join_guide_text") or "").strip()
    meta = en_ex.get("join_guide_meta") or bn_ex.get("join_guide_meta") or {}

    en_lock = " 🔒" if "en.join_guide" in locked else ""
    bn_lock = " 🔒" if "bn.join_guide" in locked else ""
    model_str = escape(str(meta.get("model") or "-"))
    gen_str = escape(str(meta.get("generated_at") or "-")[:19])
    err_str = f"\n⚠️ Last error: <i>{escape(str(meta['last_error'])[:180])}</i>" if meta.get("last_error") else ""

    lines = [
        f"📘 <b>Join Guide (BN/EN)</b> — {escape(det_en.get('short_title') or det_en.get('title') or 'Event')}",
        f"Model: <code>{model_str}</code> | Generated: <code>{gen_str}</code>{err_str}",
        "",
        f"<b>🇬🇧 English{en_lock}:</b>",
        escape(en_txt[:1400]) if en_txt else "<i>(Pending / not generated yet)</i>",
        "",
        f"<b>🇧🇩 বাংলা{bn_lock}:</b>",
        escape(bn_txt[:1400]) if bn_txt else "<i>(অপেক্ষমাণ / এখনো তৈরি হয়নি)</i>",
    ]
    body = "\n".join(lines)
    if prefix_note:
        body = f"{prefix_note}\n\n{body}"

    ed_bn = t(lang, "btn_admin_edit_guide_bn")
    ed_en = t(lang, "btn_admin_edit_guide_en")
    regen = t(lang, "btn_admin_regen_guide")
    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")

    await show_screen(
        update,
        context,
        screen="adm_guide_view",
        text=body,
        rows=[[ed_bn, ed_en], [regen], [back_lbl, panel_lbl]],
        button_map={
            ed_bn: {"action": "adm_edit_lang", "event_id": event_id, "field": "join_guide", "lang": "bn"},
            ed_en: {"action": "adm_edit_lang", "event_id": event_id, "field": "join_guide", "lang": "en"},
            regen: {"action": "adm_guide_regen", "event_id": event_id},
            back_lbl: {"action": "adm_ev", "event_id": event_id},
            panel_lbl: {"action": "adm_menu"},
        },
        lang=lang,
        state_json={"event_id": event_id},
    )


async def _admin_regenerate_join_guide(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    exp_svc = context.bot_data.get("explanation_service")
    if exp_svc is None:
        note = "⚠️ Join guide service is not initialized."
        await _show_admin_join_guide_view(update, context, event_id, prefix_note=note)
        return

    res = await exp_svc.generate_for_event(event_id, force=True, admin_id=user_id)
    status = res.get("status")
    if status == "generated":
        langs_str = ", ".join(res.get("updated_langs") or [])
        locked_note = (
            f" (locked preserved: {', '.join(res['locked_langs'])})"
            if res.get("locked_langs")
            else ""
        )
        note = f"✅ Regenerated join guide ({escape(langs_str)}){escape(locked_note)}."
    elif status == "locked":
        note = "🔒 Both BN and EN join guides are admin-locked and were preserved."
    else:
        gemini = context.bot_data.get("gemini")
        failure = res.get("failure") or (
            gemini.get_last_failure("join_guide") if gemini and hasattr(gemini, "get_last_failure") else None
        )
        note = escape(
            format_gemini_failure_message(
                failure, lang, model=getattr(gemini, "model", "")
            )
        )
    await _show_admin_join_guide_view(update, context, event_id, prefix_note=note)


# ------------------------------------------------------------------
# Event ID Setup (Home Entry + Wrong-ID Detection + Guided BN/EN Flow)
# ------------------------------------------------------------------
def _event_id_home_button_label(lang: str, missing_count: int) -> str:
    if missing_count > 0:
        return t(
            lang,
            "btn_event_id_setup_missing",
            count=missing_count,
            count_bn=to_bn_digits(missing_count),
        )
    return t(lang, "btn_event_id_setup")


async def _split_spot_events_by_event_id(
    db: Any, lang: str
) -> tuple[
    list[tuple[dict[str, Any], dict[str, Any]]],
    list[tuple[dict[str, Any], dict[str, Any], int]],
]:
    """Return (missing_id_events, configured_events_with_rid) for running/upcoming Spot Tournaments."""
    if not hasattr(db, "list_spot_events_for_event_id_setup"):
        return [], []
    pairs = await db.list_spot_events_for_event_id_setup(lang)
    missing: list[tuple[dict[str, Any], dict[str, Any]]] = []
    configured: list[tuple[dict[str, Any], dict[str, Any], int]] = []
    for ev, det in pairs:
        rid = extract_resource_id_from_event(ev, det)
        if rid is None:
            missing.append((ev, det))
        else:
            configured.append((ev, det, rid))
    return missing, configured


def _format_evid_button_label(
    ev: dict[str, Any], det: dict[str, Any], lang: str
) -> str:
    extra = det.get("extra_json") or {}
    short_name = (det.get("short_title") or det.get("title") or "Spot Tournament").strip()
    season = str(extra.get("season") or "").strip()
    season_tag = ""
    if season:
        m = re.search(r"(\d+)", season)
        if m:
            snum = m.group(1)
            if f"s{snum}" not in short_name.lower() and f"season {snum}" not in short_name.lower():
                season_tag = f" S{snum}"
        elif season.lower() not in short_name.lower():
            season_tag = f" {season}"
    title_part = f"{short_name}{season_tag}"
    if len(title_part) > 26:
        title_part = title_part[:23].rstrip() + "..."
    status_icon = "🟢" if ev.get("status") == "running" else "🟡"
    end_str = format_short_date(ev.get("end_at"))
    end_lbl = t(lang, "ends_label")
    return f"{status_icon} {title_part} • {end_lbl} {end_str}"


def _resolve_landing_url(ev: dict[str, Any], det: dict[str, Any]) -> str:
    extra = det.get("extra_json") or {}
    landing = str(extra.get("landing_url") or "").strip()
    if landing:
        return landing
    return str(ev.get("official_url") or "").strip()


def _format_probe_summary_block(probe: EventIdProbeResult, lang: str) -> str:
    ranked_str = (
        f"{int(probe.ranked_total):,}"
        if probe.ranked_total is not None
        else t(lang, "not_published")
    )
    top_vol_str = (
        format_usd_amount(probe.top_volume)
        if probe.top_volume is not None
        else t(lang, "not_published")
    )
    upd_str = (
        format_utc_dhaka(probe.binance_updated_at, lang)
        if probe.binance_updated_at is not None
        else t(lang, "not_published")
    )
    return t(
        lang,
        "evid_probe_summary_block",
        ranked=escape(ranked_str),
        top_vol=escape(top_vol_str),
        updated=escape(upd_str),
    )


def _format_wrong_reason(probe: EventIdProbeResult, lang: str) -> str:
    key = f"evid_reason_{probe.reason_code}"
    detail = escape(probe.reason_detail or "unknown")
    return t(lang, key, detail=detail)


def _format_probe_warnings(probe: EventIdProbeResult, lang: str) -> str:
    lines: list[str] = []
    for code, detail in probe.warnings:
        key = f"evid_warn_{code}"
        lines.append(f"• {t(lang, key, detail=escape(detail or ''))}")
    return "\n".join(lines)


async def _collect_known_main_ids(
    db: Any, exclude_event_id: str
) -> dict[int, str]:
    """Collect Main resourceIds already configured on active AND recently ended Spot Tournament events."""
    known: dict[int, str] = {}
    if hasattr(db, "list_spot_events_for_event_id_setup"):
        for ev, det in await db.list_spot_events_for_event_id_setup("en"):
            if str(ev.get("id")) == str(exclude_event_id):
                continue
            rid = extract_resource_id_from_event(ev, det)
            if rid is not None:
                known[rid] = (det.get("short_title") or det.get("title") or "Other Spot Event")[:40]
    if hasattr(db, "list_recently_ended_spot_events"):
        try:
            ended_rows = await db.list_recently_ended_spot_events(within_hours=24 * 60)
            for ev in ended_rows:
                ev_id = str(ev.get("id") or "")
                if not ev_id or ev_id == str(exclude_event_id):
                    continue
                det = await db.get_event_detail(ev_id, "en") if hasattr(db, "get_event_detail") else {}
                rid = extract_resource_id_from_event(ev, det)
                if rid is not None and rid not in known:
                    known[rid] = ((det or {}).get("short_title") or (det or {}).get("title") or "Ended Spot Event")[:40]
        except Exception as exc:  # noqa: BLE001
            logger.debug("Ended Spot Event ID check skipped: %s", type(exc).__name__)
    return known


async def _show_event_id_setup_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    page: int = 0,
    prefix_note: str | None = None,
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    missing, configured = await _split_spot_events_by_event_id(db, lang)
    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {
        back_lbl: {"action": "adm_menu"},
        panel_lbl: {"action": "adm_menu"},
    }

    if missing:
        raw_pairs = [
            (_format_evid_button_label(ev, det, lang), str(ev["id"]))
            for ev, det in missing
        ]
        unique_pairs = make_unique_button_labels(raw_pairs)
        total_pages = max(
            1, (len(unique_pairs) + EVENT_ID_EVENTS_PER_PAGE - 1) // EVENT_ID_EVENTS_PER_PAGE
        )
        page = max(0, min(page, total_pages - 1))
        page_items = unique_pairs[
            page * EVENT_ID_EVENTS_PER_PAGE : (page + 1) * EVENT_ID_EVENTS_PER_PAGE
        ]

        for lbl, ev_id in page_items:
            rows.append([lbl])
            bmap[lbl] = {"action": "adm_evid_open", "event_id": ev_id, "return_to": "list"}

        if total_pages > 1:
            nav: list[str] = []
            if page > 0:
                p_lbl = t(lang, "btn_prev_page")
                nav.append(p_lbl)
                bmap[p_lbl] = {"action": "adm_evid_list", "page": page - 1}
            if page + 1 < total_pages:
                n_lbl = t(lang, "btn_next_page")
                nav.append(n_lbl)
                bmap[n_lbl] = {"action": "adm_evid_list", "page": page + 1}
            if nav:
                rows.append(nav)

        text = t(
            lang,
            "evid_list_missing_header",
            count=len(missing),
            count_bn=to_bn_digits(len(missing)),
        )
        if total_pages > 1:
            text += f"\n(Page {page + 1}/{total_pages})"
    elif configured:
        checkers = context.bot_data.get("checkers") or {}
        lb_chk = checkers.get("leaderboard")
        summary_lines: list[str] = []
        raw_pairs = []
        for ev, det, rid in configured:
            ev_id = str(ev["id"])
            extra = det.get("extra_json") or {}
            verified_flag = extra.get("leaderboard_resource_id_verified", True)
            v_badge = "✅" if verified_flag else "⚠️ Unverified"
            meta = (
                lb_chk.get_last_fetch_meta(ev_id)
                if lb_chk is not None and hasattr(lb_chk, "get_last_fetch_meta")
                else None
            )
            if meta:
                fetch_status = f"{meta.get('status', '-')} ({str(meta.get('last_fetch_at', ''))[:19]} UTC)"
            elif isinstance(extra.get("leaderboard_after_1000"), dict):
                a1 = extra["leaderboard_after_1000"]
                fetch_status = f"saved (ranked={a1.get('ranked_total', '?')})"
            else:
                fetch_status = "not fetched yet"
            short_t = (det.get("short_title") or det.get("title") or "Event")[:34]
            summary_lines.append(
                f"• <b>{escape(short_t)}</b> — ID <code>{rid}</code> {v_badge} | "
                f"<i>{escape(fetch_status)}</i>"
            )
            raw_pairs.append((_format_evid_button_label(ev, det, lang), ev_id))

        unique_pairs = make_unique_button_labels(raw_pairs)
        total_pages = max(
            1, (len(unique_pairs) + EVENT_ID_EVENTS_PER_PAGE - 1) // EVENT_ID_EVENTS_PER_PAGE
        )
        page = max(0, min(page, total_pages - 1))
        page_items = unique_pairs[
            page * EVENT_ID_EVENTS_PER_PAGE : (page + 1) * EVENT_ID_EVENTS_PER_PAGE
        ]
        for lbl, ev_id in page_items:
            rows.append([lbl])
            bmap[lbl] = {"action": "adm_evid_open", "event_id": ev_id, "return_to": "list"}

        if total_pages > 1:
            nav = []
            if page > 0:
                p_lbl = t(lang, "btn_prev_page")
                nav.append(p_lbl)
                bmap[p_lbl] = {"action": "adm_evid_list", "page": page - 1}
            if page + 1 < total_pages:
                n_lbl = t(lang, "btn_next_page")
                nav.append(n_lbl)
                bmap[n_lbl] = {"action": "adm_evid_list", "page": page + 1}
            if nav:
                rows.append(nav)

        page_summary_lines = summary_lines[
            page * EVENT_ID_EVENTS_PER_PAGE : (page + 1) * EVENT_ID_EVENTS_PER_PAGE
        ]
        text = t(
            lang,
            "evid_list_all_set_header",
            events_summary="\n".join(page_summary_lines),
        )
        if total_pages > 1:
            text += f"\n(Page {page + 1}/{total_pages})"
    else:
        text = t(lang, "evid_list_no_spot_events")

    rows.append([back_lbl, panel_lbl])
    if prefix_note:
        text = f"{prefix_note}\n\n{text}"

    await show_screen(
        update,
        context,
        screen="adm_evid_list",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"page": page, "missing_count": len(missing)},
    )


async def _show_event_id_entry(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    *,
    return_to: str = "list",
    prefix_note: str | None = None,
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    pair = await db.get_event_with_detail(event_id, lang)
    if not pair:
        await _show_event_id_setup_list(
            update, context, prefix_note=t(lang, "evid_stale_notice")
        )
        return

    ev, det = pair
    extra = det.get("extra_json") or {}
    cur_rid = extract_resource_id_from_event(ev, det)
    if cur_rid is None:
        current_status = t(lang, "evid_status_not_set")
    elif extra.get("leaderboard_resource_id_verified", True):
        current_status = t(lang, "evid_status_verified", rid=cur_rid)
    else:
        current_status = t(lang, "evid_status_unverified", rid=cur_rid)

    landing_url = _resolve_landing_url(ev, det)
    text = t(
        lang,
        "evid_entry_prompt",
        title=escape(det.get("title") or det.get("short_title") or "Spot Tournament"),
        landing_url=escape(landing_url),
        current_status=current_status,
    )
    if prefix_note:
        text = f"{prefix_note}\n\n{text}"

    guide_lbl = t(lang, "btn_evid_guide")
    back_lbl = t(lang, "btn_back")
    cancel_lbl = t(lang, "btn_cancel")
    back_action = (
        {"action": "adm_ev", "event_id": event_id}
        if return_to == "event_actions"
        else {"action": "adm_evid_list", "page": 0}
    )

    await show_screen(
        update,
        context,
        screen="adm_evid_input",
        text=text,
        rows=[[guide_lbl], [back_lbl, cancel_lbl]],
        button_map={
            guide_lbl: {"action": "adm_evid_guide", "event_id": event_id, "return_to": return_to},
            back_lbl: back_action,
            cancel_lbl: {"action": "adm_menu"},
        },
        lang=lang,
        state_json={"event_id": str(event_id), "return_to": return_to},
    )


async def _show_event_id_guide(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    *,
    return_to: str = "list",
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    pair = await db.get_event_with_detail(event_id, lang)
    if not pair:
        await _show_event_id_setup_list(
            update, context, prefix_note=t(lang, "evid_stale_notice")
        )
        return

    ev, det = pair
    landing_url = _resolve_landing_url(ev, det)
    text = t(
        lang,
        "evid_full_guide",
        title=escape(det.get("title") or det.get("short_title") or "Spot Tournament"),
        landing_url=escape(landing_url),
    )

    enter_lbl = t(lang, "btn_evid_enter_now")
    back_lbl = t(lang, "btn_back")
    cancel_lbl = t(lang, "btn_cancel")
    await show_screen(
        update,
        context,
        screen="adm_evid_guide",
        text=text,
        rows=[[enter_lbl], [back_lbl, cancel_lbl]],
        button_map={
            enter_lbl: {"action": "adm_evid_open", "event_id": event_id, "return_to": return_to},
            back_lbl: {"action": "adm_evid_open", "event_id": event_id, "return_to": return_to},
            cancel_lbl: {"action": "adm_menu"},
        },
        lang=lang,
        state_json={"event_id": str(event_id), "return_to": return_to},
    )


async def _event_id_receive_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    state = session.get("state_json") or {}
    event_id = str(state.get("event_id") or "")
    return_to = str(state.get("return_to") or "list")
    if not event_id:
        await _show_event_id_setup_list(
            update, context, prefix_note=t(lang, "evid_stale_notice")
        )
        return

    raw = sanitize_text(update.effective_message.text, max_length=64, allow_newlines=False)
    rid, fmt_err = validate_event_id_format(raw)
    if fmt_err is not None or rid is None:
        await db.log_audit(
            user_id,
            "event_id_attempt",
            event_id,
            {"outcome": "invalid_format", "reason": fmt_err or "invalid"},
        )
        err_key = f"evid_bad_format_{fmt_err or 'not_digits'}"
        await _show_event_id_entry(
            update,
            context,
            event_id,
            return_to=return_to,
            prefix_note=t(lang, err_key),
        )
        return

    await _run_event_id_probe_and_render(
        update, context, event_id, rid, return_to=return_to
    )


async def _event_id_retry_probe(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    action_obj: dict[str, Any],
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    state = session.get("state_json") or {}
    if (
        session.get("screen") != "adm_evid_blocked"
        or state.get("token") != action_obj.get("token")
        or str(state.get("event_id")) != str(action_obj.get("event_id"))
        or int(state.get("resource_id") or 0) != int(action_obj.get("resource_id") or -1)
    ):
        await _show_event_id_setup_list(
            update, context, prefix_note=t(lang, "evid_stale_notice")
        )
        return

    await _run_event_id_probe_and_render(
        update,
        context,
        str(state["event_id"]),
        int(state["resource_id"]),
        return_to=str(state.get("return_to") or "list"),
    )


async def _run_event_id_probe_and_render(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    rid: int,
    *,
    return_to: str = "list",
) -> None:
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id)
    pair = await db.get_event_with_detail(event_id, lang)
    if not pair:
        await _show_event_id_setup_list(
            update, context, prefix_note=t(lang, "evid_stale_notice")
        )
        return

    ev, det = pair
    title = det.get("title") or det.get("short_title") or "Spot Tournament"

    if update.effective_message is not None:
        try:
            await send_transient_screen(
                update,
                context,
                t(lang, "evid_probing", rid=rid),
                parse_mode=ParseMode.HTML,
            )
        except Exception:  # noqa: BLE001
            pass

    checkers = context.bot_data.get("checkers") or {}
    lb_chk = checkers.get("leaderboard")
    known_main_ids = await _collect_known_main_ids(db, event_id)

    if lb_chk is not None and hasattr(lb_chk, "probe_resource_id"):
        probe = await lb_chk.probe_resource_id(
            rid, ev, det, known_main_ids=known_main_ids
        )
    else:
        probe = EventIdProbeResult(
            outcome="blocked",
            resource_id=rid,
            reason_code="probe_blocked",
            reason_detail="leaderboard checker unavailable",
        )

    probe_summary_dict = {
        "outcome": probe.outcome,
        "reason_code": probe.reason_code,
        "warnings": probe.warning_codes,
        "ranked_total": probe.ranked_total,
        "top_volume": str(probe.top_volume) if probe.top_volume is not None else None,
        "binance_updated_at": (
            probe.binance_updated_at.astimezone(timezone.utc).isoformat()
            if probe.binance_updated_at is not None
            else None
        ),
        "http_status": probe.http_status,
    }
    await db.log_audit(
        user_id,
        "event_id_attempt",
        event_id,
        {"resource_id": rid, **probe_summary_dict},
    )

    try_lbl = t(lang, "btn_evid_try_another")
    guide_lbl = t(lang, "btn_evid_guide")
    back_lbl = t(lang, "btn_back")
    cancel_lbl = t(lang, "btn_cancel")
    back_action = (
        {"action": "adm_ev", "event_id": event_id}
        if return_to == "event_actions"
        else {"action": "adm_evid_list", "page": 0}
    )

    if probe.outcome == "wrong":
        reason_text = _format_wrong_reason(probe, lang)
        text = t(lang, "evid_wrong_id", reason=reason_text)
        await show_screen(
            update,
            context,
            screen="adm_evid_wrong",
            text=text,
            rows=[[try_lbl], [guide_lbl], [back_lbl, cancel_lbl]],
            button_map={
                try_lbl: {"action": "adm_evid_open", "event_id": event_id, "return_to": return_to},
                guide_lbl: {"action": "adm_evid_guide", "event_id": event_id, "return_to": return_to},
                back_lbl: back_action,
                cancel_lbl: {"action": "adm_menu"},
            },
            lang=lang,
            state_json={"event_id": event_id, "return_to": return_to},
        )
        return

    token = uuid.uuid4().hex[:12]

    if probe.outcome == "warning":
        save_unv_lbl = t(lang, "btn_evid_save_unverified")
        text = t(
            lang,
            "evid_warning_screen",
            warnings_block=_format_probe_warnings(probe, lang),
            title=escape(title),
            rid=rid,
            probe_summary=_format_probe_summary_block(probe, lang),
        )
        await show_screen(
            update,
            context,
            screen="adm_evid_warning",
            text=text,
            rows=[[try_lbl, guide_lbl], [save_unv_lbl], [back_lbl, cancel_lbl]],
            button_map={
                try_lbl: {"action": "adm_evid_open", "event_id": event_id, "return_to": return_to},
                guide_lbl: {"action": "adm_evid_guide", "event_id": event_id, "return_to": return_to},
                save_unv_lbl: {
                    "action": "adm_evid_save_unverified",
                    "event_id": event_id,
                    "resource_id": rid,
                    "token": token,
                    "return_to": return_to,
                },
                back_lbl: back_action,
                cancel_lbl: {"action": "adm_menu"},
            },
            lang=lang,
            state_json={
                "pending": "event_id_unverified",
                "event_id": event_id,
                "resource_id": rid,
                "token": token,
                "return_to": return_to,
                "probe_summary": probe_summary_dict,
            },
            ttl_seconds=600,
        )
        return

    if probe.outcome == "blocked":
        retry_lbl = t(lang, "btn_evid_retry_probe")
        save_unv_lbl = t(lang, "btn_evid_save_unverified")
        text = t(
            lang,
            "evid_blocked_screen",
            title=escape(title),
            rid=rid,
            detail=escape(probe.reason_detail or "network/rate-limit"),
        )
        await show_screen(
            update,
            context,
            screen="adm_evid_blocked",
            text=text,
            rows=[[retry_lbl], [save_unv_lbl], [back_lbl, cancel_lbl]],
            button_map={
                retry_lbl: {
                    "action": "adm_evid_retry_probe",
                    "event_id": event_id,
                    "resource_id": rid,
                    "token": token,
                    "return_to": return_to,
                },
                save_unv_lbl: {
                    "action": "adm_evid_save_unverified",
                    "event_id": event_id,
                    "resource_id": rid,
                    "token": token,
                    "return_to": return_to,
                },
                back_lbl: back_action,
                cancel_lbl: {"action": "adm_menu"},
            },
            lang=lang,
            state_json={
                "pending": "event_id_blocked",
                "event_id": event_id,
                "resource_id": rid,
                "token": token,
                "return_to": return_to,
                "probe_summary": probe_summary_dict,
            },
            ttl_seconds=600,
        )
        return

    # Valid probe -> show honest summary and ask owner/admin to confirm before final save
    confirm_lbl = t(lang, "btn_evid_confirm_save")
    text = t(
        lang,
        "evid_confirm_screen",
        title=escape(title),
        rid=rid,
        probe_summary=_format_probe_summary_block(probe, lang),
    )
    await show_screen(
        update,
        context,
        screen="adm_evid_confirm",
        text=text,
        rows=[[confirm_lbl], [try_lbl, cancel_lbl]],
        button_map={
            confirm_lbl: {
                "action": "adm_evid_confirm",
                "event_id": event_id,
                "resource_id": rid,
                "token": token,
                "return_to": return_to,
            },
            try_lbl: {"action": "adm_evid_open", "event_id": event_id, "return_to": return_to},
            cancel_lbl: back_action,
        },
        lang=lang,
        state_json={
            "pending": "event_id_confirm",
            "event_id": event_id,
            "resource_id": rid,
            "token": token,
            "return_to": return_to,
            "probe_summary": probe_summary_dict,
        },
        ttl_seconds=600,
    )


async def _event_id_confirm_save(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    action_obj: dict[str, Any],
    *,
    verified: bool,
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_admin(context, user_id):
        await show_main_menu(update, context)
        return

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    state = session.get("state_json") or {}
    expected_screens = ("adm_evid_confirm",) if verified else ("adm_evid_warning", "adm_evid_blocked")
    if (
        session.get("screen") not in expected_screens
        or not state.get("token")
        or state.get("token") != action_obj.get("token")
        or str(state.get("event_id")) != str(action_obj.get("event_id"))
        or int(state.get("resource_id") or 0) != int(action_obj.get("resource_id") or -1)
    ):
        await _show_event_id_setup_list(
            update, context, prefix_note=t(lang, "evid_stale_notice")
        )
        return

    event_id = str(state["event_id"])
    rid = int(state["resource_id"])
    event_service = context.bot_data["event_service"]
    ok, msg = await event_service.admin_save_event_id(
        admin_id=user_id,
        event_id=event_id,
        resource_id=rid,
        verified=verified,
        override=(not verified),
        probe_summary=state.get("probe_summary"),
    )
    if not ok:
        await _show_event_id_setup_list(
            update, context, prefix_note=f"❌ {escape(msg)}"
        )
        return

    pair = await db.get_event_with_detail(event_id, lang)
    ev, det = pair if pair else (await db.get_event(event_id), {})
    title = (det or {}).get("title") or (det or {}).get("short_title") or "Spot Tournament"

    lb_summary_lines: list[str] = []
    checkers = context.bot_data.get("checkers") or {}
    lb_chk = checkers.get("leaderboard")
    if verified and ev and lb_chk is not None and hasattr(lb_chk, "manual_update_event"):
        res = await lb_chk.manual_update_event(ev, bypass_cooldown=True)
        status = res.get("status")
        if status in ("updated", "unchanged"):
            _invalidate_event_cache(context, event_id, ev.get("subcategory_id"))
            det_fresh = (
                await db.get_event_detail(event_id, lang)
                or await db.get_event_detail(event_id, "en")
                or det
                or {}
            )
            pool_amt, token_sym, cap = extract_proportional_tier(det_fresh, ev)
            ranked = res.get("ranked_total")
            a1000_cnt = res.get("after_1000_count")
            a1000_vol = res.get("after_1000_total_volume")
            if ranked is not None:
                if a1000_cnt and a1000_vol and a1000_vol > 0:
                    lb_summary_lines.append(
                        f"• <b>{t(lang, 'label_after_1000')}:</b> "
                        f"{escape(t(lang, 'spot_after_1000_users', count=f'{int(a1000_cnt):,}'))}"
                        f"{escape(t(lang, 'spot_ranked_suffix', ranked=f'{int(ranked):,}'))}"
                    )
                    lb_summary_lines.append(
                        f"• <b>{t(lang, 'label_after_1000_volume')}:</b> {escape(format_usd_amount(a1000_vol))}"
                    )
                    r1001_v = res.get("rank_1001_volume")
                    if r1001_v is not None:
                        lb_summary_lines.append(f"• <b>Rank 1,001 volume:</b> {escape(format_usd_amount(r1001_v))}")
                    if pool_amt is not None and pool_amt > 0 and token_sym:
                        per_1000 = (pool_amt / a1000_vol) * Decimal("1000")
                        price_service = context.bot_data.get("price_service")
                        p_quote = (
                            price_service.get_cached_quote(token_sym)
                            if price_service is not None
                            else None
                        )
                        val_str = format_per_1000_reward_text(
                            per_1000,
                            str(token_sym),
                            cap_per_user=cap,
                            price_quote=p_quote,
                            include_cap_usd=True,
                        )
                        lb_summary_lines.append(
                            f"• <b>{t(lang, 'label_per_1000_volume')}:</b> {escape(val_str)}"
                        )
                        if (
                            p_quote is not None
                            and not p_quote.is_stable
                            and not p_quote.is_stale
                            and p_quote.price_usdt > 0
                        ):
                            p_time = escape(format_dhaka_time_short(p_quote.fetched_at, lang))
                            src_part = (
                                f" • {escape(format_price_source_label(p_quote.source))}"
                                if p_quote.source
                                else ""
                            )
                            lb_summary_lines.append(
                                f"• <b>{escape(p_quote.token)} price:</b> "
                                f"{escape(format_usd_value(p_quote.price_usdt))} ({p_time}{src_part})"
                            )
                else:
                    lb_summary_lines.append(
                        f"• <b>{t(lang, 'label_after_1000')}:</b> "
                        f"{escape(t(lang, 'spot_under_1000_notice', ranked=f'{int(ranked):,}'))}"
                    )
            pages = int(res.get("pages_fetched") or 0)
            dur = float(res.get("duration_seconds") or 0.0)
            lb_summary_lines.append(f"• Pages: <b>{pages}</b> | Duration: <b>{dur:.2f}s</b>")
        else:
            lb_summary_lines.append(
                f"• <i>{escape(t(lang, 'lb_update_failed'))}</i>"
            )

    remaining_missing, _ = await _split_spot_events_by_event_id(db, lang)
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}

    if remaining_missing:
        next_ev, next_det = remaining_missing[0]
        next_short = (next_det.get("short_title") or next_det.get("title") or "Event")[:28].strip()
        next_lbl = t(lang, "btn_evid_next_missing", short_title=next_short)
        rows.append([next_lbl])
        bmap[next_lbl] = {
            "action": "adm_evid_open",
            "event_id": str(next_ev["id"]),
            "return_to": "list",
        }
        next_note = t(
            lang,
            "evid_remaining_prompt",
            remaining=len(remaining_missing),
            remaining_bn=to_bn_digits(len(remaining_missing)),
        )
    else:
        next_note = t(lang, "evid_all_remaining_done")

    setup_list_lbl = _event_id_home_button_label(lang, len(remaining_missing))
    panel_lbl = t(lang, "btn_admin_panel")
    rows.append([setup_list_lbl])
    rows.append([panel_lbl])
    bmap[setup_list_lbl] = {"action": "adm_evid_list", "page": 0}
    bmap[panel_lbl] = {"action": "adm_menu"}

    if verified:
        text = t(
            lang,
            "evid_saved_verified_summary",
            title=escape(title),
            rid=rid,
            lb_summary="\n".join(lb_summary_lines),
            next_note=next_note,
        )
    else:
        text = t(
            lang,
            "evid_saved_unverified_summary",
            title=escape(title),
            rid=rid,
            next_note=next_note,
        )

    await show_screen(
        update,
        context,
        screen="adm_evid_done",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"event_id": event_id, "resource_id": rid},
    )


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
    cache = context.bot_data.get("cache")
    lang = await _get_admin_lang(db, user_id)
    scanner = context.bot_data.get("scanner")
    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")
    cancel_scan_lbl = t(lang, "btn_cancel_scan")
    done_rows = [[back_lbl, panel_lbl]]
    done_bmap = {back_lbl: {"action": "adm_menu"}, panel_lbl: {"action": "adm_menu"}}

    if scanner is None:
        await show_screen(
            update,
            context,
            screen="adm_scan_done",
            text="Scanner service is not initialized.",
            rows=done_rows,
            button_map=done_bmap,
            lang=lang,
        )
        return

    if scanner.is_running:
        running_bmap = {
            cancel_scan_lbl: {"action": "adm_scan_cancel"},
            back_lbl: {"action": "adm_menu"},
            panel_lbl: {"action": "adm_menu"},
        }
        await show_screen(
            update,
            context,
            screen="adm_scan_running",
            text=t(lang, "scan_already_running"),
            rows=[[cancel_scan_lbl], [back_lbl, panel_lbl]],
            button_map=running_bmap,
            lang=lang,
        )
        return

    rem_cd = (
        scanner.cooldown_remaining_seconds()
        if hasattr(scanner, "cooldown_remaining_seconds")
        else 0
    )
    if rem_cd > 0:
        await show_screen(
            update,
            context,
            screen="adm_scan_done",
            text=t(lang, "scan_cooldown", seconds=rem_cd),
            rows=done_rows,
            button_map=done_bmap,
            lang=lang,
        )
        return

    chat_id = (
        update.effective_chat.id
        if getattr(update, "effective_chat", None) is not None
        else user_id
    )
    started_text = t(lang, "scan_progress_start") + t(lang, "scan_progress_cancel_hint")
    started_msg_holder: dict[str, Any] = {"msg": None, "mid": None}
    last_progress_text = started_text
    last_edit_mono = time.monotonic()

    async def _on_progress(progress_payload: dict[str, Any]) -> None:
        nonlocal last_progress_text, last_edit_mono
        pmsg = started_msg_holder.get("msg")
        bot = getattr(context, "bot", None)
        pmid = started_msg_holder.get("mid")
        if pmsg is None and (bot is None or pmid is None):
            return
        new_text = format_scan_progress(progress_payload, lang) + t(
            lang, "scan_progress_cancel_hint"
        )
        if not new_text or new_text == last_progress_text:
            return
        stage = str(progress_payload.get("stage") or "")
        now_m = time.monotonic()
        if stage not in ("validating", "live_data") and (now_m - last_edit_mono) < 1.5:
            return
        try:
            if pmsg is not None and hasattr(pmsg, "edit_text"):
                await pmsg.edit_text(
                    text=new_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            elif bot is not None and pmid is not None and hasattr(bot, "edit_message_text"):
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=pmid,
                    text=new_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            last_progress_text = new_text
            last_edit_mono = now_m
        except Exception:  # noqa: BLE001
            pass

    async def _on_complete(report: Any, exc: BaseException | None) -> None:
        if exc is not None or report is None:
            logger.warning("Owner full scan unexpected failure: %s", exc)
            summary_text = (
                "❌ <b>ওনার ফুল স্ক্যান ব্যর্থ হয়েছে</b>\nআগের কোনো ইভেন্ট বদলানো হয়নি — পরে আবার চেষ্টা করুন।"
                if lang == "bn"
                else "❌ <b>Owner Full Scan Failed</b>\nExisting events are untouched — please try again later."
            )
        else:
            summary_text = format_scan_summary(report, lang)

        bot = getattr(context, "bot", None)
        if bot is None or not hasattr(bot, "send_message"):
            return

        # Keep active keyboard responsive if owner is still viewing adm_scan_running
        send_markup = None
        try:
            cur_sess = await load_user_session(db, user_id, cache)
            if cur_sess and cur_sess.get("screen") == "adm_scan_running":
                send_markup = build_reply_keyboard(done_rows)
                await db.save_user_session(
                    user_id,
                    screen="adm_scan_done",
                    language=lang,
                    button_map=done_bmap,
                    keyboard_rows=done_rows,
                    state_json=cur_sess.get("state_json") or {},
                )
                if cache is not None:
                    cache.invalidate_session(user_id)
        except Exception:  # noqa: BLE001
            send_markup = None

        try:
            final_msg = await bot.send_message(
                chat_id=chat_id,
                text=summary_text,
                parse_mode=ParseMode.HTML,
                reply_markup=send_markup,
                disable_web_page_preview=True,
            )
            mark_protected_notification_message(chat_id, final_msg)
        except Exception as send_exc:  # noqa: BLE001
            logger.warning("Owner scan final summary send failed: %s", type(send_exc).__name__)

    if hasattr(scanner, "start_background_scan"):
        running_bmap = {
            cancel_scan_lbl: {"action": "adm_scan_cancel"},
            back_lbl: {"action": "adm_menu"},
            panel_lbl: {"action": "adm_menu"},
        }
        sent_started = await show_screen(
            update,
            context,
            screen="adm_scan_running",
            text=started_text,
            rows=[[cancel_scan_lbl], [back_lbl, panel_lbl]],
            button_map=running_bmap,
            lang=lang,
        )
        started_msg_holder["msg"] = sent_started
        started_msg_holder["mid"] = mark_protected_notification_message(chat_id, sent_started)

        started, imm_report, _task = scanner.start_background_scan(
            owner_id=user_id,
            on_progress=_on_progress,
            on_complete=_on_complete,
        )
        if not started:
            imm_text = format_scan_summary(imm_report, lang) if imm_report is not None else t(lang, "scan_already_running")
            await show_screen(
                update,
                context,
                screen="adm_scan_done",
                text=imm_text,
                rows=done_rows,
                button_map=done_bmap,
                lang=lang,
            )
        return

    # Fallback for custom mock scanners without start_background_scan
    try:
        report = await scanner.run_full_scan(owner_id=user_id, on_progress=_on_progress)
        summary_text = format_scan_summary(report, lang)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Owner full scan unexpected failure: %s", exc)
        summary_text = (
            "❌ <b>ওনার ফুল স্ক্যান ব্যর্থ হয়েছে</b>\nআগের কোনো ইভেন্ট বদলানো হয়নি — পরে আবার চেষ্টা করুন।"
            if lang == "bn"
            else "❌ <b>Owner Full Scan Failed</b>\nExisting events are untouched — please try again later."
        )
    sent_done = await show_screen(
        update,
        context,
        screen="adm_scan_done",
        text=summary_text,
        rows=done_rows,
        button_map=done_bmap,
        lang=lang,
    )
    mark_protected_notification_message(chat_id, sent_done)


async def _owner_scan_cancel(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    user_id = update.effective_user.id
    if not await _is_live_owner(context, user_id):
        await _reply_owner_only(update, context, {"action": "adm_menu"})
        return
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, user_id)
    scanner = context.bot_data.get("scanner")
    did_cancel = bool(
        scanner is not None and hasattr(scanner, "request_cancel") and scanner.request_cancel()
    )
    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")
    await show_screen(
        update,
        context,
        screen="adm_scan_done",
        text=t(lang, "scan_cancelling") if did_cancel else t(lang, "scan_nothing_to_cancel"),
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
        if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", uname):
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
        user_row = await db.get_user_by_username(uname)
        if user_row:
            target_id = int(user_row["id"])
            target_username = user_row.get("username") or uname
        else:
            try:
                chat = await context.bot.get_chat(f"@{uname}")
                chat_type = str(getattr(chat, "type", "") or "").lower()
                if chat_type != "private" or int(chat.id) <= 0:
                    raise ValueError(f"Non-private chat resolved for @{uname}: type={chat_type}")
                target_id = int(chat.id)
                target_username = chat.username or uname
            except Exception as exc:  # noqa: BLE001
                logger.info("Admin target lookup failed for @%s: %s", uname, type(exc).__name__)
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
    rate_limiter = context.bot_data.get("rate_limiter")
    if rate_limiter is not None and hasattr(rate_limiter, "clear_user"):
        rate_limiter.clear_user(target_uid)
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
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    *,
    return_to: str = "ev",
    category_key: str | None = None,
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
        bmap[lbl] = {
            "action": "adm_edit_field",
            "event_id": event_id,
            "field": fkey,
            "return_to": return_to,
            "category_key": category_key,
        }
        if len(pair_row) == 2:
            rows.append(pair_row)
            pair_row = []
    if pair_row:
        rows.append(pair_row)

    back_lbl = t(lang, "btn_back")
    cancel_lbl = t(lang, "btn_cancel")
    rows.append([back_lbl, cancel_lbl])
    ret_act = (
        {"action": "adm_rev_complete", "event_id": event_id, "category_key": category_key}
        if return_to == "rev_complete"
        else {"action": "adm_ev", "event_id": event_id}
    )
    bmap[back_lbl] = ret_act
    bmap[cancel_lbl] = ret_act

    await show_screen(
        update,
        context,
        screen="adm_edit_field",
        text=t(lang, "admin_edit_pick_field"),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"event_id": event_id, "return_to": return_to, "category_key": category_key},
    )


async def _edit_after_field_picked(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    fkey: str,
    *,
    return_to: str = "ev",
    category_key: str | None = None,
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, update.effective_user.id)
    if fkey == "leaderboard_resource_id":
        await _show_event_id_entry(
            update, context, event_id, return_to="event_actions"
        )
        return
    if fkey in SHARED_EDIT_FIELDS or (return_to == "rev_complete" and fkey in _REVIEW_SHARED_EXTRA_FIELDS):
        await _edit_prompt_value(
            update,
            context,
            event_id,
            fkey,
            None,
            return_to=return_to,
            category_key=category_key,
        )
        return

    bn_lbl = "বাংলা (BN)"
    en_lbl = "English (EN)"
    back_lbl = t(lang, "btn_back")
    cancel_lbl = t(lang, "btn_cancel")
    cancel_act = (
        {"action": "adm_rev_complete", "event_id": event_id, "category_key": category_key}
        if return_to == "rev_complete"
        else {"action": "adm_ev", "event_id": event_id}
    )
    await show_screen(
        update,
        context,
        screen="adm_edit_lang",
        text=t(lang, "admin_edit_pick_lang", field=fkey),
        rows=[[bn_lbl, en_lbl], [back_lbl, cancel_lbl]],
        button_map={
            bn_lbl: {
                "action": "adm_edit_lang",
                "event_id": event_id,
                "field": fkey,
                "lang": "bn",
                "return_to": return_to,
                "category_key": category_key,
            },
            en_lbl: {
                "action": "adm_edit_lang",
                "event_id": event_id,
                "field": fkey,
                "lang": "en",
                "return_to": return_to,
                "category_key": category_key,
            },
            back_lbl: {
                "action": "adm_rev_complete" if return_to == "rev_complete" else "adm_edit_start",
                "event_id": event_id,
                "return_to": return_to,
                "category_key": category_key,
            },
            cancel_lbl: cancel_act,
        },
        lang=lang,
        state_json={
            "event_id": event_id,
            "field": fkey,
            "return_to": return_to,
            "category_key": category_key,
        },
    )


async def _edit_prompt_value(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    fkey: str,
    target_lang: str | None,
    *,
    return_to: str = "ev",
    category_key: str | None = None,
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
    back_act = (
        {"action": "adm_rev_complete", "event_id": event_id, "category_key": category_key}
        if return_to == "rev_complete"
        else {"action": "adm_edit_start", "event_id": event_id}
    )
    cancel_act = (
        {"action": "adm_rev_complete", "event_id": event_id, "category_key": category_key}
        if return_to == "rev_complete"
        else {"action": "adm_ev", "event_id": event_id}
    )
    await show_screen(
        update,
        context,
        screen="adm_edit_value",
        text=t(
            lang, "admin_edit_send_value", field=fkey, lang_label=lang_label, hint=hint
        ),
        rows=[[back_lbl, cancel_lbl]],
        button_map={
            back_lbl: back_act,
            cancel_lbl: cancel_act,
        },
        lang=lang,
        state_json={
            "event_id": event_id,
            "field": fkey,
            "target_lang": target_lang,
            "return_to": return_to,
            "category_key": category_key,
        },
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

    if not raw:
        await send_transient_screen(
            update,
            context,
            "❌ Value cannot be empty. Please send a valid value or tap Cancel.",
            parse_mode=ParseMode.HTML,
        )
        return

    parsed_val: Any = raw
    if fkey in ("start_at", "end_at"):
        dt = parse_admin_utc_datetime(raw)
        if not dt:
            await send_transient_screen(
                update, context, t(lang, "wiz_bad_date"), parse_mode=ParseMode.HTML
            )
            return
        parsed_val = dt
    elif fkey == "rank_table":
        rows = parse_rank_table_lines(raw)
        if not rows:
            await send_transient_screen(
                update,
                context,
                "No valid rows found. Use format: <code>1st | 4 BNB</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        parsed_val = rows
    elif fkey == "pairs":
        parsed_val = [p.strip().upper() for p in raw.split(",") if p.strip()]
        if not parsed_val:
            await send_transient_screen(
                update,
                context,
                "❌ Please enter at least one trading pair (e.g. <code>ETH/USDC, BNB/USDT</code>).",
                parse_mode=ParseMode.HTML,
            )
            return
    elif fkey == "quests":
        parsed_val = [
            {"action": ln.strip(), "verification": "Verified in Binance Wallet"}
            for ln in raw.splitlines()
            if ln.strip()
        ]
        if not parsed_val:
            await send_transient_screen(
                update,
                context,
                "❌ Please enter at least one quest line.",
                parse_mode=ParseMode.HTML,
            )
            return

    ok, msg = await event_service.admin_edit_field(
        admin_id=user_id,
        event_id=event_id,
        field_name=fkey,
        language=target_lang,
        new_value=parsed_val,
    )
    if not ok:
        await send_transient_screen(
            update, context, f"❌ {escape(msg)}", parse_mode=ParseMode.HTML
        )
        return

    lang_label = "All" if target_lang is None else ("বাংলা" if target_lang == "bn" else "English")
    note = t(lang, "admin_edit_saved", field=fkey, lang_label=lang_label)
    if state.get("return_to") == "rev_complete":
        await _show_review_complete_screen(
            update,
            context,
            event_id,
            category_key=state.get("category_key"),
            prefix_note=note,
        )
        return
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
        await send_transient_screen(
            update, context, t(lang, "admin_after_1000_bad_input"), parse_mode=ParseMode.HTML
        )
        return

    try:
        cnt = int(parts[0].replace(",", "").strip())
        vol_str = parts[1].replace(",", "").replace("$", "").strip()
        vol_dec = Decimal(vol_str)
        ranked_total = int(parts[2].replace(",", "").strip()) if len(parts) == 3 else None
    except Exception:  # noqa: BLE001
        await send_transient_screen(
            update, context, t(lang, "admin_after_1000_bad_input"), parse_mode=ParseMode.HTML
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
        await send_transient_screen(
            update, context, f"❌ {escape(msg)}", parse_mode=ParseMode.HTML
        )
        return

    per_1000_part = ""
    if summary.get("reward_per_1000") is not None and summary.get("token"):
        tok = str(summary["token"])
        price_service = context.bot_data.get("price_service")
        p_quote = price_service.get_cached_quote(tok) if price_service is not None else None
        val_str = format_per_1000_reward_text(
            summary["reward_per_1000"],
            tok,
            cap_per_user=summary.get("cap_per_user"),
            price_quote=p_quote,
            include_cap_usd=True,
        )
        per_1000_part = f" ({val_str})"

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
    gemini = context.bot_data.get("gemini")
    gemini_line = ""
    if gemini is not None and hasattr(gemini, "status_summary"):
        g_sum = gemini.status_summary()
        g_cfg = "yes" if g_sum.get("configured") else "no"
        g_model = escape(str(g_sum.get("model") or "-"))
        g_ok = (
            escape(format_utc_dhaka(g_sum["last_success_at"], lang))
            if g_sum.get("last_success_at")
            else "-"
        )
        g_err = (
            escape(format_utc_dhaka(g_sum["last_error_at"], lang))
            if g_sum.get("last_error_at")
            else "-"
        )
        gemini_line = (
            f"<b>Gemini:</b> configured=<code>{g_cfg}</code> (<code>{g_model}</code>) | "
            f"ok={g_ok} | err={g_err}\n"
        )
    else:
        gemini_line = "<b>Gemini:</b> configured=<code>no</code>\n"

    checkers_block = (
        f"<b>Last Error:</b> {last_err}\n"
        + gemini_line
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
    gemini = context.bot_data.get("gemini")
    gemini_status = (
        gemini.status_summary()
        if (gemini is not None and hasattr(gemini, "status_summary"))
        else {"configured": False, "model": None, "last_success_at": None, "last_error_at": None}
    )
    filename, content_bytes, included_count, truncated = format_error_logs_txt_report(
        entries,
        summary=summary,
        total_in_db=total,
        max_entries=capped_limit,
        redactor=redactor,
        gemini_status=gemini_status,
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
    lang = await _get_admin_lang(db, user_id)
    gemini = context.bot_data.get("gemini")
    if gemini is None or not getattr(gemini, "enabled", False):
        if gemini is not None and hasattr(gemini, "record_not_configured"):
            failure = await gemini.record_not_configured("explain")
            note = escape(format_gemini_failure_message(failure, lang))
        else:
            note = escape(t(lang, "gemini_err_not_configured"))
        await _show_error_logs_list(update, context, prefix_note=note)
        return
    entries, _ = await db.list_error_logs(filter_key="all", limit=1, offset=0)
    if not entries:
        await _show_error_logs_list(update, context, prefix_note="ℹ️ No error logs found.")
        return
    latest = entries[0]
    exp = await gemini.explain_error_log_bn(latest, admin_id=user_id)
    if exp is None:
        failure = gemini.get_last_failure("explain") if hasattr(gemini, "get_last_failure") else None
        note = escape(
            format_gemini_failure_message(
                failure, lang, model=getattr(gemini, "model", "")
            )
        )
        await _show_error_logs_list(update, context, prefix_note=note)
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
            delete_user_message=False,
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
            delete_user_message=False,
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
            delete_user_message=False,
        )
        return
    wiz["end_at"] = dt
    if is_event_already_ended(dt):
        wiz["ended_confirmed"] = False
        token = uuid.uuid4().hex[:12]
        cancel_lbl = t(lang, "btn_wiz_ended_cancel")
        confirm_lbl = t(lang, "btn_wiz_ended_confirm")
        await show_screen(
            update,
            context,
            screen="wiz_confirm_ended",
            text=t(lang, "wiz_ended_warn", end_time=escape(format_utc_dhaka(dt, lang))),
            rows=[[cancel_lbl], [confirm_lbl]],
            button_map={
                cancel_lbl: {"action": "wiz_ended_cancel"},
                confirm_lbl: {"action": "wiz_ended_confirm", "token": token},
            },
            lang=lang,
            state_json={
                "wiz": _serialize_wiz(wiz),
                "pending": "wiz_ended_confirm",
                "token": token,
                "after": "step_8",
            },
        )
        return
    wiz["ended_confirmed"] = False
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


async def _wiz_confirm_ended(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    action_obj: dict[str, Any],
) -> None:
    """Rule 8: Handle explicit admin confirmation to add an already-ended event."""
    db = context.bot_data["db"]
    user_id = update.effective_user.id
    lang = await _get_admin_lang(db, user_id, cache=context.bot_data.get("cache"))
    state = session.get("state_json") or {}
    if (
        session.get("screen") != "wiz_confirm_ended"
        or state.get("pending") != "wiz_ended_confirm"
        or state.get("token") != action_obj.get("token")
    ):
        await show_admin_menu(update, context, prefix_note=t(lang, "wiz_cancelled"))
        return

    wiz = _deserialize_wiz(dict(state.get("wiz") or {}))
    wiz["ended_confirmed"] = True
    if state.get("after") == "publish":
        event_service = context.bot_data["event_service"]
        cand = _build_candidate_from_wiz(wiz)
        val = validate_event_candidate(cand, allow_ended=True)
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
        event_row, action = await event_service.ingest_candidate(
            cand, allow_ended=True, notify=True
        )
        if event_row:
            await db.log_audit(
                user_id,
                "manual_add_event",
                str(event_row["id"]),
                {"action": action, "title_en": wiz["title_en"], "confirmed_ended": True},
            )
        await show_admin_menu(update, context, prefix_note=t(lang, "wiz_published"))
        return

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
            delete_user_message=False,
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
        rank_parts = re.split(r"ranks\s*:", raw, maxsplit=1, flags=re.IGNORECASE)
        rank_section = rank_parts[1] if len(rank_parts) == 2 else ""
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
                    actual=escape(f"{total_sum} {wiz['prize_token']}"),
                    expected=escape(str(wiz["prize_pool_text"])),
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
            delete_user_message=False,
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
    price_quote = None
    price_service = context.bot_data.get("price_service")
    if price_service is not None:
        tok = None
        if fake_ev.get("event_type") == "spot_tournament":
            _, prop_tok, _ = extract_proportional_tier(det, fake_ev)
            tok = prop_tok or fake_ev.get("prize_token")
        elif fake_ev.get("event_type") in ("alpha_trading", "alpha_points", "booster", "defi", "pre_tge"):
            extra_adm = (det or {}).get("extra_json") or {}
            tok = extra_adm.get("token") or extra_adm.get("raise_asset") or fake_ev.get("prize_token")
        if tok:
            if hasattr(price_service, "resolve_reward_quote"):
                price_quote = await price_service.resolve_reward_quote(
                    str(tok), surface="admin_wiz_preview", market_data=context.bot_data.get("market_data")
                )
            else:
                price_quote = price_service.get_cached_quote(str(tok))
    preview_text = render_event_detail(
        fake_ev,
        det,
        preview_lang,
        price_quote=price_quote,
        show_price_unavailable=(price_service is not None),
    )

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
    allow_ended = bool(wiz.get("ended_confirmed"))

    if not allow_ended and is_event_already_ended(cand.end_at):
        token = uuid.uuid4().hex[:12]
        cancel_lbl = t(lang, "btn_wiz_ended_cancel")
        confirm_lbl = t(lang, "btn_wiz_ended_confirm")
        await show_screen(
            update,
            context,
            screen="wiz_confirm_ended",
            text=t(lang, "wiz_ended_warn", end_time=escape(format_utc_dhaka(cand.end_at, lang))),
            rows=[[cancel_lbl], [confirm_lbl]],
            button_map={
                cancel_lbl: {"action": "wiz_ended_cancel"},
                confirm_lbl: {"action": "wiz_ended_confirm", "token": token},
            },
            lang=lang,
            state_json={
                "wiz": _serialize_wiz(wiz),
                "pending": "wiz_ended_confirm",
                "token": token,
                "after": "publish",
            },
        )
        return

    val = validate_event_candidate(cand, allow_ended=allow_ended)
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

    event_row, action = await event_service.ingest_candidate(
        cand, allow_ended=allow_ended, notify=True
    )
    if event_row:
        await db.log_audit(
            user_id,
            "manual_add_event",
            str(event_row["id"]),
            {"action": action, "title_en": wiz["title_en"], "confirmed_ended": allow_ended},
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


async def _show_admin_feature_control(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    prefix_note: str | None = None,
) -> None:
    """Owner/Admin Feature Free/Premium control screen listing all 10 features + affected user count."""
    db = context.bot_data["db"]
    sub_svc = context.bot_data.get("subscription_service")
    lang = await _get_admin_lang(db, update.effective_user.id, cache=context.bot_data.get("cache"))
    if sub_svc is None or not hasattr(sub_svc, "get_controlled_features_status"):
        await show_admin_menu(update, context, prefix_note="⚠️ Subscription service unavailable.")
        return

    items = await sub_svc.get_controlled_features_status(bypass_cache=True)
    affected = int(items[0]["affected_users"]) if items else 0
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for item in items:
        fname = item["name_bn"] if lang == "bn" else item["name_en"]
        is_free = bool(item["is_free"])
        badge = "🔓 Free" if is_free else "🔒 Premium"
        lbl = f"{badge} • {fname}"
        rows.append([lbl])
        bmap[lbl] = {
            "action": "adm_feat_ask",
            "feature": item["key"],
            "target_free": not is_free,
        }

    back_lbl = t(lang, "btn_back")
    panel_lbl = t(lang, "btn_admin_panel")
    rows.append([back_lbl, panel_lbl])
    bmap[back_lbl] = {"action": "adm_menu"}
    bmap[panel_lbl] = {"action": "adm_menu"}

    body = t(
        lang,
        "admin_feat_header",
        affected=to_bn_digits(affected) if lang == "bn" else str(affected),
    )
    if prefix_note:
        body = f"{prefix_note}\n\n{body}"
    await show_screen(
        update,
        context,
        screen="adm_feat_list",
        text=body,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def _show_admin_feature_confirm(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    feature_key: str,
    target_free: bool,
) -> None:
    """Confirmation step before changing a feature between Free and Premium."""
    from bot.services.subscription import CONTROLLED_FEATURE_MAP

    db = context.bot_data["db"]
    sub_svc = context.bot_data.get("subscription_service")
    lang = await _get_admin_lang(db, update.effective_user.id, cache=context.bot_data.get("cache"))
    spec = CONTROLLED_FEATURE_MAP.get(feature_key)
    if spec is None or sub_svc is None:
        await _show_admin_feature_control(update, context)
        return

    affected = await sub_svc.count_affected_users_for_feature_toggle()
    fname = spec["name_bn"] if lang == "bn" else spec["name_en"]
    from_state = "🔓 Free" if not target_free else "🔒 Premium"
    to_state = "🔓 Free" if target_free else "🔒 Premium"
    if lang == "bn":
        preview = f"🔓 {fname} এখন Free" if target_free else f"🔒 {fname} এখন Premium"
    else:
        preview = f"🔓 {fname} is now Free" if target_free else f"🔒 {fname} is now Premium"

    confirm_lbl = t(lang, "btn_admin_feat_confirm")
    cancel_lbl = t(lang, "btn_cancel")
    rows = [[confirm_lbl], [cancel_lbl]]
    bmap = {
        confirm_lbl: {
            "action": "adm_feat_apply",
            "feature": feature_key,
            "target_free": bool(target_free),
        },
        cancel_lbl: {"action": "adm_feat_list"},
    }
    text = t(
        lang,
        "admin_feat_confirm",
        feature=escape(fname),
        from_state=from_state,
        to_state=to_state,
        affected=to_bn_digits(affected) if lang == "bn" else str(affected),
        preview=escape(preview),
    )
    await show_screen(
        update,
        context,
        screen="adm_feat_confirm",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def _apply_admin_feature_toggle(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    feature_key: str,
    target_free: bool,
) -> None:
    """Execute confirmed feature toggle, audit log, instant cache invalidation & broadcast."""
    from bot.services.subscription import CONTROLLED_FEATURE_MAP

    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    sub_svc = context.bot_data.get("subscription_service")
    uid = int(update.effective_user.id)
    role = await resolve_user_role(context, uid, update=update)
    lang = await _get_admin_lang(db, uid, cache=cache)
    spec = CONTROLLED_FEATURE_MAP.get(feature_key)
    if spec is None or sub_svc is None:
        await _show_admin_feature_control(update, context)
        return

    res = await sub_svc.toggle_feature_access(
        feature_key,
        bool(target_free),
        actor_id=uid,
        actor_role=role,
        confirmed=True,
        cache=cache,
    )
    fname = spec["name_bn"] if lang == "bn" else spec["name_en"]
    to_state = "🔓 Free" if target_free else "🔒 Premium"
    if not res.get("changed"):
        note = t(lang, "admin_feat_noop")
    else:
        note = t(
            lang,
            "admin_feat_done",
            feature=escape(fname),
            to_state=to_state,
            sent=to_bn_digits(res["sent"]) if lang == "bn" else str(res["sent"]),
            skipped=to_bn_digits(res["skipped"]) if lang == "bn" else str(res["skipped"]),
            failed=to_bn_digits(res["failed"]) if lang == "bn" else str(res["failed"]),
        )
    await _show_admin_feature_control(update, context, prefix_note=note)


# ------------------------------------------------------------------
# BME Advisor Admin Controls (v2.2.0)
# ------------------------------------------------------------------
async def _show_admin_advisor_panel(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    prefix_note: str | None = None,
) -> None:
    from bot.services.advisor_engine import dhaka_today

    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    user_id = int(update.effective_user.id)
    lang = await _get_admin_lang(db, user_id, cache=cache)
    cfg = await db.get_advisor_settings()
    stats = await db.get_advisor_stats_for_date(dhaka_today())
    gem = context.bot_data.get("gemini")
    gem_sum = gem.status_summary() if gem is not None and hasattr(gem, "status_summary") else {}

    en_flag = bool(cfg.get("advisor_enabled", True))
    free_lim = int(cfg.get("free_daily_limit", 3))
    prem_lim = int(cfg.get("premium_daily_limit", 50))
    keys_cfg = int(gem_sum.get("keys_configured", 0))
    rot_today = int(gem_sum.get("rotations_today", 0))
    slot_lines: list[str] = []
    for sl in (gem_sum.get("slots") or [])[:5]:
        slot_lines.append(f"  • Slot {sl.get('slot')}: {sl.get('status')}")

    parts: list[str] = []
    if prefix_note:
        parts.append(escape(prefix_note))
        parts.append("")
    parts.append("🤖 <b>BME Advisor Admin</b>")
    parts.append(f"• Status: <b>{'ON ✅' if en_flag else 'OFF ⏸️'}</b>")
    parts.append(f"• Free daily limit: <b>{free_lim}/day</b>")
    parts.append(f"• Premium daily limit: <b>{prem_lim}/day</b>")
    parts.append(f"• Today questions: <b>{stats.get('total_questions', 0)}</b> (Watches: {stats.get('active_watches', 0)})")
    parts.append(f"• Gemini keys configured: <b>{keys_cfg}</b> · Rotations today: <b>{rot_today}</b>")
    if slot_lines:
        parts.extend(slot_lines)

    tgl_lbl = "⏸️ Disable Advisor" if en_flag else "▶️ Enable Advisor"
    free_lbl = f"🎚 Free Limit ({free_lim})"
    prem_lbl = f"💎 Premium Limit ({prem_lim})"
    pins_lbl = "📌 Pin / Hide Trending"
    reset_lbl = "🧹 Reset Trending"
    chat_lbl = "💬 Open Advisor Chat"
    back_lbl = t(lang, "common_back")

    rows = [
        [tgl_lbl],
        [free_lbl, prem_lbl],
        [pins_lbl, reset_lbl],
        [chat_lbl],
        [back_lbl],
    ]
    bmap = {
        tgl_lbl: {"action": "adm_advisor_toggle"},
        free_lbl: {"action": "adm_advisor_limit_ask", "tier": "free"},
        prem_lbl: {"action": "adm_advisor_limit_ask", "tier": "premium"},
        pins_lbl: {"action": "adm_advisor_pins"},
        reset_lbl: {"action": "adm_advisor_reset_trending"},
        chat_lbl: {"action": "adv_home"},
        back_lbl: {"action": "adm_menu"},
    }
    await show_screen(
        update,
        context,
        screen="adm_advisor_home",
        text="\n".join(parts),
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def _admin_advisor_toggle_enabled(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    db = context.bot_data["db"]
    user_id = int(update.effective_user.id)
    role = await resolve_user_role(context, user_id, update=update)
    cur = await db.get_advisor_settings()
    old_v = bool(cur.get("advisor_enabled", True))
    new_v = not old_v
    await db.update_advisor_settings(advisor_enabled=new_v, updated_by=user_id)
    await db.log_audit(user_id, "advisor_toggle_enabled", None, {"old": old_v, "new": new_v})
    await db.log_advisor_action(
        user_id,
        role,
        "admin_toggle_advisor",
        parameters={"advisor_enabled": new_v},
        before_value=str(old_v),
        after_value=str(new_v),
        surface="bot",
    )
    await _show_admin_advisor_panel(update, context, prefix_note=f"Advisor enabled -> {new_v}")


async def _admin_advisor_limit_ask(
    update: Update, context: ContextTypes.DEFAULT_TYPE, tier: str
) -> None:
    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, int(update.effective_user.id), cache=context.bot_data.get("cache"))
    t_norm = "free" if tier != "premium" else "premium"
    back_lbl = t(lang, "common_back")
    txt = f"Enter new <b>{t_norm.upper()}</b> daily Advisor limit (0 - 1000):"
    await show_screen(
        update,
        context,
        screen="adm_advisor_limit_input",
        text=txt,
        rows=[[back_lbl]],
        button_map={back_lbl: {"action": "adm_advisor_home"}},
        lang=lang,
        state_json={"tier": t_norm},
        ttl_seconds=600,
    )


async def _admin_advisor_limit_receive(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    db = context.bot_data["db"]
    user_id = int(update.effective_user.id)
    role = await resolve_user_role(context, user_id, update=update)
    tier = str((session.get("state_json") or {}).get("tier") or "free")
    raw = (update.effective_message.text or "").strip()
    try:
        val = int(raw)
    except ValueError:
        await _show_admin_advisor_panel(update, context, prefix_note="Invalid integer (must be 0-1000).")
        return
    if val < 0 or val > 1000:
        await _show_admin_advisor_panel(update, context, prefix_note="Limit must be between 0 and 1000.")
        return
    cur = await db.get_advisor_settings()
    if tier == "premium":
        old_v = int(cur.get("premium_daily_limit", 50))
        await db.update_advisor_settings(premium_daily_limit=val, updated_by=user_id)
    else:
        old_v = int(cur.get("free_daily_limit", 3))
        await db.update_advisor_settings(free_daily_limit=val, updated_by=user_id)
    await db.log_audit(user_id, "advisor_limit_change", None, {"tier": tier, "old": old_v, "new": val})
    await db.log_advisor_action(
        user_id,
        role,
        "admin_set_limit",
        target=tier,
        parameters={tier: val},
        before_value=str(old_v),
        after_value=str(val),
        surface="bot",
    )
    await _show_admin_advisor_panel(update, context, prefix_note=f"Updated {tier} limit: {old_v} -> {val}")


async def _admin_advisor_reset_trending(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    db = context.bot_data["db"]
    user_id = int(update.effective_user.id)
    role = await resolve_user_role(context, user_id, update=update)
    await db.reset_advisor_trending_counts(also_clear_pins=False)
    await db.log_audit(user_id, "advisor_reset_trending", None, {})
    await db.log_advisor_action(user_id, role, "admin_reset_trending", surface="bot")
    await _show_admin_advisor_panel(update, context, prefix_note="Trending counters reset.")


async def _admin_advisor_pins_screen(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    from bot.services.advisor_engine import _RECOMMENDED_CATALOG

    db = context.bot_data["db"]
    lang = await _get_admin_lang(db, int(update.effective_user.id), cache=context.bot_data.get("cache"))
    pins = {str(r["question_type"]): r for r in await db.get_advisor_recommended_pins()}
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for qt, meta in list(_RECOMMENDED_CATALOG.items())[:6]:
        row = pins.get(qt) or {}
        is_pin = bool(row.get("pinned"))
        is_hid = bool(row.get("hidden"))
        p_lbl = f"{'📌 Unpin' if is_pin else '📍 Pin'}: {qt}"
        h_lbl = f"{'👁 Show' if is_hid else '🚫 Hide'}: {qt}"
        rows.append([p_lbl, h_lbl])
        bmap[p_lbl] = {"action": "adm_advisor_pin_toggle", "qt": qt, "mode": "pin"}
        bmap[h_lbl] = {"action": "adm_advisor_pin_toggle", "qt": qt, "mode": "hide"}
    back_lbl = t(lang, "common_back")
    rows.append([back_lbl])
    bmap[back_lbl] = {"action": "adm_advisor_home"}
    await show_screen(
        update,
        context,
        screen="adm_advisor_pins",
        text="📌 <b>Recommended Questions — Pin / Hide</b>",
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def _admin_advisor_pin_toggle(
    update: Update, context: ContextTypes.DEFAULT_TYPE, qt: str, mode: str
) -> None:
    db = context.bot_data["db"]
    user_id = int(update.effective_user.id)
    pins = {str(r["question_type"]): r for r in await db.get_advisor_recommended_pins()}
    cur = pins.get(qt) or {}
    if mode == "pin":
        await db.set_advisor_recommended_pin(qt, pinned=not bool(cur.get("pinned")), updated_by=user_id)
    else:
        await db.set_advisor_recommended_pin(qt, hidden=not bool(cur.get("hidden")), updated_by=user_id)
    await db.log_audit(user_id, "advisor_pin_toggle", None, {"question_type": qt, "mode": mode})
    await _admin_advisor_pins_screen(update, context)


def register_admin_handlers(app: Application) -> None:
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("done", done_command))
