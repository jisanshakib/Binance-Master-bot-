"""Telegram Reply-Keyboard handlers for BME Advisor (v2.2.0)."""

from __future__ import annotations

import asyncio
from html import escape
import logging
import time
import uuid
from typing import Any

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from bot.handlers.start import (
    check_premium_access_or_prompt,
    get_cached_user,
    show_language_choice,
    show_main_menu,
)
from bot.i18n import normalize_lang, t
from bot.security import resolve_user_role
from bot.services.advisor_engine import AdvisorEngine, AdvisorResponse
from bot.ui import load_user_session, show_screen

logger = logging.getLogger(__name__)

ADVISOR_INPUT_SCREENS = frozenset({"advisor_home", "advisor_clarify", "advisor_confirm"})


def get_or_build_advisor_engine(context: ContextTypes.DEFAULT_TYPE) -> AdvisorEngine:
    eng = context.bot_data.get("advisor_engine")
    if isinstance(eng, AdvisorEngine):
        return eng
    settings = context.bot_data.get("settings")
    owner_id = int(settings.owner_telegram_id) if settings and getattr(settings, "owner_telegram_id", None) else None
    eng = AdvisorEngine(
        db=context.bot_data["db"],
        gemini=context.bot_data.get("gemini"),
        market_data=context.bot_data.get("market_data"),
        price_service=context.bot_data.get("price_service"),
        subscription_service=context.bot_data.get("subscription_service"),
        event_service=context.bot_data.get("event_service"),
        notifier=context.bot_data.get("notifier"),
        cache=context.bot_data.get("cache"),
        error_log=context.bot_data.get("error_log"),
        owner_telegram_id=owner_id,
    )
    context.bot_data["advisor_engine"] = eng
    return eng


async def _exit_target_action(context: ContextTypes.DEFAULT_TYPE, user_id: int, update: Update) -> str:
    role = await resolve_user_role(context, user_id, update=update)
    return "adm_menu" if role in ("owner", "admin") else "main_menu"


def _format_card_html(resp: AdvisorResponse, lang: str) -> str:
    parts: list[str] = []
    if resp.title:
        badge = f" [{escape(resp.badge)}]" if resp.badge else ""
        parts.append(f"🤖 <b>{escape(resp.title)}</b>{badge}")
    if resp.subtitle:
        parts.append(f"<i>{escape(resp.subtitle)}</i>")
    if resp.rows:
        parts.append("")
        for r in resp.rows:
            parts.append(f"• {escape(str(r.get('label', '')))}: <b>{escape(str(r.get('value', '')))}</b>")
    if resp.body_text:
        if resp.kind == "chart":
            # Chart caption already contains HTML markup safely formatted in engine
            return resp.body_text
        parts.append("")
        parts.append(escape(resp.body_text))
    if resp.footnote:
        parts.append("")
        parts.append(f"<i>{escape(resp.footnote)}</i>")
    rem_line = (
        f"<i>আজকের বাকি প্রশ্ন: {resp.remaining}/{resp.daily_limit}</i>"
        if lang == "bn"
        else f"<i>Remaining today: {resp.remaining}/{resp.daily_limit}</i>"
    )
    parts.append(rem_line)
    return "\n".join(parts)[:3900]


