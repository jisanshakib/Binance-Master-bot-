"""Category -> Sub-category (paginated, cached) -> Event Detail -> Official Link / Leaderboard (Reply Keyboard)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, ContextTypes

from bot.checkers.leaderboard import extract_proportional_tier
from bot.formatting import (
    _render_leaderboard_block,
    escape,
    format_official_hyperlink,
    format_usd_amount,
    render_event_button_label,
    render_event_detail,
    render_event_join_guide_view,
)
from bot.handlers.start import (
    get_cached_categories,
    get_cached_user,
    show_language_choice,
    show_main_menu,
)
from bot.i18n import normalize_lang, t
from bot.ui import (
    build_reply_keyboard,
    make_unique_button_labels,
    send_html_reply_safe,
    show_screen,
)

logger = logging.getLogger(__name__)

EVENTS_PER_PAGE = 10


async def _get_user_lang_or_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> str | None:
    user = await get_cached_user(context, update.effective_user.id)
    if not user or not user.get("language"):
        await show_language_choice(update, context)
        return None
    return normalize_lang(user["language"])


async def _get_cached_subcategories(
    context: ContextTypes.DEFAULT_TYPE, category_id: int
) -> list[dict[str, Any]]:
    cache = context.bot_data.get("cache")
    if cache is not None:
        hit, cached = cache.get_subcategories(category_id)
        if hit and cached is not None:
            return cached
    db = context.bot_data["db"]
    rows = await db.list_subcategories(category_id)
    if cache is not None:
        cache.set_subcategories(category_id, rows)
    return rows


async def show_category(
    update: Update, context: ContextTypes.DEFAULT_TYPE, cat_id: int
) -> None:
    lang = await _get_user_lang_or_prompt(update, context)
    if not lang:
        return

    cats = await get_cached_categories(context)
    cat = next((c for c in cats if int(c["id"]) == cat_id), None)
    if not cat:
        await show_main_menu(update, context, lang=lang)
        return

    subcats = await _get_cached_subcategories(context, cat_id)
    cat_name = cat["name_bn"] if lang == "bn" else cat["name_en"]

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for sub in subcats:
        label = f"📌 {sub['name_bn'] if lang == 'bn' else sub['name_en']}"
        rows.append([label])
        bmap[label] = {"action": "sub", "subcategory_id": int(sub["id"]), "page": 0}

    back_lbl = t(lang, "btn_back")
    main_lbl = t(lang, "btn_main_menu")
    rows.append([back_lbl, main_lbl])
    bmap[back_lbl] = {"action": "main_menu"}
    bmap[main_lbl] = {"action": "main_menu"}

    await show_screen(
        update,
        context,
        screen="category",
        text=t(lang, "choose_subcategory", category=escape(cat_name)),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"category_id": cat_id},
    )


async def _trigger_subcategory_refresh(
    context: ContextTypes.DEFAULT_TYPE, subcat_key: str
) -> None:
    checkers: dict[str, Any] = context.bot_data.get("checkers") or {}
    tasks: list[Any] = []
    if subcat_key == "spot_trading_tournament":
        # Cache-first policy: NEVER fetch leaderboard HTTP on public user taps;
        # leaderboards update only on modest schedule, Owner Scan, or Admin Update Leaderboard.
        if "announcements" in checkers:
            tasks.append(checkers["announcements"].run_once())
    elif subcat_key == "defi_event":
        if "onchain" in checkers:
            tasks.append(checkers["onchain"].run_once())
        if "web3" in checkers:
            tasks.append(checkers["web3"].run_once())
    elif subcat_key == "booster_campaign":
        if "web3" in checkers:
            tasks.append(checkers["web3"].run_once())
    elif subcat_key in ("alpha_points_events", "alpha_trading_competition"):
        if "alpha" in checkers:
            tasks.append(checkers["alpha"].run_once())
        if "announcements" in checkers:
            tasks.append(checkers["announcements"].run_once())

    if tasks:
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout=8.0
            )
        except asyncio.TimeoutError:
            logger.debug("Subcategory live refresh timed out for %s; serving DB data", subcat_key)


async def show_subcategory(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    subcat_id: int,
    *,
    page: int = 0,
    is_refresh: bool = False,
) -> None:
    lang = await _get_user_lang_or_prompt(update, context)
    if not lang:
        return

    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")

    cached_bundle: dict[str, Any] | None = None
    if not is_refresh and cache is not None:
        hit, val = cache.get_event_list(subcat_id, lang)
        if hit and val is not None:
            cached_bundle = val

    if cached_bundle is None:
        sub = await db.get_subcategory(subcat_id)
        if not sub:
            await show_main_menu(update, context, lang=lang)
            return

        if is_refresh:
            if cache is not None:
                cache.event_lists.delete((subcat_id, "en"))
                cache.event_lists.delete((subcat_id, "bn"))
            await _trigger_subcategory_refresh(context, sub["key"])

        events = await db.list_visible_events_for_subcategory(subcat_id, lang)
        raw_pairs = [
            (render_event_button_label(ev, det, lang), str(ev["id"]))
            for ev, det in events
        ]
        # Guarantee unique labels on this screen mapped directly to exact event_id
        unique_pairs = make_unique_button_labels(raw_pairs)
        items = [{"id": ev_id, "label": lbl} for lbl, ev_id in unique_pairs]
        cached_bundle = {
            "sub_name": sub["name_bn"] if lang == "bn" else sub["name_en"],
            "category_id": int(sub["category_id"]),
            "items": items,
        }
        if cache is not None:
            cache.set_event_list(subcat_id, lang, cached_bundle)

    items = cached_bundle["items"]
    sub_name = cached_bundle["sub_name"]
    category_id = cached_bundle["category_id"]

    total_pages = max(1, (len(items) + EVENTS_PER_PAGE - 1) // EVENTS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start_idx = page * EVENTS_PER_PAGE
    page_items = items[start_idx : start_idx + EVENTS_PER_PAGE]

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for it in page_items:
        rows.append([it["label"]])
        bmap[it["label"]] = {"action": "ev", "event_id": it["id"]}

    if total_pages > 1:
        nav_row: list[str] = []
        if page > 0:
            prev_lbl = t(lang, "btn_prev_page")
            nav_row.append(prev_lbl)
            bmap[prev_lbl] = {
                "action": "sub",
                "subcategory_id": subcat_id,
                "page": page - 1,
            }
        if page + 1 < total_pages:
            next_lbl = t(lang, "btn_next_page")
            nav_row.append(next_lbl)
            bmap[next_lbl] = {
                "action": "sub",
                "subcategory_id": subcat_id,
                "page": page + 1,
            }
        if nav_row:
            rows.append(nav_row)

    ref_lbl = t(lang, "btn_refresh")
    back_lbl = t(lang, "btn_back")
    main_lbl = t(lang, "btn_main_menu")
    rows.append([ref_lbl, back_lbl])
    rows.append([main_lbl])
    bmap[ref_lbl] = {"action": "sub_ref", "subcategory_id": subcat_id, "page": 0}
    bmap[back_lbl] = {"action": "cat", "category_id": category_id}
    bmap[main_lbl] = {"action": "main_menu"}

    text = (
        t(lang, "event_list_header", subcategory=escape(sub_name))
        if items
        else t(lang, "no_events", subcategory=escape(sub_name))
    )
    if total_pages > 1:
        text += f"\n<i>Page {page + 1}/{total_pages}</i>"

    await show_screen(
        update,
        context,
        screen="subcategory",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"subcategory_id": subcat_id, "page": page},
    )


async def _trigger_event_refresh(
    context: ContextTypes.DEFAULT_TYPE, event: dict[str, Any]
) -> None:
    """User Refresh re-reads DB/cache for Spot leaderboards (NEVER triggers Binance leaderboard HTTP per user tap)."""
    checkers: dict[str, Any] = context.bot_data.get("checkers") or {}
    etype = event.get("event_type")
    try:
        if etype == "defi" and "onchain" in checkers:
            await asyncio.wait_for(
                checkers["onchain"].scan_event_by_id(str(event["id"])), timeout=6.0
            )
    except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
        logger.debug("Quick event refresh skipped/timed out: %s", exc)


def _build_detail_rows_and_map(
    lang: str, event_id: str, subcategory_id: int
) -> tuple[list[list[str]], dict[str, dict[str, Any]]]:
    guide_lbl = t(lang, "btn_how_to_join_guide")
    off_lbl = t(lang, "btn_official_link")
    lb_lbl = t(lang, "btn_leaderboard")
    ref_lbl = t(lang, "btn_refresh")
    back_lbl = t(lang, "btn_back")
    main_lbl = t(lang, "btn_main_menu")

    rows = [
        [guide_lbl],
        [off_lbl, lb_lbl],
        [ref_lbl],
        [back_lbl, main_lbl],
    ]
    bmap = {
        guide_lbl: {"action": "ev_guide", "event_id": event_id},
        off_lbl: {"action": "ev_official", "event_id": event_id},
        lb_lbl: {"action": "ev_leaderboard", "event_id": event_id},
        ref_lbl: {"action": "ev_ref", "event_id": event_id},
        back_lbl: {"action": "sub", "subcategory_id": int(subcategory_id), "page": 0},
        main_lbl: {"action": "main_menu"},
    }
    return rows, bmap


async def show_event_detail(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    *,
    is_refresh: bool = False,
) -> None:
    lang = await _get_user_lang_or_prompt(update, context)
    if not lang:
        return

    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")

    if not is_refresh and cache is not None:
        hit, cached_payload = cache.get_rendered_detail(event_id, lang)
        if hit and cached_payload is not None:
            rows, bmap = _build_detail_rows_and_map(
                lang, event_id, cached_payload["subcategory_id"]
            )
            await show_screen(
                update,
                context,
                screen="event_detail",
                text=cached_payload["text"],
                rows=rows,
                button_map=bmap,
                lang=lang,
                state_json={"event_id": event_id},
            )
            return

    if is_refresh and cache is not None:
        cache.invalidate_event(event_id)

    pair = await db.get_event_with_detail(event_id, lang)
    if not pair:
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return

    event, detail = pair
    if (
        event.get("is_hidden")
        or event.get("needs_review")
        or event.get("status") in ("hidden", "deleted")
    ):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return

    if is_refresh:
        await _trigger_event_refresh(context, event)
        pair = await db.get_event_with_detail(event_id, lang)
        if pair:
            event, detail = pair

    snapshot = None
    if cache is not None and not is_refresh:
        lb_hit, lb_val = cache.get_leaderboard(event_id)
        if lb_hit:
            snapshot = lb_val
        else:
            snapshot = await db.get_latest_leaderboard(event_id)
            cache.set_leaderboard(event_id, snapshot)
    else:
        snapshot = await db.get_latest_leaderboard(event_id)
        if cache is not None:
            cache.set_leaderboard(event_id, snapshot)

    vault = None
    onchain_stats = None
    if event["event_type"] == "defi":
        vault = await db.get_defi_vault(event_id)
        if vault:
            if cache is not None and not is_refresh:
                oc_hit, oc_val = cache.get_onchain_stats(event_id)
                if oc_hit:
                    onchain_stats = oc_val
                else:
                    onchain_stats = await db.get_defi_onchain_stats(event_id)
                    cache.set_onchain_stats(event_id, onchain_stats)
            else:
                onchain_stats = await db.get_defi_onchain_stats(event_id)
                if cache is not None:
                    cache.set_onchain_stats(event_id, onchain_stats)

    price_quote = None
    price_service = context.bot_data.get("price_service")
    if price_service is not None and event.get("event_type") == "spot_tournament":
        _, prop_tok, _ = extract_proportional_tier(detail, event)
        tok = prop_tok or event.get("prize_token")
        if tok:
            # Pure in-memory cache read — user taps NEVER trigger price fetches!
            price_quote = price_service.get_cached_quote(tok)

    text = render_event_detail(
        event=event,
        detail=detail,
        lang=lang,
        snapshot=snapshot,
        vault=vault,
        onchain_stats=onchain_stats,
        price_quote=price_quote,
    )

    if cache is not None:
        cache.set_rendered_detail(
            event_id,
            lang,
            {
                "text": text,
                "official_url": event["official_url"],
                "subcategory_id": int(event["subcategory_id"]),
            },
        )

    rows, bmap = _build_detail_rows_and_map(
        lang, event_id, int(event["subcategory_id"])
    )
    await show_screen(
        update,
        context,
        screen="event_detail",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"event_id": event_id},
    )


async def show_event_official_link(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    """Send the real official Binance URL as a tappable link (keeping event detail keyboard)."""
    lang = await _get_user_lang_or_prompt(update, context)
    if not lang:
        return
    db = context.bot_data["db"]
    ev = await db.get_event(event_id)
    if (
        not ev
        or ev.get("is_hidden")
        or ev.get("needs_review")
        or ev.get("status") in ("hidden", "deleted")
    ):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return

    rows, _ = _build_detail_rows_and_map(lang, event_id, int(ev["subcategory_id"]))
    await send_html_reply_safe(
        update.effective_message,
        t(
            lang,
            "official_link_reply",
            url=format_official_hyperlink(ev["official_url"], lang, with_icon=False),
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=build_reply_keyboard(rows),
        error_log=context.bot_data.get("error_log"),
        component="telegram",
    )


async def show_event_join_guide(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    """Display compact user-friendly BN/EN 'How to Join & Earn' view (keeps Spot card short!)."""
    lang = await _get_user_lang_or_prompt(update, context)
    if not lang:
        return
    db = context.bot_data["db"]
    pair = await db.get_event_with_detail(event_id, lang)
    if not pair:
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return
    ev, det = pair
    if (
        ev.get("is_hidden")
        or ev.get("needs_review")
        or ev.get("status") in ("hidden", "deleted")
    ):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return

    snapshot = None
    price_quote = None
    if ev.get("event_type") == "spot_tournament":
        snapshot = await db.get_latest_leaderboard(event_id)
        price_service = context.bot_data.get("price_service")
        if price_service is not None:
            _, prop_tok, _ = extract_proportional_tier(det, ev)
            tok = prop_tok or ev.get("prize_token")
            if tok:
                price_quote = price_service.get_cached_quote(tok)

    text = render_event_join_guide_view(
        ev, det, lang, snapshot=snapshot, price_quote=price_quote
    )
    rows, _ = _build_detail_rows_and_map(lang, event_id, int(ev["subcategory_id"]))
    await send_html_reply_safe(
        update.effective_message,
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=build_reply_keyboard(rows),
        error_log=context.bot_data.get("error_log"),
        component="telegram",
    )


async def show_event_leaderboard(
    update: Update, context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> None:
    """Display the latest leaderboard for this event (or accurate 'not published' notice)."""
    lang = await _get_user_lang_or_prompt(update, context)
    if not lang:
        return
    db = context.bot_data["db"]
    pair = await db.get_event_with_detail(event_id, lang)
    if not pair:
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return
    ev, det = pair
    if (
        ev.get("is_hidden")
        or ev.get("needs_review")
        or ev.get("status") in ("hidden", "deleted")
    ):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return

    snapshot = await db.get_latest_leaderboard(event_id)
    allow_lb = ev["event_type"] == "spot_tournament" or bool(
        snapshot and snapshot.get("top_10_json")
    )
    lines = [f"🏆 <b>{escape(det.get('title') or '')}</b>\n"]
    lines.extend(_render_leaderboard_block(snapshot, lang, allow_leaderboard=allow_lb))

    # Show tier cutoffs (rank 20/50/200/1000 volume) on Leaderboard screen when available
    after_meta = (det.get("extra_json") or {}).get("leaderboard_after_1000")
    if isinstance(after_meta, dict) and isinstance(after_meta.get("tier_cutoffs"), dict):
        cutoffs = after_meta["tier_cutoffs"]
        cutoff_parts = []
        for rk in ("20", "50", "200", "1000"):
            if rk in cutoffs and cutoffs[rk]:
                try:
                    cutoff_parts.append(f"#{int(rk):,}: {format_usd_amount(cutoffs[rk])}")
                except Exception:  # noqa: BLE001
                    continue
        if cutoff_parts:
            lines.append(
                f"\n<b>{t(lang, 'label_tier_cutoffs')}:</b>\n  • " + " | ".join(cutoff_parts)
            )

    rows, _ = _build_detail_rows_and_map(lang, event_id, int(ev["subcategory_id"]))
    await send_html_reply_safe(
        update.effective_message,
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=build_reply_keyboard(rows),
        error_log=context.bot_data.get("error_log"),
        component="telegram",
    )


def register_browse_handlers(app: Application) -> None:
    """Browse actions are routed via the central Reply-Keyboard dispatcher in start.py."""
    _ = app
