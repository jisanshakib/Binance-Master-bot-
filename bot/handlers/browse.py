"""Category -> Sub-category (paginated, cached) -> Event Detail -> Official Link / Leaderboard (Reply Keyboard)."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from decimal import InvalidOperation
from typing import Any

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, ContextTypes

from bot.checkers.leaderboard import extract_proportional_tier
from bot.formatting import (
    DHAKA_TZ,
    _render_leaderboard_block,
    ensure_utc,
    escape,
    extract_nonstable_amount_and_token,
    extract_short_event_label,
    format_alpha_multiplier_schedule_lines,
    format_official_hyperlink,
    format_usd_amount,
    get_alpha_active_day_number,
    is_defi_equal_share,
    render_event_button_label,
    render_event_detail,
    render_event_join_guide_view,
)
from bot.handlers.start import (
    check_premium_access_or_prompt,
    get_cached_categories,
    get_cached_user,
    show_language_choice,
    show_main_menu,
)
from bot.i18n import normalize_lang, t
from bot.security import resolve_user_role
from bot.services.subscription import SUBCATEGORY_KEY_TO_FEATURE, mark_locked_label
from bot.services.calculator import (
    CALCULATOR_SESSION_TTL_SECONDS,
    calculate_alpha_effective_volume_single,
    calculate_spot_reward,
    extract_alpha_calculator_context,
    extract_spot_calculator_context,
    parse_calculator_volume_usd,
    render_alpha_volume_result,
    render_spot_calculator_result,
)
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
    if not cat.get("is_visible", True):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "cat_hidden_notice")
        )
        return

    subcats = await _get_cached_subcategories(context, cat_id)
    sub_svc = context.bot_data.get("subscription_service")
    locked_sub_ids: set[int] = set()
    if sub_svc is not None and getattr(sub_svc, "premium_enabled", False) and update.effective_user:
        uid = int(update.effective_user.id)
        role = await resolve_user_role(context, uid, update=update)
        if role not in ("owner", "admin"):
            from bot.services.subscription import is_feature_free_in_flags

            cfg = await sub_svc.get_settings() if hasattr(sub_svc, "get_settings") else {}
            if not cfg.get("free_for_everyone"):
                is_prem = await sub_svc.is_user_premium(uid)
                if not is_prem:
                    flags = await sub_svc.get_feature_flags()
                    for sub in subcats:
                        sub_feat = SUBCATEGORY_KEY_TO_FEATURE.get(str(sub.get("key") or ""), str(cat.get("key") or ""))
                        if not is_feature_free_in_flags(flags, sub_feat):
                            locked_sub_ids.add(int(sub["id"]))

    cat_name = cat["name_bn"] if lang == "bn" else cat["name_en"]

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for sub in subcats:
        sub_id_int = int(sub["id"])
        base_label = f"📌 {sub['name_bn'] if lang == 'bn' else sub['name_en']}"
        label = mark_locked_label(base_label, is_locked=(sub_id_int in locked_sub_ids))
        rows.append([label])
        bmap[label] = {"action": "sub", "subcategory_id": sub_id_int, "page": 0}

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
    """Public user Refresh is strictly cache-invalidating + DB re-read (ZERO upstream HTTP on user taps).

    Upstream Binance/RPC fetches run ONLY on background schedules, Owner Full Scan, or Admin Refresh Now
    so user taps stay instant (<50ms) and cannot trigger Binance rate limits or RPC exhaustion.
    """
    _ = (context, subcat_key)
    return None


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
            from bot.perf import GLOBAL_PERF

            GLOBAL_PERF.record_surface_cache("event_list", hit=True)
            GLOBAL_PERF.record_cache("memory_hit", namespace="event_list")
            cached_bundle = val

    if cached_bundle is None:
        from bot.perf import GLOBAL_PERF

        GLOBAL_PERF.record_surface_cache("event_list", hit=False)
        GLOBAL_PERF.record_cache("cold_miss", namespace="event_list")
        sub: dict[str, Any] | None = None
        if not is_refresh:
            cats_cached = await get_cached_categories(context)
            for c_item in cats_cached:
                c_subs = await _get_cached_subcategories(context, int(c_item["id"]))
                match_sc = next((s for s in c_subs if int(s["id"]) == int(subcat_id)), None)
                if match_sc is not None:
                    sub = {
                        **match_sc,
                        "category_id": int(c_item["id"]),
                        "category_is_visible": bool(c_item.get("is_visible", True)),
                    }
                    break
        if sub is None:
            sub = await db.get_subcategory(subcat_id)
        if not sub:
            await show_main_menu(update, context, lang=lang)
            return
        if not sub.get("category_is_visible", True):
            await show_main_menu(
                update, context, lang=lang, prefix_note=t(lang, "cat_hidden_notice")
            )
            return

        if is_refresh:
            if cache is not None:
                cache.event_lists.delete((subcat_id, "en"))
                cache.event_lists.delete((subcat_id, "bn"))
            await _trigger_subcategory_refresh(context, sub["key"])

        events = await db.list_visible_events_for_subcategory(subcat_id, lang)
        if sub.get("key") == "defi_event":
            # Pin active equal-share DeFi events at TOP of the DeFi list (ended last)
            events = sorted(
                events,
                key=lambda pair: (
                    2
                    if pair[0].get("status") == "ended"
                    else (0 if is_defi_equal_share(pair[0], pair[1]) else 1),
                    0 if pair[0].get("status") == "running" else 1,
                ),
            )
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
    """Public user Refresh is strictly cache-invalidating + DB re-read (ZERO upstream HTTP/RPC on user taps)."""
    _ = (context, event)
    return None


def _build_detail_rows_and_map(
    lang: str,
    event_id: str,
    subcategory_id: int,
    *,
    event_type: str = "",
    lock_join_guide: bool = False,
    lock_calculator: bool = False,
    lock_leaderboard: bool = False,
) -> tuple[list[list[str]], dict[str, dict[str, Any]]]:
    guide_lbl = mark_locked_label(t(lang, "btn_how_to_join_guide"), is_locked=lock_join_guide)
    off_lbl = t(lang, "btn_official_link")
    lb_lbl = mark_locked_label(t(lang, "btn_leaderboard"), is_locked=lock_leaderboard)
    ref_lbl = t(lang, "btn_refresh")
    back_lbl = t(lang, "btn_back")
    main_lbl = t(lang, "btn_main_menu")

    rows: list[list[str]] = [[guide_lbl]]
    bmap: dict[str, dict[str, Any]] = {
        guide_lbl: {"action": "ev_guide", "event_id": event_id},
    }
    # Reward Calculator is strictly Binance Internal (Spot Trading Tournament) ONLY;
    # Alpha Trading gets its own Effective Volume Calculator (never promises rank/cutoff).
    if event_type == "spot_tournament":
        calc_lbl = mark_locked_label(t(lang, "btn_reward_calculator"), is_locked=lock_calculator)
        rows.append([calc_lbl])
        bmap[calc_lbl] = {"action": "ev_calc", "event_id": event_id}
    elif event_type == "alpha_trading":
        alpha_calc_lbl = mark_locked_label(t(lang, "btn_alpha_volume_calc"), is_locked=lock_calculator)
        rows.append([alpha_calc_lbl])
        bmap[alpha_calc_lbl] = {"action": "alpha_calc", "event_id": event_id}

    rows.extend(
        [
            [off_lbl, lb_lbl],
            [ref_lbl],
            [back_lbl, main_lbl],
        ]
    )
    bmap.update(
        {
            off_lbl: {"action": "ev_official", "event_id": event_id},
            lb_lbl: {"action": "ev_leaderboard", "event_id": event_id},
            ref_lbl: {"action": "ev_ref", "event_id": event_id},
            back_lbl: {"action": "sub", "subcategory_id": int(subcategory_id), "page": 0},
            main_lbl: {"action": "main_menu"},
        }
    )
    return rows, bmap


def _extract_event_reward_token(event: dict[str, Any], detail: dict[str, Any]) -> str | None:
    """Resolve the non-stable reward token symbol for any event type (or None)."""
    etype = str(event.get("event_type") or "")
    extra = (detail.get("extra_json") or {}) if detail else {}
    if etype == "spot_tournament":
        _, prop_tok, _ = extract_proportional_tier(detail, event)
        return str(prop_tok or event.get("prize_token") or "").strip() or None
    if etype in ("alpha_trading", "alpha_points", "booster"):
        return str(extra.get("token") or event.get("prize_token") or "").strip() or None
    if etype == "defi":
        _, tok = extract_nonstable_amount_and_token(
            event.get("prize_pool_text") or (detail or {}).get("reward_text"),
            event.get("prize_pool_amount"),
            event.get("prize_token"),
        )
        return tok
    if etype == "pre_tge":
        _, tok = extract_nonstable_amount_and_token(
            extra.get("total_tokens_text") or (detail or {}).get("reward_text") or event.get("prize_pool_text"),
            None,
            extra.get("token") or event.get("prize_token"),
        )
        if tok:
            return tok
        _, cap_tok = extract_nonstable_amount_and_token(
            extra.get("per_user_cap"), None, extra.get("raise_asset")
        )
        return cap_tok
    return str(event.get("prize_token") or "").strip() or None


def _resolve_cached_price_quote(
    price_service: Any | None,
    event: dict[str, Any],
    detail: dict[str, Any],
) -> Any | None:
    """Pure in-memory price quote lookup."""
    if price_service is None:
        return None
    tok = _extract_event_reward_token(event, detail)
    if tok:
        return price_service.get_cached_quote(str(tok))
    return None


async def _resolve_live_or_cached_price_quote(
    price_service: Any | None,
    token: str | None,
    *,
    surface: str,
    market_data: Any | None = None,
    now_utc: datetime | None = None,
) -> Any | None:
    """Resolve a fresh USDT quote via cache + bounded multi-source fallback (zero wait on resting hosts)."""
    if price_service is None or not token:
        return None
    tok = str(token).strip()
    if not tok:
        return None
    if hasattr(price_service, "resolve_reward_quote"):
        return await price_service.resolve_reward_quote(
            tok, surface=surface, market_data=market_data, now_utc=now_utc
        )
    return price_service.get_cached_quote(tok, now_utc=now_utc)


async def show_event_detail(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    *,
    is_refresh: bool = False,
    prefix_note: str | None = None,
    now_utc: datetime | None = None,
) -> None:
    lang = await _get_user_lang_or_prompt(update, context)
    if not lang:
        return

    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    price_service = context.bot_data.get("price_service")
    sub_svc = context.bot_data.get("subscription_service")
    lock_join_guide = False
    lock_calculator = False
    lock_leaderboard = False
    if sub_svc is not None and getattr(sub_svc, "premium_enabled", False) and update.effective_user:
        uid = int(update.effective_user.id)
        role = await resolve_user_role(context, uid, update=update)
        lock_join_guide = not await sub_svc.has_feature_access(uid, "join_guides", role=role)
        lock_calculator = not await sub_svc.has_feature_access(uid, "calculators", role=role)
        lock_leaderboard = not await sub_svc.has_feature_access(uid, "live_data", role=role)

    if not is_refresh and cache is not None:
        hit, cached_payload = cache.get_rendered_detail(event_id, lang)
        if hit and cached_payload is not None:
            rows, bmap = _build_detail_rows_and_map(
                lang,
                event_id,
                cached_payload["subcategory_id"],
                event_type=str(cached_payload.get("event_type") or ""),
                lock_join_guide=lock_join_guide,
                lock_calculator=lock_calculator,
                lock_leaderboard=lock_leaderboard,
            )
            # Re-render fresh from cached raw data so live countdown is NEVER frozen by cache (0 DB reads!)
            if "event" in cached_payload and "detail" in cached_payload:
                cached_ev = cached_payload["event"]
                cached_det = cached_payload["detail"]
                ev_tok = _extract_event_reward_token(cached_ev, cached_det)
                price_quote = await _resolve_live_or_cached_price_quote(
                    price_service,
                    ev_tok,
                    surface="event_detail",
                    market_data=context.bot_data.get("market_data"),
                    now_utc=now_utc,
                )
                body = render_event_detail(
                    event=cached_ev,
                    detail=cached_det,
                    lang=lang,
                    snapshot=cached_payload.get("snapshot"),
                    vault=cached_payload.get("vault"),
                    onchain_stats=cached_payload.get("onchain_stats"),
                    price_quote=price_quote,
                    now_utc=now_utc,
                    show_price_unavailable=(price_service is not None),
                )
            else:
                body = cached_payload["text"]
            if prefix_note:
                body = f"{prefix_note}\n\n{body}"
            await show_screen(
                update,
                context,
                screen="event_detail",
                text=body,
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
    if not event.get("category_is_visible", True):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "cat_hidden_notice")
        )
        return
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

    ev_tok = _extract_event_reward_token(event, detail)
    price_quote = await _resolve_live_or_cached_price_quote(
        price_service,
        ev_tok,
        surface="event_detail",
        market_data=context.bot_data.get("market_data"),
        now_utc=now_utc,
    )

    text = render_event_detail(
        event=event,
        detail=detail,
        lang=lang,
        snapshot=snapshot,
        vault=vault,
        onchain_stats=onchain_stats,
        price_quote=price_quote,
        now_utc=now_utc,
        show_price_unavailable=(price_service is not None),
    )

    if cache is not None:
        cache.set_rendered_detail(
            event_id,
            lang,
            {
                "event": event,
                "detail": detail,
                "snapshot": snapshot,
                "vault": vault,
                "onchain_stats": onchain_stats,
                "official_url": event["official_url"],
                "subcategory_id": int(event["subcategory_id"]),
                "event_type": str(event.get("event_type") or ""),
            },
        )

    rows, bmap = _build_detail_rows_and_map(
        lang,
        event_id,
        int(event["subcategory_id"]),
        event_type=str(event.get("event_type") or ""),
        lock_join_guide=lock_join_guide,
        lock_calculator=lock_calculator,
        lock_leaderboard=lock_leaderboard,
    )
    body = f"{prefix_note}\n\n{text}" if prefix_note else text
    await show_screen(
        update,
        context,
        screen="event_detail",
        text=body,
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
    cache = context.bot_data.get("cache")

    # Fast cache-hit path (0 DB reads when user just opened the event card; evicted on any hide/edit!)
    official_url: str | None = None
    subcat_id: int | None = None
    ev_type = ""
    if cache is not None:
        hit, cached = cache.get_rendered_detail(event_id, lang)
        if hit and isinstance(cached, dict) and cached.get("official_url"):
            official_url = str(cached["official_url"])
            subcat_id = int(cached["subcategory_id"])
            ev_type = str(cached.get("event_type") or "")

    if official_url is None or subcat_id is None:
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
        sub = await db.get_subcategory(int(ev["subcategory_id"]))
        if sub is not None and not sub.get("category_is_visible", True):
            await show_main_menu(
                update, context, lang=lang, prefix_note=t(lang, "cat_hidden_notice")
            )
            return
        official_url = ev["official_url"]
        subcat_id = int(ev["subcategory_id"])
        ev_type = str(ev.get("event_type") or "")

    rows, bmap = _build_detail_rows_and_map(
        lang,
        event_id,
        subcat_id,
        event_type=ev_type,
    )
    await show_screen(
        update,
        context,
        screen="event_detail",
        text=t(
            lang,
            "official_link_reply",
            url=format_official_hyperlink(official_url, lang, with_icon=False),
        ),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"event_id": event_id, "subcategory_id": subcat_id},
    )


async def show_event_join_guide(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    *,
    now_utc: datetime | None = None,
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
    if not ev.get("category_is_visible", True):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "cat_hidden_notice")
        )
        return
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
        snapshot = await _load_spot_snapshot_cached(context, event_id)
        price_service = context.bot_data.get("price_service")
        if price_service is not None:
            _, prop_tok, _ = extract_proportional_tier(det, ev)
            tok = prop_tok or ev.get("prize_token")
            if tok:
                price_quote = await _resolve_live_or_cached_price_quote(
                    price_service,
                    str(tok),
                    surface="join_guide",
                    market_data=context.bot_data.get("market_data"),
                    now_utc=now_utc,
                )

    text = render_event_join_guide_view(
        ev, det, lang, snapshot=snapshot, price_quote=price_quote, now_utc=now_utc
    )
    rows, bmap = _build_detail_rows_and_map(
        lang,
        event_id,
        int(ev["subcategory_id"]),
        event_type=str(ev.get("event_type") or ""),
    )
    await show_screen(
        update,
        context,
        screen="event_detail",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"event_id": event_id, "subcategory_id": int(ev["subcategory_id"])},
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
    if not ev.get("category_is_visible", True):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "cat_hidden_notice")
        )
        return
    if (
        ev.get("is_hidden")
        or ev.get("needs_review")
        or ev.get("status") in ("hidden", "deleted")
    ):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return

    snapshot = await _load_spot_snapshot_cached(context, event_id)
    allow_lb = ev["event_type"] == "spot_tournament" or bool(
        snapshot and snapshot.get("top_10_json")
    )
    lines = [f"🏆 <b>{escape(det.get('title') or '')}</b>\n"]
    lines.extend(_render_leaderboard_block(snapshot, lang, allow_leaderboard=allow_lb))
    if ev.get("event_type") == "alpha_trading" and not allow_lb:
        lines.append(f"\n{escape(t(lang, 'alpha_rank_app_only_note'))}")

    # Show tier cutoffs (rank 20/50/200/1000 volume) on Leaderboard screen when available
    after_meta = (det.get("extra_json") or {}).get("leaderboard_after_1000")
    if isinstance(after_meta, dict) and isinstance(after_meta.get("tier_cutoffs"), dict):
        cutoffs = after_meta["tier_cutoffs"]
        cutoff_parts = []
        for rk in ("20", "50", "200", "1000"):
            if rk in cutoffs and cutoffs[rk]:
                try:
                    cutoff_parts.append(f"#{int(rk):,}: {format_usd_amount(cutoffs[rk])}")
                except (ValueError, InvalidOperation):
                    continue
        if cutoff_parts:
            lines.append(
                f"\n<b>{t(lang, 'label_tier_cutoffs')}:</b>\n  • " + " | ".join(cutoff_parts)
            )

    rows, bmap = _build_detail_rows_and_map(
        lang,
        event_id,
        int(ev["subcategory_id"]),
        event_type=str(ev.get("event_type") or ""),
    )
    await show_screen(
        update,
        context,
        screen="event_detail",
        text="\n".join(lines),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"event_id": event_id, "subcategory_id": int(ev["subcategory_id"])},
    )


async def _load_spot_snapshot_cached(
    context: ContextTypes.DEFAULT_TYPE, event_id: str
) -> dict[str, Any] | None:
    """Read latest leaderboard snapshot from cache/DB (ZERO upstream HTTP calls on tap)."""
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    if cache is not None:
        lb_hit, lb_val = cache.get_leaderboard(event_id)
        if lb_hit:
            return lb_val
    snap = await db.get_latest_leaderboard(event_id)
    if cache is not None:
        cache.set_leaderboard(event_id, snap)
    return snap


def format_calc_home_event_button(
    event: dict[str, Any], detail: dict[str, Any] | None, lang: str
) -> str:
    """Short button label for the Home Reward Calculator running Spot list (Dhaka end date).

    BN: '🏆 Season 15 — 8,000,000 SENT · শেষ 16 Dec'
    EN: '🏆 Season 15 — 8,000,000 SENT · Ends 16 Dec'
    """
    norm = normalize_lang(lang)
    short_lbl = extract_short_event_label(detail, event)
    prize = (event.get("prize_pool_text") or "").strip() or t(norm, "not_published")
    end_at = event.get("end_at")
    if isinstance(end_at, datetime):
        dhaka_end = ensure_utc(end_at).astimezone(DHAKA_TZ)
        date_str = dhaka_end.strftime("%d %b").lstrip("0")
    else:
        date_str = "?"
    if norm == "bn":
        return f"🏆 {short_lbl} — {prize} · শেষ {date_str}"
    return f"🏆 {short_lbl} — {prize} · Ends {date_str}"


async def show_spot_calculator_home_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    page: int = 0,
    prefix_note: str | None = None,
    bypass_cache: bool = False,
) -> None:
    """List RUNNING Spot Trading Tournament events ONLY for the Home Page Reward Calculator."""
    lang = await _get_user_lang_or_prompt(update, context)
    if not lang:
        return
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")

    cached_items: list[dict[str, str]] | None = None
    if bypass_cache and cache is not None and hasattr(cache, "calc_home_lists"):
        cache.calc_home_lists.clear()
    elif cache is not None and hasattr(cache, "get_calc_home_list"):
        hit, val = cache.get_calc_home_list(lang)
        if hit and val is not None:
            cached_items = val

    if cached_items is None:
        if hasattr(db, "list_running_spot_events_with_details"):
            pairs = await db.list_running_spot_events_with_details(lang)
        else:
            cats = await get_cached_categories(context)
            internal_cat = next((c for c in cats if c.get("key") == "binance_internal"), None)
            if internal_cat is not None and not internal_cat.get("is_visible", True):
                pairs = []
            else:
                raw_events = await db.list_active_events_by_type("spot_tournament")
                running_only = [
                    ev
                    for ev in raw_events
                    if ev.get("event_type") == "spot_tournament"
                    and ev.get("status") == "running"
                    and not ev.get("is_hidden")
                    and not ev.get("needs_review")
                ]
                running_only.sort(
                    key=lambda e: ensure_utc(e["end_at"])
                    if isinstance(e.get("end_at"), datetime)
                    else datetime.max.replace(tzinfo=timezone.utc)
                )
                pairs = []
                for ev in running_only:
                    det = await db.get_event_detail(str(ev["id"]), lang) or await db.get_event_detail(
                        str(ev["id"]), "en"
                    )
                    pairs.append((ev, det or {}))

        raw_pairs = [
            (format_calc_home_event_button(ev, det, lang), str(ev["id"]))
            for ev, det in pairs
        ]
        unique_pairs = make_unique_button_labels(raw_pairs)
        cached_items = [{"id": eid, "label": lbl} for lbl, eid in unique_pairs]
        if cache is not None and hasattr(cache, "set_calc_home_list"):
            cache.set_calc_home_list(lang, cached_items)

    back_lbl = t(lang, "btn_back")
    main_lbl = t(lang, "btn_main_menu")

    if not cached_items:
        body = t(lang, "calc_home_empty")
        if prefix_note:
            body = f"{prefix_note}\n\n{body}"
        await show_screen(
            update,
            context,
            screen="spot_calc_home",
            text=body,
            rows=[[back_lbl, main_lbl]],
            button_map={
                back_lbl: {"action": "main_menu"},
                main_lbl: {"action": "main_menu"},
            },
            lang=lang,
            state_json={"page": 0},
        )
        return

    total = len(cached_items)
    total_pages = max(1, (total + EVENTS_PER_PAGE - 1) // EVENTS_PER_PAGE)
    safe_page = max(0, min(int(page), total_pages - 1))
    page_items = cached_items[safe_page * EVENTS_PER_PAGE : (safe_page + 1) * EVENTS_PER_PAGE]

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for it in page_items:
        rows.append([it["label"]])
        bmap[it["label"]] = {"action": "ev_calc", "event_id": it["id"], "origin": "home"}

    if total_pages > 1:
        nav_row: list[str] = []
        if safe_page > 0:
            prev_lbl = t(lang, "btn_prev_page")
            nav_row.append(prev_lbl)
            bmap[prev_lbl] = {"action": "calc_home", "page": safe_page - 1}
        if safe_page < total_pages - 1:
            next_lbl = t(lang, "btn_next_page")
            nav_row.append(next_lbl)
            bmap[next_lbl] = {"action": "calc_home", "page": safe_page + 1}
        if nav_row:
            rows.append(nav_row)

    rows.append([back_lbl, main_lbl])
    bmap[back_lbl] = {"action": "main_menu"}
    bmap[main_lbl] = {"action": "main_menu"}

    body = t(lang, "calc_home_choose")
    if total_pages > 1:
        body += f"\n<i>Page {safe_page + 1}/{total_pages}</i>"
    if prefix_note:
        body = f"{prefix_note}\n\n{body}"

    await show_screen(
        update,
        context,
        screen="spot_calc_home",
        text=body,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"page": safe_page},
    )


async def start_spot_reward_calculator(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    *,
    origin: str = "detail",
    prefix_note: str | None = None,
    now_utc: datetime | None = None,
    delete_user_message: bool = True,
) -> None:
    """Open the Reward Calculator volume prompt (strictly Binance Internal Spot ONLY)."""
    lang = await _get_user_lang_or_prompt(update, context)
    if not lang:
        return
    eff_origin = "home" if origin == "home" else "detail"
    db = context.bot_data["db"]
    pair = await db.get_event_with_detail(event_id, lang)
    if not pair:
        if eff_origin == "home":
            await show_spot_calculator_home_list(
                update, context, prefix_note=t(lang, "calc_stale_event"), bypass_cache=True
            )
            return
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return
    ev, det = pair
    if not ev.get("category_is_visible", True):
        if eff_origin == "home":
            await show_spot_calculator_home_list(
                update, context, prefix_note=t(lang, "cat_hidden_notice"), bypass_cache=True
            )
            return
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "cat_hidden_notice")
        )
        return
    if (
        ev.get("is_hidden")
        or ev.get("needs_review")
        or ev.get("status") in ("hidden", "deleted")
        or (eff_origin == "home" and ev.get("status") != "running")
    ):
        if eff_origin == "home":
            await show_spot_calculator_home_list(
                update, context, prefix_note=t(lang, "calc_stale_event"), bypass_cache=True
            )
            return
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return

    # Strict scope guard: Binance Internal Spot Trading Tournament ONLY
    if ev.get("event_type") != "spot_tournament":
        if eff_origin == "home":
            await show_spot_calculator_home_list(
                update, context, prefix_note=t(lang, "calc_stale_event"), bypass_cache=True
            )
            return
        await show_event_detail(update, context, event_id)
        return

    snapshot = await _load_spot_snapshot_cached(context, event_id)
    calc_ctx, status_code = extract_spot_calculator_context(ev, det, snapshot)
    if calc_ctx is None:
        msg_key = (
            "calc_ended_no_data" if status_code == "ended_no_data" else "calc_not_ready"
        )
        if eff_origin == "home":
            await show_spot_calculator_home_list(
                update, context, prefix_note=t(lang, msg_key)
            )
            return
        rows, bmap = _build_detail_rows_and_map(
            lang, event_id, int(ev["subcategory_id"]), event_type="spot_tournament"
        )
        await show_screen(
            update,
            context,
            screen="event_detail",
            text=t(lang, msg_key),
            rows=rows,
            button_map=bmap,
            lang=lang,
            state_json={"event_id": event_id, "subcategory_id": int(ev["subcategory_id"])},
        )
        return

    now_dt = now_utc or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    calc_expires = (
        now_dt + timedelta(seconds=CALCULATOR_SESSION_TTL_SECONDS)
    ).astimezone(timezone.utc).isoformat()

    event_label = escape(extract_short_event_label(det, ev))
    prompt_text = t(lang, "calc_prompt", event_label=event_label)
    if prefix_note:
        prompt_text = f"{prefix_note}\n\n{prompt_text}"

    if eff_origin == "home":
        back_lbl = t(lang, "btn_back")
        cancel_lbl = t(lang, "btn_cancel")
        rows = [[back_lbl, cancel_lbl]]
        bmap = {
            back_lbl: {"action": "calc_home", "page": 0},
            cancel_lbl: {"action": "calc_home", "page": 0},
        }
    else:
        back_ev_lbl = t(lang, "btn_back_to_event")
        cancel_lbl = t(lang, "btn_cancel")
        rows = [[back_ev_lbl, cancel_lbl]]
        bmap = {
            back_ev_lbl: {"action": "ev", "event_id": event_id},
            cancel_lbl: {"action": "ev", "event_id": event_id},
        }
    await show_screen(
        update,
        context,
        screen="spot_calc_input",
        text=prompt_text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={
            "event_id": event_id,
            "origin": eff_origin,
            "calc_expires_at": calc_expires,
        },
        delete_user_message=delete_user_message,
    )


async def handle_spot_calculator_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    *,
    now_utc: datetime | None = None,
) -> None:
    """Validate free-text USD volume input for the Spot Reward Calculator & render result card."""
    lang = await _get_user_lang_or_prompt(update, context)
    if not lang:
        return
    state = session.get("state_json") or {}
    event_id = str(state.get("event_id") or "").strip()
    eff_origin = "home" if state.get("origin") == "home" else "detail"
    if not event_id:
        await show_main_menu(update, context, lang=lang)
        return

    now_dt = now_utc or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    # Session timeout -> cleanly return user to the Spot event detail (or home list if gone)
    exp_raw = state.get("calc_expires_at")
    if isinstance(exp_raw, str) and exp_raw.strip():
        try:
            exp_dt = datetime.fromisoformat(exp_raw.strip().replace("Z", "+00:00"))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if now_dt >= exp_dt:
                if eff_origin == "home":
                    await show_spot_calculator_home_list(
                        update,
                        context,
                        prefix_note=t(lang, "calc_session_timeout"),
                    )
                    return
                await show_event_detail(
                    update,
                    context,
                    event_id,
                    prefix_note=t(lang, "calc_session_timeout"),
                )
                return
        except ValueError:
            pass

    db = context.bot_data["db"]
    pair = await db.get_event_with_detail(event_id, lang)
    if not pair:
        if eff_origin == "home":
            await show_spot_calculator_home_list(
                update, context, prefix_note=t(lang, "calc_stale_event"), bypass_cache=True
            )
            return
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return
    ev, det = pair
    if not ev.get("category_is_visible", True):
        if eff_origin == "home":
            await show_spot_calculator_home_list(
                update, context, prefix_note=t(lang, "cat_hidden_notice"), bypass_cache=True
            )
            return
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "cat_hidden_notice")
        )
        return
    if (
        ev.get("is_hidden")
        or ev.get("needs_review")
        or ev.get("status") in ("hidden", "deleted")
        or ev.get("event_type") != "spot_tournament"
        or (eff_origin == "home" and ev.get("status") != "running")
    ):
        if eff_origin == "home":
            await show_spot_calculator_home_list(
                update, context, prefix_note=t(lang, "calc_stale_event"), bypass_cache=True
            )
            return
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return

    raw_text = (update.effective_message.text or "").strip() if update.effective_message else ""
    vol_dec, err_code = parse_calculator_volume_usd(raw_text)
    if vol_dec is None:
        err_key = "calc_too_large" if err_code == "too_large" else "calc_invalid_input"
        await start_spot_reward_calculator(
            update,
            context,
            event_id,
            origin=eff_origin,
            prefix_note=t(lang, err_key),
            now_utc=now_dt,
            delete_user_message=False,
        )
        return

    snapshot = await _load_spot_snapshot_cached(context, event_id)
    calc_ctx, status_code = extract_spot_calculator_context(ev, det, snapshot)
    if calc_ctx is None:
        msg_key = (
            "calc_ended_no_data" if status_code == "ended_no_data" else "calc_not_ready"
        )
        if eff_origin == "home":
            await show_spot_calculator_home_list(
                update, context, prefix_note=t(lang, msg_key)
            )
            return
        await show_event_detail(
            update,
            context,
            event_id,
            prefix_note=t(lang, msg_key),
        )
        return

    calc_res = calculate_spot_reward(calc_ctx, vol_dec)

    price_quote = await _resolve_live_or_cached_price_quote(
        context.bot_data.get("price_service"),
        calc_ctx.token,
        surface="reward_calculator",
        market_data=context.bot_data.get("market_data"),
        now_utc=now_dt,
    )

    result_text = render_spot_calculator_result(
        ev,
        det,
        calc_ctx,
        calc_res,
        lang,
        price_quote=price_quote,
        show_price_unavailable=True,
    )
    again_lbl = t(lang, "btn_calc_again")
    back_ev_lbl = t(lang, "btn_back_to_event")
    main_lbl = t(lang, "btn_main_menu")

    if eff_origin == "home":
        list_lbl = t(lang, "btn_calc_other_events")
        rows = [
            [again_lbl],
            [list_lbl, back_ev_lbl],
            [main_lbl],
        ]
        bmap = {
            again_lbl: {"action": "ev_calc", "event_id": event_id, "origin": "home"},
            list_lbl: {"action": "calc_home", "page": 0},
            back_ev_lbl: {"action": "ev", "event_id": event_id},
            main_lbl: {"action": "main_menu"},
        }
    else:
        rows = [
            [again_lbl],
            [back_ev_lbl, main_lbl],
        ]
        bmap = {
            again_lbl: {"action": "ev_calc", "event_id": event_id, "origin": "detail"},
            back_ev_lbl: {"action": "ev", "event_id": event_id},
            main_lbl: {"action": "main_menu"},
        }
    await show_screen(
        update,
        context,
        screen="spot_calc_result",
        text=result_text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"event_id": event_id, "origin": eff_origin},
    )


def _format_alpha_day_button_label(
    start_day: int,
    end_day: int | None,
    mult_label: str,
    lang: str,
    *,
    kind: str = "days",
    is_active: bool = False,
) -> str:
    prefix = "👉 " if is_active else "📅 "
    if normalize_lang(lang) == "bn":
        from bot.i18n import to_bn_digits

        if kind == "thereafter":
            span = "তারপর"
        elif kind == "day_plus":
            span = f"দিন {to_bn_digits(start_day)}+"
        elif end_day is None or start_day == end_day:
            span = f"দিন {to_bn_digits(start_day)}"
        else:
            span = f"দিন {to_bn_digits(start_day)}–{to_bn_digits(end_day)}"
        return f"{prefix}{span} ({mult_label})"
    if kind == "thereafter":
        span = "Thereafter"
    elif kind == "day_plus":
        span = f"Day {start_day}+"
    elif end_day is None or start_day == end_day:
        span = f"Day {start_day}"
    else:
        span = f"Days {start_day}–{end_day}"
    return f"{prefix}{span} ({mult_label})"


async def start_alpha_volume_calculator(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    *,
    prefix_note: str | None = None,
    delete_user_message: bool = True,
) -> None:
    """Step 1 of Alpha Trading Effective Volume Calculator: ask actual purchase volume in USD."""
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
    if not ev.get("category_is_visible", True):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "cat_hidden_notice")
        )
        return
    if (
        ev.get("is_hidden")
        or ev.get("needs_review")
        or ev.get("status") in ("hidden", "deleted")
        or ev.get("event_type") != "alpha_trading"
    ):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return

    tok = str((det.get("extra_json") or {}).get("token") or ev.get("prize_token") or "Alpha").strip()
    prompt = t(lang, "alpha_calc_vol_prompt", event_label=escape(tok))
    if prefix_note:
        prompt = f"{prefix_note}\n\n{prompt}"

    calc_expires = (
        datetime.now(timezone.utc) + timedelta(seconds=CALCULATOR_SESSION_TTL_SECONDS)
    ).isoformat()
    back_ev_lbl = t(lang, "btn_back_to_event")
    cancel_lbl = t(lang, "btn_cancel")
    await show_screen(
        update,
        context,
        screen="alpha_calc_vol",
        text=prompt,
        rows=[[back_ev_lbl, cancel_lbl]],
        button_map={
            back_ev_lbl: {"action": "ev", "event_id": event_id},
            cancel_lbl: {"action": "ev", "event_id": event_id},
        },
        lang=lang,
        state_json={"event_id": event_id, "calc_expires_at": calc_expires},
        delete_user_message=delete_user_message,
    )


async def handle_alpha_volume_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    *,
    now_utc: datetime | None = None,
) -> None:
    """Step 2 of Alpha Trading Effective Volume Calculator: validate volume & pick trading day."""
    lang = await _get_user_lang_or_prompt(update, context)
    if not lang:
        return
    state = session.get("state_json") or {}
    event_id = str(state.get("event_id") or "").strip()
    if not event_id:
        await show_main_menu(update, context, lang=lang)
        return

    now_dt = now_utc or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    exp_raw = state.get("calc_expires_at")
    if isinstance(exp_raw, str) and exp_raw.strip():
        try:
            exp_dt = datetime.fromisoformat(exp_raw.strip().replace("Z", "+00:00"))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if now_dt >= exp_dt:
                await show_event_detail(
                    update,
                    context,
                    event_id,
                    prefix_note=t(lang, "calc_session_timeout"),
                )
                return
        except ValueError:
            pass

    db = context.bot_data["db"]
    pair = await db.get_event_with_detail(event_id, lang)
    if not pair:
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return
    ev, det = pair
    if not ev.get("category_is_visible", True):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "cat_hidden_notice")
        )
        return
    if (
        ev.get("is_hidden")
        or ev.get("needs_review")
        or ev.get("status") in ("hidden", "deleted")
        or ev.get("event_type") != "alpha_trading"
    ):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return

    raw_text = (update.effective_message.text or "").strip() if update.effective_message else ""
    vol_dec, err_code = parse_calculator_volume_usd(raw_text)
    if vol_dec is None:
        err_key = "calc_too_large" if err_code == "too_large" else "calc_invalid_input"
        await start_alpha_volume_calculator(
            update,
            context,
            event_id,
            prefix_note=t(lang, err_key),
            delete_user_message=False,
        )
        return

    calc_ctx = extract_alpha_calculator_context(ev, det)
    if calc_ctx is None:
        await show_event_detail(update, context, event_id)
        return

    extra = det.get("extra_json") or {}
    active_day = get_alpha_active_day_number(ev, extra, now_utc=now_dt)
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    if calc_ctx.day_spans:
        for span in calc_ctx.day_spans:
            is_act = active_day is not None and (
                (span.start_day <= active_day <= span.end_day)
                if span.end_day is not None
                else (active_day >= span.start_day)
            )
            lbl = _format_alpha_day_button_label(
                span.start_day,
                span.end_day,
                span.multiplier_label,
                lang,
                kind=span.kind,
                is_active=is_act,
            )
            rows.append([lbl])
            bmap[lbl] = {
                "action": "alpha_calc_day",
                "day_number": span.start_day,
                "day_label": lbl.lstrip("📅👉 ").strip(),
            }
    else:
        for d in range(1, 8):
            lbl = _format_alpha_day_button_label(
                d, d, "1.0x", lang, is_active=(active_day == d)
            )
            rows.append([lbl])
            bmap[lbl] = {
                "action": "alpha_calc_day",
                "day_number": d,
                "day_label": lbl.lstrip("📅👉 ").strip(),
            }

    back_ev_lbl = t(lang, "btn_back_to_event")
    cancel_lbl = t(lang, "btn_cancel")
    rows.append([back_ev_lbl, cancel_lbl])
    bmap[back_ev_lbl] = {"action": "ev", "event_id": event_id}
    bmap[cancel_lbl] = {"action": "ev", "event_id": event_id}

    day_prompt = t(
        lang,
        "alpha_calc_day_prompt",
        event_label=escape(calc_ctx.token),
        vol=escape(format_usd_amount(vol_dec)),
    )
    sched_lines = format_alpha_multiplier_schedule_lines(
        ev, extra, lang, now_utc=now_dt
    )
    if sched_lines:
        day_prompt = f"{day_prompt}\n\n" + "\n".join(sched_lines)

    await show_screen(
        update,
        context,
        screen="alpha_calc_day",
        text=day_prompt,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"event_id": event_id, "actual_volume": str(vol_dec)},
    )


async def handle_alpha_volume_day_pick(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    day_number: int,
    day_label: str,
) -> None:
    """Step 3: ask Rising Trader yes/no if boost exists, else compute directly."""
    lang = await _get_user_lang_or_prompt(update, context)
    if not lang:
        return
    state = session.get("state_json") or {}
    event_id = str(state.get("event_id") or "").strip()
    vol_raw = str(state.get("actual_volume") or "").strip()
    if not event_id or not vol_raw:
        await show_main_menu(update, context, lang=lang)
        return

    db = context.bot_data["db"]
    pair = await db.get_event_with_detail(event_id, lang)
    if not pair:
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return
    ev, det = pair
    if not ev.get("category_is_visible", True):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "cat_hidden_notice")
        )
        return
    if (
        ev.get("is_hidden")
        or ev.get("needs_review")
        or ev.get("status") in ("hidden", "deleted")
        or ev.get("event_type") != "alpha_trading"
    ):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return
    calc_ctx = extract_alpha_calculator_context(ev, det)
    if calc_ctx is None:
        await show_event_detail(update, context, event_id)
        return

    if calc_ctx.rising_boost_rate is None:
        await _render_and_show_alpha_calc_result(
            update,
            context,
            event_id,
            calc_ctx,
            vol_raw,
            day_number,
            day_label,
            is_rising=False,
            lang=lang,
        )
        return

    yes_lbl = t(lang, "btn_alpha_rising_yes")
    no_lbl = t(lang, "btn_alpha_rising_no")
    back_ev_lbl = t(lang, "btn_back_to_event")
    cancel_lbl = t(lang, "btn_cancel")
    rows = [[yes_lbl], [no_lbl], [back_ev_lbl, cancel_lbl]]
    bmap = {
        yes_lbl: {"action": "alpha_calc_rising", "is_rising": True},
        no_lbl: {"action": "alpha_calc_rising", "is_rising": False},
        back_ev_lbl: {"action": "ev", "event_id": event_id},
        cancel_lbl: {"action": "ev", "event_id": event_id},
    }
    vol_dec, _ = parse_calculator_volume_usd(vol_raw)
    await show_screen(
        update,
        context,
        screen="alpha_calc_rising",
        text=t(
            lang,
            "alpha_calc_rising_prompt",
            event_label=escape(calc_ctx.token),
            vol=escape(format_usd_amount(vol_dec or vol_raw)),
            day_label=escape(day_label),
        ),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={
            "event_id": event_id,
            "actual_volume": vol_raw,
            "day_number": int(day_number),
            "day_label": day_label,
        },
    )


async def handle_alpha_volume_rising_pick(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    is_rising: bool,
) -> None:
    lang = await _get_user_lang_or_prompt(update, context)
    if not lang:
        return
    state = session.get("state_json") or {}
    event_id = str(state.get("event_id") or "").strip()
    vol_raw = str(state.get("actual_volume") or "").strip()
    day_number = int(state.get("day_number") or 1)
    day_label = str(state.get("day_label") or f"Day {day_number}")
    if not event_id or not vol_raw:
        await show_main_menu(update, context, lang=lang)
        return

    db = context.bot_data["db"]
    pair = await db.get_event_with_detail(event_id, lang)
    if not pair:
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return
    ev, det = pair
    if not ev.get("category_is_visible", True):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "cat_hidden_notice")
        )
        return
    if (
        ev.get("is_hidden")
        or ev.get("needs_review")
        or ev.get("status") in ("hidden", "deleted")
        or ev.get("event_type") != "alpha_trading"
    ):
        await show_main_menu(
            update, context, lang=lang, prefix_note=t(lang, "event_not_found")
        )
        return
    calc_ctx = extract_alpha_calculator_context(ev, det)
    if calc_ctx is None:
        await show_event_detail(update, context, event_id)
        return

    await _render_and_show_alpha_calc_result(
        update,
        context,
        event_id,
        calc_ctx,
        vol_raw,
        day_number,
        day_label,
        is_rising=is_rising,
        lang=lang,
    )


async def _render_and_show_alpha_calc_result(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    event_id: str,
    calc_ctx: Any,
    vol_raw: str,
    day_number: int,
    day_label: str,
    *,
    is_rising: bool,
    lang: str,
) -> None:
    vol_dec, _ = parse_calculator_volume_usd(vol_raw)
    if vol_dec is None:
        await start_alpha_volume_calculator(update, context, event_id)
        return
    res = calculate_alpha_effective_volume_single(
        calc_ctx, vol_dec, day_number, is_rising
    )
    text = render_alpha_volume_result(calc_ctx, res, lang, day_label=day_label)
    again_lbl = t(lang, "btn_calc_again")
    back_ev_lbl = t(lang, "btn_back_to_event")
    main_lbl = t(lang, "btn_main_menu")
    await show_screen(
        update,
        context,
        screen="alpha_calc_result",
        text=text,
        rows=[[again_lbl], [back_ev_lbl, main_lbl]],
        button_map={
            again_lbl: {"action": "alpha_calc", "event_id": event_id},
            back_ev_lbl: {"action": "ev", "event_id": event_id},
            main_lbl: {"action": "main_menu"},
        },
        lang=lang,
        state_json={"event_id": event_id},
    )


def register_browse_handlers(app: Application) -> None:
    """Browse actions are routed via the central Reply-Keyboard dispatcher in start.py."""
    _ = app