async def show_advisor_home(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    prefix_note: str | None = None,
) -> None:
    if not update.effective_user:
        return
    user_id = update.effective_user.id
    user = await get_cached_user(context, user_id)
    if not user or not user.get("language"):
        await show_language_choice(update, context)
        return
    lang = normalize_lang(user["language"])
    role = await resolve_user_role(context, user_id, update=update)
    if role not in ("owner", "admin"):
        if not await check_premium_access_or_prompt(update, context, "bme_advisor", role=role):
            return

    eng = get_or_build_advisor_engine(context)
    session = await load_user_session(context.bot_data["db"], user_id, cache=context.bot_data.get("cache"))
    sess_id = ((session or {}).get("state_json") or {}).get("advisor_session_id") or uuid.uuid4().hex[:16]
    bundle = await eng.get_session_bundle(user_id, surface="bot", session_id=sess_id, lang_hint=lang)
    quota = bundle["quota"]
    rec = bundle["recommended"]

    if not quota["advisor_enabled"]:
        note = (
            "অ্যাডমিন সাময়িকভাবে BME Advisor বন্ধ রেখেছেন।"
            if lang == "bn"
            else "BME Advisor is temporarily paused by an admin."
        )
        if role in ("owner", "admin"):
            from bot.handlers import admin as admin_handlers
            await admin_handlers.show_admin_menu(update, context, prefix_note=note)
        else:
            await show_main_menu(update, context, lang=lang, prefix_note=note, role=role)
        return

    rem, lim = quota["remaining"], quota["daily_limit"]
    tr_badge = " · 🔥 TRENDING" if rec.get("show_trending_badge") else ""
    lines: list[str] = []
    if prefix_note:
        lines.append(escape(prefix_note))
        lines.append("")
    if lang == "bn":
        lines.append(f"🤖 <b>BME Advisor · Online</b> ({rem}/{lim})")
        lines.append(f"<b>{escape(rec['title'])}</b>{tr_badge}")
        lines.append(f"<i>{escape(rec['subtitle'])}</i>\n")
        for it in rec["items"]:
            lines.append(f"{it['index']}. {escape(it['label'])}")
        lines.append("\nনিচের প্রশ্নগুলোতে ট্যাপ করুন অথবা সরাসরি আপনার প্রশ্ন লিখুন (শুধু লেখা)।")
    else:
        lines.append(f"🤖 <b>BME Advisor · Online</b> ({rem}/{lim})")
        lines.append(f"<b>{escape(rec['title'])}</b>{tr_badge}")
        lines.append(f"<i>{escape(rec['subtitle'])}</i>\n")
        for it in rec["items"]:
            lines.append(f"{it['index']}. {escape(it['label'])}")
        lines.append("\nTap any quick question below or type your own (text only).")

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for it in rec["items"]:
        lbl = f"{it['index']}. {it['label']}"
        rows.append([lbl])
        bmap[lbl] = {"action": "adv_rec", "prompt": it["prompt"]}

    alerts_lbl = "🔔 Alerts / Watch" if lang == "en" else "🔔 আমার Alerts / Watch"
    events_lbl = "📅 My Events" if lang == "en" else "📅 আমার Events"
    exit_lbl = t(lang, "common_back") if role in ("owner", "admin") else t(lang, "common_home")
    rows.append([alerts_lbl, events_lbl])
    rows.append([exit_lbl])
    bmap[alerts_lbl] = {"action": "adv_my_alerts"}
    bmap[events_lbl] = {"action": "adv_my_events"}
    bmap[exit_lbl] = {"action": "adv_exit"}

    await show_screen(
        update,
        context,
        screen="advisor_home",
        text="\n".join(lines),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"advisor_session_id": sess_id},
    )


async def _render_advisor_response(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    resp: AdvisorResponse,
    lang: str,
    sess_id: str,
) -> None:
    user_id = update.effective_user.id
    role = await resolve_user_role(context, user_id, update=update)
    exit_lbl = t(lang, "common_back") if role in ("owner", "admin") else t(lang, "common_home")
    home_lbl = "🤖 Advisor" if lang == "en" else "🤖 Advisor মেনু"

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    screen = "advisor_home"

    if resp.kind == "clarify" and resp.options:
        screen = "advisor_clarify"
        for opt in resp.options:
            lbl = str(opt.get("label") or "")
            if lbl:
                rows.append([lbl])
                bmap[lbl] = {
                    "action": "adv_clarify",
                    "token": opt.get("token"),
                    "choice_index": int(opt.get("choice_index", 0)),
                }
        rows.append([home_lbl, exit_lbl])
    elif resp.kind == "confirm" and resp.confirm_action:
        screen = "advisor_confirm"
        ca = resp.confirm_action
        y_lbl = f"✅ {ca['confirm_label']}"
        n_lbl = f"❌ {ca['cancel_label']}"
        rows.append([y_lbl, n_lbl])
        rows.append([home_lbl, exit_lbl])
        bmap[y_lbl] = {"action": "adv_confirm", "token": ca["token"], "confirmed": True}
        bmap[n_lbl] = {"action": "adv_confirm", "token": ca["token"], "confirmed": False}
    else:
        if resp.follow_up_chips:
            chip_row: list[str] = []
            for ch in resp.follow_up_chips[:2]:
                chip_row.append(ch)
                bmap[ch] = {"action": "adv_rec", "prompt": ch}
            rows.append(chip_row)
        rows.append([home_lbl, exit_lbl])

    bmap[home_lbl] = {"action": "adv_home"}
    bmap[exit_lbl] = {"action": "adv_exit"}

    text_html = _format_card_html(resp, lang)
    png_bytes = resp.chart.get("png_bytes") if isinstance(resp.chart, dict) else None
    t_send0 = time.monotonic()
    await show_screen(
        update,
        context,
        screen=screen,
        text=text_html,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"advisor_session_id": sess_id},
        photo_bytes=png_bytes if isinstance(png_bytes, (bytes, bytearray)) else None,
    )
    send_ms = max(0.0, (time.monotonic() - t_send0) * 1000.0)
    logger.info(
        "advisor_bot_render screen=%s kind=%s ok=%s send_ms=%.1f",
        screen,
        resp.kind,
        resp.ok,
        send_ms,
    )


async def _send_advisor_error_recovery(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    lang: str,
    sess_id: str,
    exc: BaseException,
    action_label: str,
) -> None:
    """Record redacted Advisor error and render an honest recoverable message with working Advisor buttons."""
    error_log = context.bot_data.get("error_log") if hasattr(context, "bot_data") else None
    log_id: str | None = None
    if error_log is not None:
        try:
            entry = await error_log.log(
                severity="ERROR",
                component="advisor",
                error_type=type(exc).__name__,
                message=f"Advisor handler '{action_label}' failed: {exc}",
                exc=exc,
                bot_action="returned safe Advisor error message and preserved keyboard",
            )
            log_id = (entry or {}).get("log_id") if isinstance(entry, dict) else None
        except Exception:  # noqa: BLE001
            pass
    uid = update.effective_user.id if update.effective_user else 0
    role = await resolve_user_role(context, uid, update=update) if uid else "user"
    exit_lbl = t(lang, "common_back") if role in ("owner", "admin") else t(lang, "common_home")
    home_lbl = "🤖 Advisor" if lang == "en" else "🤖 Advisor মেনু"
    msg = (
        "দুঃখিত, BME Advisor এখন উত্তর দিতে সাময়িক সমস্যায় পড়েছে — আবার চেষ্টা করুন।"
        if lang == "bn"
        else "Sorry, BME Advisor hit a temporary issue answering that — please try again."
    )
    if log_id:
        msg += f"\n🆔 <code>{escape(str(log_id))}</code>"
    await show_screen(
        update,
        context,
        screen="advisor_home",
        text=f"🤖 <b>BME Advisor</b>\n\n{msg}",
        rows=[[home_lbl, exit_lbl]],
        button_map={
            home_lbl: {"action": "adv_home"},
            exit_lbl: {"action": "adv_exit"},
        },
        lang=lang,
        state_json={"advisor_session_id": sess_id},
    )


async def handle_advisor_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    action_obj: dict[str, Any],
) -> None:
    if not update.effective_user:
        return
    user_id = update.effective_user.id
    user = await get_cached_user(context, user_id) or {}
    lang = normalize_lang(user.get("language") or "en")
    eng = get_or_build_advisor_engine(context)
    sess_id = ((session or {}).get("state_json") or {}).get("advisor_session_id") or uuid.uuid4().hex[:16]
    act = str(action_obj.get("action") or "")

    if act == "adv_exit":
        await eng.close_session(user_id, session_id=sess_id)
        role = await resolve_user_role(context, user_id, update=update)
        if role in ("owner", "admin"):
            from bot.handlers import admin as admin_handlers
            await admin_handlers.show_admin_menu(update, context)
        else:
            await show_main_menu(update, context, lang=lang, role=role)
        return

    if act == "adv_home":
        await show_advisor_home(update, context)
        return

    try:
        if act == "adv_rec":
            prompt = str(action_obj.get("prompt") or "")
            resp = await eng.process_message(
                user_id=user_id, text=prompt, surface="bot", session_id=sess_id, is_recommended=True
            )
            await _render_advisor_response(update, context, resp=resp, lang=lang, sess_id=sess_id)
            return

        if act == "adv_my_alerts":
            prompt = "আমার alert গুলো দেখাও" if lang == "bn" else "Show my alerts"
            resp = await eng.process_message(
                user_id=user_id, text=prompt, surface="bot", session_id=sess_id, is_recommended=True
            )
            await _render_advisor_response(update, context, resp=resp, lang=lang, sess_id=sess_id)
            return

        if act == "adv_my_events":
            prompt = "আমার ইভেন্ট দেখাও" if lang == "bn" else "Show my events"
            resp = await eng.process_message(
                user_id=user_id, text=prompt, surface="bot", session_id=sess_id, is_recommended=True
            )
            await _render_advisor_response(update, context, resp=resp, lang=lang, sess_id=sess_id)
            return

        if act == "adv_clarify":
            resp = await eng.resolve_clarification(
                user_id=user_id,
                token=str(action_obj.get("token") or ""),
                choice_index=int(action_obj.get("choice_index", 0)),
                surface="bot",
            )
            await _render_advisor_response(update, context, resp=resp, lang=lang, sess_id=sess_id)
            return

        if act == "adv_confirm":
            resp = await eng.resolve_confirmation(
                user_id=user_id,
                token=str(action_obj.get("token") or ""),
                confirmed=bool(action_obj.get("confirmed", False)),
                surface="bot",
            )
            await _render_advisor_response(update, context, resp=resp, lang=lang, sess_id=sess_id)
            return
    except Exception as exc:  # noqa: BLE001
        logger.warning("Advisor action '%s' failed cleanly: %s: %s", act, type(exc).__name__, exc)
        await _send_advisor_error_recovery(update, context, lang=lang, sess_id=sess_id, exc=exc, action_label=act)
        return

    await show_advisor_home(update, context)


async def handle_advisor_text_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
) -> None:
    if not update.effective_user or not update.effective_message:
        return
    user_id = update.effective_user.id
    text = (update.effective_message.text or "").strip()
    user = await get_cached_user(context, user_id) or {}
    lang = normalize_lang(user.get("language") or "en")
    eng = get_or_build_advisor_engine(context)
    sess_id = ((session or {}).get("state_json") or {}).get("advisor_session_id") or uuid.uuid4().hex[:16]
    typing_stop = asyncio.Event()
    typing_task: asyncio.Task[Any] | None = None
    async def _send_typing_once() -> None:
        chat_obj = getattr(update, "effective_chat", None)
        chat_id = getattr(chat_obj, "id", None)
        bot_obj = getattr(context, "bot", None)
        if bot_obj is not None and chat_id is not None and hasattr(bot_obj, "send_chat_action"):
            await bot_obj.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        elif chat_obj is not None and hasattr(chat_obj, "send_action"):
            await chat_obj.send_action(ChatAction.TYPING)

    if update.effective_chat is not None or getattr(context, "bot", None) is not None:
        try:
            await _send_typing_once()
        except Exception:  # noqa: BLE001
            pass

        async def _typing_keepalive() -> None:
            try:
                while not typing_stop.is_set():
                    await asyncio.sleep(4.0)
                    if typing_stop.is_set():
                        break
                    await _send_typing_once()
            except Exception:  # noqa: BLE001
                pass

        typing_task = asyncio.create_task(_typing_keepalive())
    try:
        resp = await eng.process_message(user_id=user_id, text=text, surface="bot", session_id=sess_id)
        await _render_advisor_response(update, context, resp=resp, lang=lang, sess_id=sess_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Advisor text input failed cleanly: %s: %s", type(exc).__name__, exc)
        await _send_advisor_error_recovery(update, context, lang=lang, sess_id=sess_id, exc=exc, action_label="text")
    finally:
        typing_stop.set()
        if typing_task is not None and not typing_task.done():
            typing_task.cancel()


async def handle_advisor_non_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Reject voice/audio/images cleanly inside Advisor with zero daily charge; redirect outside."""
    if not update.effective_user or not update.effective_message:
        return
    user_id = update.effective_user.id
    db = context.bot_data["db"]
    session = await load_user_session(db, user_id, cache=context.bot_data.get("cache"))
    user = await get_cached_user(context, user_id) or {}
    lang = normalize_lang(user.get("language") or "en")

    if session and session.get("screen") in ADVISOR_INPUT_SCREENS:
        eng = get_or_build_advisor_engine(context)
        resp = await eng.handle_non_text_input(user_id, lang=lang, surface="bot")
        sess_id = (session.get("state_json") or {}).get("advisor_session_id") or uuid.uuid4().hex[:16]
        await _render_advisor_response(update, context, resp=resp, lang=lang, sess_id=sess_id)
        return

    role = await resolve_user_role(context, user_id, update=update)
    if role in ("owner", "admin"):
        from bot.handlers import admin as admin_handlers
        await admin_handlers.show_admin_menu(update, context)
    else:
        await show_main_menu(update, context, lang=lang, role=role)


async def advisor_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_advisor_home(update, context)


def register_advisor_handlers(app: Application) -> None:
    app.add_handler(CommandHandler("advisor", advisor_command))
    app.add_handler(
        MessageHandler(
            filters.VOICE | filters.AUDIO | filters.PHOTO | filters.Document.ALL | filters.VIDEO | filters.Sticker.ALL,
            handle_advisor_non_text,
        ),
        group=9,
    )
