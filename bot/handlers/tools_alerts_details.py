"""BME Tools / Alerts / Details Reply-Keyboard Handlers & Admin Controls (v2.1.0).

Strictly obeys:
- ZERO inline buttons anywhere in Tools, Alerts, Details, or Admin curation (100% ReplyKeyboardMarkup)
- Exact Section 17 BN & EN labels via bot.i18n.t() (no hard-coded user strings)
- Complete S1-S23 server-side state machine with stale-screen blocking & input validation
- Per-feature Premium gating via existing SubscriptionService + lock mark on non-premium keyboards
- Section kill switches (owner-only), Source Health (zero key material), and Curated Details manager
"""

from __future__ import annotations

import asyncio
import logging
import re
import weakref
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes

from bot.formatting import (
    DHAKA_TZ,
    ensure_utc,
    escape,
    extract_nonstable_amount_and_token,
    format_dhaka_event_datetime,
    format_price_unavailable_line,
    format_usd_value,
)
from bot.handlers.start import (
    check_premium_access_or_prompt,
    get_cached_user,
    is_non_premium_locked,
    show_main_menu,
)
from bot.i18n import normalize_lang, t, to_bn_digits
from bot.perf import GLOBAL_PERF, get_current_tap
from bot.security import resolve_user_role
from bot.services.market_data import (
    HYPE_PICKER_FIRST_SCREEN_COUNT,
    MarketDataService,
    VALID_CHART_INTERVALS,
    build_explorer_url,
    format_compact_number,
    format_compact_usd,
    format_dhaka_as_of,
    format_dhaka_date_human,
    format_dhaka_hour_label,
    format_percent_signed,
    format_token_price,
    to_decimal,
)
from bot.services.prices import is_stablecoin_token
from bot.services.registry import (
    VENUE_DISPLAY_LABELS,
    format_listing_lines,
    format_token_listing_block,
    resolve_token_listing_states,
)
from bot.services.subscription import is_feature_free_in_flags, mark_locked_label
from bot.ui import make_unique_button_labels, send_transient_screen, show_screen

logger = logging.getLogger(__name__)

# Free-text input states owned by Tools / Alerts / Details
TAD_TEXT_INPUT_SCREENS = frozenset(
    {
        "tad_search_input",
        "tad_price_alert_target_input",
        "tad_whale_amount_input",
        "tad_spike_pct_input",
        "tad_spike_mult_input",
    }
)

# Admin curated-detail free-text input states
ADMIN_CURATED_TEXT_INPUT_SCREENS = frozenset(
    {
        "adm_curated_add_input",
    }
)

DETAILS_PAGE_SIZE = 5
WHALE_MIN_FLOOR_USD = Decimal("1000")
WHALE_MAX_CEIL_USD = Decimal("100000000")
SPIKE_MIN_PCT = Decimal("1")
SPIKE_MAX_PCT = Decimal("500")
SPIKE_MIN_MULT = Decimal("1")
SPIKE_MAX_MULT = Decimal("100")

_BN_TO_ASCII_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


def _parse_user_decimal(raw: str) -> Decimal | None:
    s = (raw or "").strip().translate(_BN_TO_ASCII_DIGITS)
    s = s.replace(",", "").replace("$", "").replace("%", "").replace("x", "").replace("X", "").strip()
    if not s:
        return None
    try:
        d = Decimal(s)
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _get_market(context: ContextTypes.DEFAULT_TYPE) -> MarketDataService:
    md = context.bot_data.get("market_data")
    if md is None:
        ps = context.bot_data.get("price_service")
        http_cl = getattr(ps, "http", None) or context.bot_data.get("http_client")
        cfg = context.bot_data.get("settings")
        cg_keys = (
            cfg.coingecko_key_slots()
            if cfg is not None and hasattr(cfg, "coingecko_key_slots")
            else None
        )
        md = MarketDataService(
            db=context.bot_data.get("db"),
            http_client=http_cl,
            coingecko_keys=cg_keys,
            price_service=ps,
            gemini=context.bot_data.get("gemini"),
        )
        context.bot_data["market_data"] = md
    return md


async def _resolve_token_usd_price(
    context: ContextTypes.DEFAULT_TYPE,
    md: MarketDataService | None,
    symbol: str,
    *,
    tk: dict[str, Any] | None = None,
    contract_address: str | None = None,
    chain_id: str | int | None = None,
    chain_name: str | None = None,
    surface: str = "reward",
) -> Decimal | None:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    if is_stablecoin_token(sym):
        return Decimal("1")
    if tk is not None:
        tk_p = to_decimal(tk.get("price"))
        if tk_p is not None and tk_p > 0:
            return tk_p
    ps = context.bot_data.get("price_service") or (getattr(md, "price_service", None) if md is not None else None)
    if ps is not None and hasattr(ps, "resolve_reward_quote"):
        try:
            q = await ps.resolve_reward_quote(
                sym,
                contract_address=contract_address or ((tk or {}).get("contract_address") if tk else None),
                chain_id=chain_id if chain_id is not None else ((tk or {}).get("chain_id") if tk else None),
                chain_name=chain_name or ((tk or {}).get("chain_name") if tk else None),
                surface=surface,
                timeout_seconds=0.8,
                market_data=md,
            )
            if q is not None and to_decimal(getattr(q, "price_usd", None)) is not None:
                val = Decimal(str(q.price_usd))
                if val > 0:
                    return val
        except Exception:  # noqa: BLE001
            pass
    if md is not None and tk is None:
        try:
            spot_p = await md.get_spot_price_if_available(sym)
            if spot_p is not None and spot_p > 0:
                return spot_p
        except Exception:  # noqa: BLE001
            pass
    return None


_UPDATE_LANG_FLAGS_CACHE: weakref.WeakKeyDictionary[Any, tuple[str, str, bool, dict[str, bool]]] = weakref.WeakKeyDictionary()


async def _send_cold_chat_action(
    update: Update, context: ContextTypes.DEFAULT_TYPE, action: str = ChatAction.TYPING
) -> None:
    """Send immediate Telegram chat action ONLY on truly cold taps (<300ms target)."""
    bot = getattr(context, "bot", None)
    if bot is None or not hasattr(bot, "send_chat_action"):
        return
    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None) if chat is not None else None
    if chat_id is None and getattr(update, "effective_user", None) is not None:
        chat_id = update.effective_user.id
    if chat_id is None:
        return
    try:
        await bot.send_chat_action(chat_id=int(chat_id), action=action)
    except Exception:  # noqa: BLE001
        pass


def _abort_if_superseded() -> bool:
    """True when a newer tap from the same user arrived while this tap awaited upstream I/O."""
    if GLOBAL_PERF.is_tap_superseded():
        if (tm := get_current_tap()) is not None:
            tm.outcome = "coalesced"
        return True
    return False


async def _get_lang_and_lock_flags(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> tuple[str, str, bool, dict[str, bool]]:
    try:
        cached_val = _UPDATE_LANG_FLAGS_CACHE.get(update)
        if cached_val is not None:
            return cached_val
    except TypeError:
        cached_val = None
    uid = int(update.effective_user.id)
    user = await get_cached_user(context, uid)
    lang = normalize_lang((user or {}).get("language") or "en")
    role = await resolve_user_role(context, uid, update=update)
    sub_svc = context.bot_data.get("subscription_service")
    nonprem = await is_non_premium_locked(context, uid, role=role)
    flags: dict[str, bool] = {}
    if nonprem and sub_svc is not None and hasattr(sub_svc, "get_feature_flags"):
        flags = await sub_svc.get_feature_flags()
    res = (lang, role, nonprem, flags)
    try:
        _UPDATE_LANG_FLAGS_CACHE[update] = res
    except TypeError:
        pass
    return res


def _maybe_lock(label: str, feature_key: str, nonprem: bool, flags: dict[str, bool]) -> str:
    if not nonprem:
        return label
    is_free = is_feature_free_in_flags(flags, feature_key)
    return mark_locked_label(label, is_locked=not is_free)


async def _check_section_kill_switch(
    update: Update, context: ContextTypes.DEFAULT_TYPE, section: str, lang: str
) -> bool:
    """Return True if killed (and renders honest BN/EN maintenance screen), False if open."""
    sub_svc = context.bot_data.get("subscription_service")
    if sub_svc is not None and hasattr(sub_svc, "is_section_killed"):
        if await sub_svc.is_section_killed(section):
            sec_lbl = t(lang, f"home_{section}")
            home_lbl = t(lang, "common_home")
            await show_screen(
                update,
                context,
                screen=f"tad_{section}_killed",
                text=t(lang, "section_unavailable", section=sec_lbl),
                rows=[[home_lbl]],
                button_map={home_lbl: {"action": "main_menu"}},
                lang=lang,
            )
            return True
    return False


def _token_btn_label(tk: dict[str, Any], duplicate_syms: set[str] | frozenset[str] = ()) -> str:
    sym = str(tk.get("symbol") or "?").strip().upper()
    name = str(tk.get("name") or "").strip()
    chain = str(tk.get("chain_name") or "").strip()
    off = " [OFF]" if (tk.get("offline") or tk.get("offsell")) else ""
    is_spot = bool(tk.get("spot_listed") is True and tk.get("is_spot_only"))
    rk = tk.get("market_cap_rank")
    if sym in duplicate_syms:
        if is_spot:
            return f"{sym} · {name or 'Spot'} (Spot){off}"[:42]
        if name and name.upper() != sym and chain:
            return f"{sym} · {name} ({chain}){off}"[:42]
        if chain:
            return f"{sym} ({chain}){off}"[:42]
        if rk:
            return f"{sym} · {name or sym} (#{rk}){off}"[:42]
        if name and name.upper() != sym:
            return f"{sym} · {name}{off}"[:42]
    if is_spot:
        if name and name.upper() != sym:
            return f"{sym} · {name}"[:42]
        return f"{sym} (Spot)"[:42] if chain == "Spot" else sym[:42]
    if chain:
        return f"{sym} ({chain}){off}"[:42]
    if name and name.upper() != sym:
        return f"{sym} · {name}{off}"[:42]
    return f"{sym}{off}"[:42]


def _suggestion_btn_label(tk: dict[str, Any], duplicate_syms: set[str] | frozenset[str] = ()) -> str:
    sym = str(tk.get("symbol") or "?").strip().upper()
    name = str(tk.get("name") or sym).strip()
    chain = str(tk.get("chain_name") or "").strip()
    off = " [OFF]" if (tk.get("offline") or tk.get("offsell")) else ""
    if sym in duplicate_syms and chain:
        return f"{sym} · {name} ({chain}){off}"[:42]
    if name and name.upper() != sym:
        return f"{sym} ({name}){off}"[:42]
    if chain:
        return f"{sym} ({chain}){off}"[:42]
    return f"{sym}{off}"[:42]


def _duplicate_symbols(tokens: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> set[str]:
    counts: dict[str, int] = {}
    for tk in tokens:
        s = str(tk.get("symbol") or "").strip().upper()
        if s:
            counts[s] = counts.get(s, 0) + 1
    return {s for s, n in counts.items() if n > 1}


def _token_identity_kwargs(tk: dict[str, Any] | None) -> dict[str, Any]:
    if not tk:
        return {}
    venue_list = tk.get("trade_venues") or tk.get("candle_venues") or tk.get("price_venues") or ()
    return {
        "registry_id": str(tk.get("registry_id") or tk.get("token_id") or "") or None,
        "coingecko_id": str(tk.get("coingecko_id") or "") or None,
        "contract_address": str(tk.get("contract_address") or "") or None,
        "chain_id": str(tk.get("chain_id") or "") or None,
        "alpha_id": str(tk.get("alpha_id") or "") or None,
        "spot_base": str(tk.get("spot_base") or "") or None,
        "venue_hint": str(venue_list[0]) if venue_list else (str(tk.get("source") or "") or None),
    }


def _listing_summary_line(tk: dict[str, Any] | None, lang: str, *, md: MarketDataService | None = None) -> str:
    snap = getattr(md, "_registry_snapshot", None) if md is not None else None
    a_s, s_s = resolve_token_listing_states(tk, snapshot=snap)
    lines = format_listing_lines(a_s, s_s, lang)
    return " · ".join(lines)


def _listing_block(tk: dict[str, Any] | None, lang: str, *, md: MarketDataService | None = None) -> str:
    snap = getattr(md, "_registry_snapshot", None) if md is not None else None
    return format_token_listing_block(tk, lang, snapshot=snap)


def _venue_display(venue: str | None) -> str:
    v = str(venue or "").strip()
    return VENUE_DISPLAY_LABELS.get(v, v) if v else ""


async def _get_cached_alert_settings(db: Any, cache: Any | None, uid: int, *, init_defaults: bool = False) -> dict[str, Any]:
    if cache is not None and hasattr(cache, "get_user_alert_settings"):
        hit, val = cache.get_user_alert_settings(uid)
        if hit and val is not None:
            return val
    cfg = await db.get_user_alert_settings(uid)
    if init_defaults and not cfg.get("initialized", False):
        cfg = await db.upsert_user_alert_settings(
            uid,
            price_alert_enabled=True,
            whale_alert_enabled=True,
            spike_alert_enabled=True,
            initialized=True,
        )
    if cache is not None and hasattr(cache, "set_user_alert_settings"):
        cache.set_user_alert_settings(uid, cfg)
    return cfg


async def _list_cached_user_alerts(db: Any, cache: Any | None, kind: str, uid: int) -> list[dict[str, Any]]:
    if cache is not None and hasattr(cache, "get_user_alerts"):
        hit, val = cache.get_user_alerts(kind, uid)
        if hit and val is not None:
            return val
    if kind == "price":
        rows = await db.list_price_alerts(user_id=uid)
    elif kind == "whale":
        rows = await db.list_whale_alerts(user_id=uid)
    else:
        rows = await db.list_spike_alerts(user_id=uid)
    if cache is not None and hasattr(cache, "set_user_alerts"):
        cache.set_user_alerts(kind, uid, rows)
    return rows


async def _list_curated_cached(
    db: Any, cache: Any | None, kind: str, *, registry_id: str | None = None, symbol: str | None = None, limit: int = 1
) -> list[dict[str, Any]]:
    if not hasattr(db, "list_curated_details"):
        return []
    if cache is not None and hasattr(cache, "get_curated_list"):
        try:
            c_refs = getattr(db, "_curated_caches", None)
            if c_refs is None:
                c_refs = weakref.WeakSet()
                setattr(db, "_curated_caches", c_refs)
            c_refs.add(cache)
        except Exception:
            pass
        hit, val = cache.get_curated_list(kind, registry_id=registry_id, symbol=symbol)
        if hit and val is not None:
            return val
    rows = await db.list_curated_details(
        kind=kind, registry_id=registry_id, symbol=symbol, published_only=True, limit=limit
    )
    if cache is not None and hasattr(cache, "set_curated_list"):
        cache.set_curated_list(kind, rows, registry_id=registry_id, symbol=symbol)
    return rows


# =====================================================================
# SECTION MENUS: S2 (TOOLS), S11 (ALERTS), S19 (DETAILS)
# =====================================================================
async def show_tools_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lang, _, nonprem, flags = await _get_lang_and_lock_flags(update, context)
    if await _check_section_kill_switch(update, context, "tools", lang):
        return
    cache = context.bot_data.get("cache")
    flags_sig = tuple(sorted((k, bool(v)) for k, v in flags.items())) if nonprem else ()
    rk = ("tools_menu", lang, bool(nonprem), flags_sig)
    if cache is not None and hasattr(cache, "get_rendered_screen"):
        hit, payload = cache.get_rendered_screen(rk)
        if hit and isinstance(payload, tuple) and len(payload) == 3:
            GLOBAL_PERF.record_surface_cache("tools_menu", hit=True)
            title, rows, bmap = payload
            await show_screen(update, context, screen="tad_tools_menu", text=title, rows=rows, button_map=bmap, lang=lang)
            return
        GLOBAL_PERF.record_surface_cache("tools_menu", hit=False)

    b_price = _maybe_lock(t(lang, "tools_price"), "tools_price", nonprem, flags)
    b_chart = _maybe_lock(t(lang, "tools_chart"), "tools_chart", nonprem, flags)
    b_hourly = _maybe_lock(t(lang, "tools_hourly"), "tools_hourly", nonprem, flags)
    b_search = _maybe_lock(t(lang, "tools_search"), "tools_search", nonprem, flags)
    b_info = _maybe_lock(t(lang, "tools_info"), "tools_info", nonprem, flags)
    b_top = _maybe_lock(t(lang, "tools_top"), "tools_top_losers", nonprem, flags)
    b_back = t(lang, "common_back")
    b_home = t(lang, "common_home")

    rows = [
        [b_price, b_chart],
        [b_hourly, b_search],
        [b_info, b_top],
        [b_back, b_home],
    ]
    bmap = {
        b_price: {"action": "tad_pick_token", "feature": "tools_price"},
        b_chart: {"action": "tad_pick_token", "feature": "tools_chart"},
        b_hourly: {"action": "tad_pick_token", "feature": "tools_hourly"},
        b_search: {"action": "tad_search_start", "return_to": "tools_price"},
        b_info: {"action": "tad_pick_token", "feature": "tools_info"},
        b_top: {"action": "tad_top_losers"},
        b_back: {"action": "main_menu"},
        b_home: {"action": "main_menu"},
    }
    title = t(lang, "tools_menu_title")
    if cache is not None and hasattr(cache, "set_rendered_screen"):
        cache.set_rendered_screen(rk, (title, rows, bmap))
    await show_screen(
        update,
        context,
        screen="tad_tools_menu",
        text=title,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def show_alerts_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lang, _, nonprem, flags = await _get_lang_and_lock_flags(update, context)
    if await _check_section_kill_switch(update, context, "alerts", lang):
        return
    uid = int(update.effective_user.id)
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    cfg = await _get_cached_alert_settings(db, cache, uid, init_defaults=True)

    b_price = _maybe_lock(t(lang, "alerts_price"), "alerts_price", nonprem, flags)
    b_whale = _maybe_lock(t(lang, "alerts_whale"), "alerts_whale", nonprem, flags)
    b_spike = _maybe_lock(t(lang, "alerts_spike"), "alerts_spike", nonprem, flags)
    b_mine = t(lang, "alerts_mine")
    b_back = t(lang, "common_back")
    b_home = t(lang, "common_home")

    st_on = t(lang, "alert_on")
    st_off = t(lang, "alert_off")
    summary = t(
        lang,
        "alerts_master_summary",
        p=st_on if cfg["price_alert_enabled"] else st_off,
        w=st_on if cfg["whale_alert_enabled"] else st_off,
        s=st_on if cfg["spike_alert_enabled"] else st_off,
    )
    rows = [
        [b_price, b_whale],
        [b_spike, b_mine],
        [b_back, b_home],
    ]
    bmap = {
        b_price: {"action": "tad_price_alert_list"},
        b_whale: {"action": "tad_whale_list"},
        b_spike: {"action": "tad_spike_list"},
        b_mine: {"action": "tad_my_alerts"},
        b_back: {"action": "main_menu"},
        b_home: {"action": "main_menu"},
    }
    await show_screen(
        update,
        context,
        screen="tad_alerts_menu",
        text=f"{t(lang, 'alerts_menu_title')}\n\n{summary}",
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def show_details_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lang, _, nonprem, flags = await _get_lang_and_lock_flags(update, context)
    if await _check_section_kill_switch(update, context, "details", lang):
        return
    cache = context.bot_data.get("cache")
    flags_sig = tuple(sorted((k, bool(v)) for k, v in flags.items())) if nonprem else ()
    rk = ("details_menu", lang, bool(nonprem), flags_sig)
    if cache is not None and hasattr(cache, "get_rendered_screen"):
        hit, payload = cache.get_rendered_screen(rk)
        if hit and isinstance(payload, tuple) and len(payload) == 3:
            GLOBAL_PERF.record_surface_cache("details_menu", hit=True)
            title, rows, bmap = payload
            await show_screen(update, context, screen="tad_details_menu", text=title, rows=rows, button_map=bmap, lang=lang)
            return
        GLOBAL_PERF.record_surface_cache("details_menu", hit=False)

    b_air = _maybe_lock(t(lang, "details_airdrops"), "details_airdrops", nonprem, flags)
    b_upc = _maybe_lock(t(lang, "details_upcoming"), "details_upcoming", nonprem, flags)
    b_prj = _maybe_lock(t(lang, "details_project"), "details_project", nonprem, flags)
    b_bck = _maybe_lock(t(lang, "details_backers"), "details_backers", nonprem, flags)
    b_unl = _maybe_lock(t(lang, "details_unlocks"), "details_unlocks", nonprem, flags)
    b_back = t(lang, "common_back")
    b_home = t(lang, "common_home")

    rows = [
        [b_air, b_upc],
        [b_prj, b_bck],
        [b_unl],
        [b_back, b_home],
    ]
    bmap = {
        b_air: {"action": "tad_airdrops_list", "page": 0},
        b_upc: {"action": "tad_upcoming_list", "page": 0},
        b_prj: {"action": "tad_pick_token", "feature": "details_project"},
        b_bck: {"action": "tad_pick_token", "feature": "details_backers"},
        b_unl: {"action": "tad_pick_token", "feature": "details_unlocks"},
        b_back: {"action": "main_menu"},
        b_home: {"action": "main_menu"},
    }
    title = t(lang, "details_menu_title")
    if cache is not None and hasattr(cache, "set_rendered_screen"):
        cache.set_rendered_screen(rk, (title, rows, bmap))
    await show_screen(
        update,
        context,
        screen="tad_details_menu",
        text=title,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


# =====================================================================
# SHARED TOKEN PICKER (S3) & SEARCH (S4 / S5)
# =====================================================================
def _feature_back_action(feature: str) -> str:
    if feature.startswith("whale_add_token:"):
        return "tad_whale_list"
    if feature.startswith("alerts_"):
        return "tad_alerts_menu"
    if feature.startswith("details_"):
        return "tad_details_menu"
    return "tad_tools_menu"


async def show_token_picker(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    feature: str,
    *,
    page: int = 0,
) -> None:
    lang, role, _, _ = await _get_lang_and_lock_flags(update, context)
    gate_feat = "alerts_whale" if feature.startswith("whale_add_token:") else feature
    if not await check_premium_access_or_prompt(update, context, gate_feat, role=role):
        return

    md = _get_market(context)
    cache = context.bot_data.get("cache")
    reg_snap = getattr(md, "_registry_snapshot", None)
    alpha_snap = getattr(md, "_alpha_snapshot", None)
    pk = None
    if page == 0 and getattr(md, "_registry_ready", False) and reg_snap is not None and cache is not None and hasattr(cache, "get_rendered_screen"):
        pk = ("picker_p1", feature, lang, HYPE_PICKER_FIRST_SCREEN_COUNT, id(reg_snap), id(alpha_snap))
        hit_p, p_val = cache.get_rendered_screen(pk)
        if hit_p and isinstance(p_val, tuple) and len(p_val) == 3:
            GLOBAL_PERF.record_surface_cache("picker_p1", hit=True)
            txt_c, rows_c, bmap_c = p_val
            await show_screen(
                update, context, screen="tad_token_pick", text=txt_c, rows=rows_c, button_map=bmap_c, lang=lang, state_json={"feature": feature, "page": page}
            )
            return
        GLOBAL_PERF.record_surface_cache("picker_p1", hit=False)

    if md.is_alpha_list_cold():
        await _send_cold_chat_action(update, context, ChatAction.TYPING)
    if reg_snap is None and not getattr(md, "_registry_ready", False):
        await send_transient_screen(update, context, t(lang, "cold_loading"))
    default_tokens, total_pages, _, _ = await md.get_hype_picker_defaults(
        feature, page=page, page_size=HYPE_PICKER_FIRST_SCREEN_COUNT
    )
    if _abort_if_superseded():
        return
    dups = _duplicate_symbols(default_tokens)
    items = [(_token_btn_label(tk, dups), str(tk.get("registry_id") or tk["token_id"])) for tk in default_tokens]
    unique_items = make_unique_button_labels(items)

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    cur_row: list[str] = []
    for lbl, tid in unique_items:
        cur_row.append(lbl)
        bmap[lbl] = {"action": "tad_open_token_feature", "feature": feature, "token_id": tid}
        if len(cur_row) == 2:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)

    search_lbl = t(lang, "tools_search")
    back_lbl = t(lang, "common_back")
    home_lbl = t(lang, "common_home")
    if total_pages > 1:
        nav_row: list[str] = []
        if page > 0:
            p_lbl = t(lang, "common_prev")
            nav_row.append(p_lbl)
            bmap[p_lbl] = {"action": "tad_pick_token", "feature": feature, "page": page - 1}
        if page + 1 < total_pages:
            n_lbl = t(lang, "common_next")
            nav_row.append(n_lbl)
            bmap[n_lbl] = {"action": "tad_pick_token", "feature": feature, "page": page + 1}
        if nav_row:
            rows.append(nav_row)

    rows.append([search_lbl])
    rows.append([back_lbl, home_lbl])
    bmap[search_lbl] = {"action": "tad_search_start", "return_to": feature}
    bmap[back_lbl] = {"action": _feature_back_action(feature)}
    bmap[home_lbl] = {"action": "main_menu"}
    prompt_txt = t(lang, "token_pick_prompt")
    if pk is not None and cache is not None and hasattr(cache, "set_rendered_screen"):
        cache.set_rendered_screen(pk, (prompt_txt, rows, bmap), ttl=30.0)

    await show_screen(
        update,
        context,
        screen="tad_token_pick",
        text=prompt_txt,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"feature": feature, "page": page},
    )


async def show_search_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, return_to: str = "tools_price"
) -> None:
    lang, role, _, _ = await _get_lang_and_lock_flags(update, context)
    gate_feat = "tools_search" if return_to == "tools_price" else ("alerts_whale" if return_to.startswith("whale_add_token:") else return_to)
    if not await check_premium_access_or_prompt(update, context, gate_feat, role=role):
        return
    cancel_lbl = t(lang, "common_cancel")
    back_lbl = t(lang, "common_back")
    home_lbl = t(lang, "common_home")
    await show_screen(
        update,
        context,
        screen="tad_search_input",
        text=t(lang, "search_prompt"),
        rows=[[cancel_lbl], [back_lbl, home_lbl]],
        button_map={
            cancel_lbl: {"action": "tad_pick_token", "feature": return_to},
            back_lbl: {"action": _feature_back_action(return_to)},
            home_lbl: {"action": "main_menu"},
        },
        lang=lang,
        state_json={"return_to": return_to},
        ttl_seconds=300,
    )


async def handle_search_query(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any], raw_query: str
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    st = session.get("state_json") or {}
    return_to = str(st.get("return_to") or "tools_price")
    q = (raw_query or "").strip()
    if not q or len(q) > 120 or not any(ch.isalnum() for ch in q) or any(ord(c) < 32 for c in q):
        cancel_lbl = t(lang, "common_cancel")
        back_lbl = t(lang, "common_back")
        home_lbl = t(lang, "common_home")
        await show_screen(
            update,
            context,
            screen="tad_search_input",
            text=f"{t(lang, 'search_invalid')}\n\n{t(lang, 'search_prompt')}",
            rows=[[cancel_lbl], [back_lbl, home_lbl]],
            button_map={
                cancel_lbl: {"action": "tad_pick_token", "feature": return_to},
                back_lbl: {"action": _feature_back_action(return_to)},
                home_lbl: {"action": "main_menu"},
            },
            lang=lang,
            state_json={"return_to": return_to},
            ttl_seconds=300,
        )
        return

    md = _get_market(context)
    if md.is_alpha_list_cold():
        await _send_cold_chat_action(update, context, ChatAction.TYPING)
    if getattr(md, "_registry_snapshot", None) is None and not getattr(md, "_registry_ready", False):
        await send_transient_screen(update, context, t(lang, "cold_loading"))
    outcome = await md.search_tokens_unified(q, feature=return_to, limit=10)
    if _abort_if_superseded():
        return
    again_lbl = t(lang, "btn_search_again")
    back_lbl = t(lang, "common_back")
    home_lbl = t(lang, "common_home")

    if outcome.kind == "suggestions" and outcome.suggestions:
        sugg = list(outcome.suggestions[:5])
        dups = _duplicate_symbols(sugg)
        items = [(_suggestion_btn_label(tk, dups), str(tk.get("registry_id") or tk["token_id"])) for tk in sugg]
        unique_items = make_unique_button_labels(items)
        rows: list[list[str]] = []
        bmap: dict[str, dict[str, Any]] = {}
        cur_row: list[str] = []
        for lbl, tid in unique_items:
            cur_row.append(lbl)
            bmap[lbl] = {"action": "tad_open_token_feature", "feature": return_to, "token_id": tid}
            if len(cur_row) == 2:
                rows.append(cur_row)
                cur_row = []
        if cur_row:
            rows.append(cur_row)
        rows.append([again_lbl])
        rows.append([back_lbl, home_lbl])
        bmap[again_lbl] = {"action": "tad_search_start", "return_to": return_to}
        bmap[back_lbl] = {"action": "tad_pick_token", "feature": return_to}
        bmap[home_lbl] = {"action": "main_menu"}
        if len(sugg) == 1:
            txt = t(
                lang,
                "search_suggest_single",
                typed=escape(q[:48]),
                sym=escape(str(sugg[0].get("symbol") or "").upper()),
                name=escape(str(sugg[0].get("name") or sugg[0].get("symbol") or "")),
            )
        else:
            txt = t(lang, "search_suggest_multi", typed=escape(q[:48]))
        await show_screen(
            update,
            context,
            screen="tad_search_results",
            text=txt,
            rows=rows,
            button_map=bmap,
            lang=lang,
            state_json={"return_to": return_to, "query": q[:64]},
        )
        return

    if outcome.kind != "exact_list" or not outcome.matches:
        defs = list(outcome.defaults[:8])
        dups = _duplicate_symbols(defs)
        items = [(_token_btn_label(tk, dups), str(tk.get("registry_id") or tk["token_id"])) for tk in defs]
        unique_items = make_unique_button_labels(items)
        rows = []
        bmap = {}
        cur_row = []
        for lbl, tid in unique_items:
            cur_row.append(lbl)
            bmap[lbl] = {"action": "tad_open_token_feature", "feature": return_to, "token_id": tid}
            if len(cur_row) == 2:
                rows.append(cur_row)
                cur_row = []
        if cur_row:
            rows.append(cur_row)
        wider_lbl = t(lang, "btn_search_wider")
        rows.append([again_lbl, wider_lbl])
        rows.append([back_lbl, home_lbl])
        bmap[again_lbl] = {"action": "tad_search_start", "return_to": return_to}
        bmap[wider_lbl] = {"action": "tad_search_wider", "query": q[:64], "return_to": return_to}
        bmap[back_lbl] = {"action": "tad_pick_token", "feature": return_to}
        bmap[home_lbl] = {"action": "main_menu"}
        msg_key = "search_contract_no_match" if outcome.is_contract_query else "search_no_match"
        await show_screen(
            update,
            context,
            screen="tad_search_results",
            text=t(lang, msg_key, typed=escape(q[:48])),
            rows=rows,
            button_map=bmap,
            lang=lang,
            state_json={"return_to": return_to, "query": q[:64]},
        )
        return

    matches = list(outcome.matches)
    dups = _duplicate_symbols(matches)
    items = [(_token_btn_label(tk, dups), str(tk.get("registry_id") or tk["token_id"])) for tk in matches]
    unique_items = make_unique_button_labels(items)
    rows = []
    bmap = {}
    cur_row = []
    for lbl, tid in unique_items:
        cur_row.append(lbl)
        bmap[lbl] = {"action": "tad_open_token_feature", "feature": return_to, "token_id": tid}
        if len(cur_row) == 2:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)

    rows.append([again_lbl])
    rows.append([back_lbl, home_lbl])
    bmap[again_lbl] = {"action": "tad_search_start", "return_to": return_to}
    bmap[back_lbl] = {"action": _feature_back_action(return_to)}
    bmap[home_lbl] = {"action": "main_menu"}

    res_lines = [t(lang, "search_results_header", n=len(matches)), ""]
    for idx_m, m_tk in enumerate(matches[:6], 1):
        m_sym = escape(str(m_tk.get("symbol") or "").upper())
        m_name = escape(str(m_tk.get("name") or m_sym))
        m_chain = f" ({escape(str(m_tk['chain_name']))})" if m_tk.get("chain_name") else ""
        res_lines.append(f"{idx_m}. <b>{m_sym}</b> · {m_name}{m_chain}")
        res_lines.append(f"   {_listing_summary_line(m_tk, lang, md=md)}")

    await show_screen(
        update,
        context,
        screen="tad_search_results",
        text="\n".join(res_lines),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"return_to": return_to, "query": q[:64]},
    )


async def handle_search_wider(
    update: Update, context: ContextTypes.DEFAULT_TYPE, query: str, return_to: str
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    md = _get_market(context)
    coins = await md.search_coingecko_wider(query)
    again_lbl = t(lang, "btn_search_again")
    back_lbl = t(lang, "common_back")
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    if not coins:
        txt = (
            t(lang, "search_not_found", query=escape(query))
            if md.cg_pool.has_any_key
            else (
                "ℹ️ এই মুহূর্তে CoinGecko সার্চ উপলব্ধ নয়। কয়েনটির contract address পাঠিয়ে আবার খুঁজতে পারেন।"
                if lang == "bn"
                else "ℹ️ CoinGecko wider search is temporarily unavailable. You can paste a contract address to search."
            )
        )
    else:
        lines = [t(lang, "search_results_header", n=len(coins)), ""]
        for i, c in enumerate(coins, 1):
            lines.append(f"{i}. <b>{escape(c['symbol'])}</b> ({escape(c['name'])})")
            reg_c = md._registry_snapshot.lookup(f"cg:{c['id']}") if md._registry_snapshot else None
            if reg_c:
                lines.append(f"   {_listing_summary_line(reg_c, lang, md=md)}")
        lines.append("")
        lines.append(t(lang, "coingecko_attr"))
        txt = "\n".join(lines)
    rows.append([again_lbl, back_lbl])
    bmap[again_lbl] = {"action": "tad_search_start", "return_to": return_to}
    bmap[back_lbl] = {"action": _feature_back_action(return_to)}
    await show_screen(
        update,
        context,
        screen="tad_search_results",
        text=txt,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


# =====================================================================
# 7.1 PRICE CARD (S6)
# =====================================================================
def render_price_card_text(
    token: dict[str, Any],
    lang: str,
    fetched_at: datetime,
    *,
    spot_price: Decimal | None = None,
    quote: dict[str, Any] | None = None,
    snapshot: Any | None = None,
) -> str:
    norm = normalize_lang(lang)
    sym = escape(str(token.get("symbol") or "").upper())
    name = escape(str(token.get("name") or sym))
    q = quote or {}
    raw_price = q.get("price") if q.get("price") is not None else token.get("price")
    raw_pct = q.get("percent_change_24h") if q.get("percent_change_24h") is not None else token.get("percent_change_24h")
    raw_hi = q.get("price_high_24h") if q.get("price_high_24h") is not None else token.get("price_high_24h")
    raw_lo = q.get("price_low_24h") if q.get("price_low_24h") is not None else token.get("price_low_24h")
    raw_vol = q.get("volume_24h") if q.get("volume_24h") is not None else token.get("volume_24h")
    raw_mcap = q.get("market_cap") if q.get("market_cap") is not None else token.get("market_cap")
    raw_liq = q.get("liquidity") if q.get("liquidity") is not None else token.get("liquidity")
    eff_spot = spot_price if spot_price is not None else q.get("spot_price")

    price_s = format_token_price(raw_price)
    pct_s = format_percent_signed(raw_pct)
    hi_s = format_token_price(raw_hi)
    lo_s = format_token_price(raw_lo)
    vol_s = format_compact_usd(raw_vol)
    mcap_s = format_compact_usd(raw_mcap)
    liq_s = format_compact_usd(raw_liq)
    as_of = format_dhaka_as_of(q.get("fetched_at") or fetched_at, norm)
    listing_block = format_token_listing_block(token, norm, snapshot=snapshot)

    lines = [f"💲 <b>{sym}</b> ({name})", listing_block]
    if token.get("offline") or token.get("offsell"):
        lines.append(t(norm, "token_offline_badge"))

    is_alpha = bool(token.get("alpha_id")) or token.get("alpha_listed") is True
    is_spot = token.get("spot_listed") is True
    src_lbl = _venue_display(str(q.get("source") or token.get("source") or ""))

    if raw_price is None and eff_spot is None:
        lines.append(format_price_unavailable_line(sym, norm))
        lines.append(as_of)
        return "\n".join(lines)

    if norm == "bn":
        if is_alpha and raw_price is not None:
            lines.append(f"Alpha দাম: <b>{price_s}</b>  ({pct_s} ২৪ ঘণ্টায়)")
            if eff_spot is not None:
                lines.append(f"Spot দাম: <b>{format_token_price(eff_spot)}</b>")
        elif is_spot and (eff_spot is not None or raw_price is not None):
            sp_val = eff_spot if eff_spot is not None else raw_price
            lines.append(f"Spot দাম: <b>{format_token_price(sp_val)}</b>  ({pct_s} ২৪ ঘণ্টায়)")
        else:
            src_tag = f" ({escape(src_lbl)})" if src_lbl else ""
            lines.append(f"দাম{src_tag}: <b>{price_s}</b>  ({pct_s} ২৪ ঘণ্টায়)")
        if hi_s != "—" or lo_s != "—":
            lines.append(f"২৪ ঘণ্টা সর্বোচ্চ: {hi_s} · সর্বনিম্ন: {lo_s}")
        if vol_s != "—":
            lines.append(f"২৪ ঘণ্টা volume: {vol_s}")
    else:
        if is_alpha and raw_price is not None:
            lines.append(f"Alpha price: <b>{price_s}</b> ({pct_s} in 24h)")
            if eff_spot is not None:
                lines.append(f"Spot price: <b>{format_token_price(eff_spot)}</b>")
        elif is_spot and (eff_spot is not None or raw_price is not None):
            sp_val = eff_spot if eff_spot is not None else raw_price
            lines.append(f"Spot price: <b>{format_token_price(sp_val)}</b> ({pct_s} in 24h)")
        else:
            src_tag = f" ({escape(src_lbl)})" if src_lbl else ""
            lines.append(f"Price{src_tag}: <b>{price_s}</b> ({pct_s} in 24h)")
        if hi_s != "—" or lo_s != "—":
            lines.append(f"24h high: {hi_s} · low: {lo_s}")
        if vol_s != "—":
            lines.append(f"24h volume: {vol_s}")

    cap_parts: list[str] = []
    if mcap_s != "—":
        cap_parts.append(f"Market cap: {mcap_s}")
    if liq_s != "—":
        cap_parts.append(f"Liquidity: {liq_s}")
    if cap_parts:
        lines.append(" · ".join(cap_parts))
    if src_lbl and (is_alpha or is_spot) and norm == "en":
        lines.append(f"Source: {escape(src_lbl)}")
    elif src_lbl and (is_alpha or is_spot):
        lines.append(f"উৎস: {escape(src_lbl)}")
    lines.append(as_of)
    return "\n".join(lines)


async def show_price_card(
    update: Update, context: ContextTypes.DEFAULT_TYPE, token_id: str
) -> None:
    lang, role, nonprem, flags = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "tools_price", role=role):
        return
    md = _get_market(context)
    if md.is_alpha_list_cold():
        await _send_cold_chat_action(update, context, ChatAction.TYPING)
    if getattr(md, "_registry_snapshot", None) is None and not getattr(md, "_registry_ready", False):
        await send_transient_screen(update, context, t(lang, "cold_loading"))
    tk, fetched_at, _ = await md.get_token_by_id(token_id)
    if _abort_if_superseded():
        return
    if tk is None:
        await show_screen(
            update,
            context,
            screen="tad_tools_error",
            text=t(lang, "token_not_found"),
            rows=[[t(lang, "tools_search"), t(lang, "common_back")]],
            button_map={
                t(lang, "tools_search"): {"action": "tad_search_start", "return_to": "tools_price"},
                t(lang, "common_back"): {"action": "tad_tools_menu"},
            },
            lang=lang,
        )
        return

    quote = await md.get_universal_quote(tk)
    if _abort_if_superseded():
        return
    text = render_price_card_text(
        tk,
        lang,
        fetched_at,
        spot_price=quote.get("spot_price"),
        quote=quote,
        snapshot=md._registry_snapshot,
    )

    eff_tid = str(tk.get("registry_id") or tk.get("token_id") or token_id)
    b_chart = _maybe_lock(t(lang, "tools_chart"), "tools_chart", nonprem, flags)
    b_info = _maybe_lock(t(lang, "tools_info"), "tools_info", nonprem, flags)
    b_alert = _maybe_lock(t(lang, "set_price_alert"), "alerts_price", nonprem, flags)
    b_ref = t(lang, "common_refresh")
    b_back = t(lang, "common_back")

    rows = [
        [b_chart, b_info],
        [b_alert, b_ref],
        [b_back],
    ]
    bmap = {
        b_chart: {"action": "tad_chart_view", "token_id": eff_tid, "interval": "1h"},
        b_info: {"action": "tad_info_card", "token_id": eff_tid},
        b_alert: {"action": "tad_price_alert_dir", "token_id": eff_tid},
        b_ref: {"action": "tad_price_card", "token_id": eff_tid},
        b_back: {"action": "tad_tools_menu"},
    }
    await show_screen(
        update,
        context,
        screen="tad_price_card",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"token_id": eff_tid},
    )


# =====================================================================
# 7.2 CHART VIEW (S7)
# =====================================================================
async def show_chart_view(
    update: Update, context: ContextTypes.DEFAULT_TYPE, token_id: str, interval: str = "1h"
) -> None:
    lang, role, nonprem, flags = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "tools_chart", role=role):
        return
    iv = VALID_CHART_INTERVALS.get(str(interval).lower(), "1h")
    md = _get_market(context)
    sent_cold_action = False
    if md.is_alpha_list_cold():
        await _send_cold_chat_action(update, context, ChatAction.UPLOAD_PHOTO)
        sent_cold_action = True
    if getattr(md, "_registry_snapshot", None) is None and not getattr(md, "_registry_ready", False):
        await send_transient_screen(update, context, t(lang, "cold_loading"))
        sent_cold_action = True
    tk, _, _ = await md.get_token_by_id(token_id)
    if _abort_if_superseded():
        return
    if tk is None:
        await show_tools_menu(update, context)
        return
    eff_tid = str(tk.get("registry_id") or tk.get("token_id") or token_id)
    if not sent_cold_action and md.is_klines_cold(tk, iv, limit=96 if iv in ("15m", "1h") else 90):
        await _send_cold_chat_action(update, context, ChatAction.UPLOAD_PHOTO)

    png_bytes, klines, fetched_at, _ = await md.get_chart_png(tk, iv)
    if _abort_if_superseded():
        return
    sym = escape(str(tk["symbol"]).upper())
    b_price = _maybe_lock(t(lang, "tools_price"), "tools_price", nonprem, flags)
    b_info = _maybe_lock(t(lang, "tools_info"), "tools_info", nonprem, flags)
    b_alert = _maybe_lock(t(lang, "set_price_alert"), "alerts_price", nonprem, flags)
    b_back = t(lang, "common_back")

    if not png_bytes or not klines:
        caps = md.get_token_capabilities(tk)
        listing_block = _listing_block(tk, lang, md=md)
        if not caps["has_klines"]:
            msg_txt = f"{t(lang, 'chart_unavailable_token', symbol=sym)}\n{listing_block}"
        else:
            msg_txt = f"{t(lang, 'chart_empty', symbol=sym, interval=iv)}\n{listing_block}"
        await show_screen(
            update,
            context,
            screen="tad_chart_view",
            text=msg_txt,
            rows=[[b_price, b_info], [b_back]],
            button_map={
                b_price: {"action": "tad_price_card", "token_id": eff_tid},
                b_info: {"action": "tad_info_card", "token_id": eff_tid},
                b_back: {"action": "tad_tools_menu"},
            },
            lang=lang,
            state_json={"token_id": eff_tid, "interval": iv},
        )
        return

    last_p = format_token_price(klines[-1]["close"])
    pct_s = format_percent_signed(tk.get("percent_change_24h"))
    as_of = format_dhaka_as_of(fetched_at, lang)
    venue_lbl = _venue_display(str(klines[-1].get("venue") or tk.get("source") or ""))
    listing_block = _listing_block(tk, lang, md=md)
    if lang == "bn":
        src_line = f"\nউৎস: {escape(venue_lbl)}" if venue_lbl else ""
        caption = f"📈 <b>{sym}</b> · {iv} chart\n{listing_block}\nশেষ দাম: <b>{last_p}</b> ({pct_s} ২৪ ঘণ্টায়){src_line}\n{as_of}"
    else:
        src_line = f"\nSource: {escape(venue_lbl)}" if venue_lbl else ""
        caption = f"📈 <b>{sym}</b> · {iv} chart\n{listing_block}\nLast price: <b>{last_p}</b> ({pct_s} in 24h){src_line}\n{as_of}"

    rows = [
        ["15m", "1h", "4h", "1d"],
        [b_price, b_info],
        [b_alert, b_back],
    ]
    bmap = {
        "15m": {"action": "tad_chart_view", "token_id": eff_tid, "interval": "15m"},
        "1h": {"action": "tad_chart_view", "token_id": eff_tid, "interval": "1h"},
        "4h": {"action": "tad_chart_view", "token_id": eff_tid, "interval": "4h"},
        "1d": {"action": "tad_chart_view", "token_id": eff_tid, "interval": "1d"},
        b_price: {"action": "tad_price_card", "token_id": eff_tid},
        b_info: {"action": "tad_info_card", "token_id": eff_tid},
        b_alert: {"action": "tad_price_alert_dir", "token_id": eff_tid},
        b_back: {"action": "tad_tools_menu"},
    }
    await show_screen(
        update,
        context,
        screen="tad_chart_view",
        text=caption,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"token_id": eff_tid, "interval": iv},
        photo_bytes=png_bytes,
        photo_file_id_key=("chart", eff_tid, iv, int(klines[-1]["open_time_ms"])),
    )


# =====================================================================
# 7.3 HOURLY VOLUME (S8)
# =====================================================================
def render_hourly_volume_caption(
    token: dict[str, Any],
    metrics: dict[str, Any],
    lang: str,
    fetched_at: datetime,
    *,
    snapshot: Any | None = None,
) -> str:
    norm = normalize_lang(lang)
    sym = escape(str(token["symbol"]).upper())
    busiest = metrics.get("busiest")
    latest = metrics.get("latest_complete")
    cur_inc = metrics.get("current_incomplete")
    mult = metrics.get("multiple")
    complete_cnt = int(metrics.get("complete_count") or 0)
    venue_lbl = _venue_display(str(metrics.get("venue") or ""))
    listing_block = format_token_listing_block(token, norm, snapshot=snapshot)

    lines = [
        (
            f"🕐 <b>{sym}</b> ঘণ্টা অনুযায়ী volume (শেষ ২৪ ঘণ্টা)"
            if norm == "bn"
            else f"🕐 <b>{sym}</b> hourly volume (last 24 hours)"
        ),
        listing_block,
    ]
    if busiest:
        h_lbl = format_dhaka_hour_label(busiest["open_time_dt"], norm)
        v_lbl = format_compact_usd(busiest["volume_usd"])
        lines.append(f"সবচেয়ে বেশি: {h_lbl} · <b>{v_lbl}</b>" if norm == "bn" else f"Busiest hour: {h_lbl} · <b>{v_lbl}</b>")
    if latest:
        v_lbl = format_compact_usd(latest["volume_usd"])
        if mult is not None:
            mult_txt = f" (স্বাভাবিকের {mult} গুণ)" if norm == "bn" else f" ({mult}x normal)"
        else:
            mult_txt = ""
        lines.append(
            f"সর্বশেষ সম্পূর্ণ ঘণ্টা: <b>{v_lbl}</b>{mult_txt}"
            if norm == "bn"
            else f"Latest complete hour: <b>{v_lbl}</b>{mult_txt}"
        )
    if cur_inc:
        v_lbl = format_compact_usd(cur_inc["volume_usd"])
        lines.append(
            f"চলমান ঘণ্টা এখন পর্যন্ত (অসম্পূর্ণ): {v_lbl}"
            if norm == "bn"
            else f"Current hour so far (incomplete): {v_lbl}"
        )
    if complete_cnt < 6:
        lines.append(t(norm, "hourly_short_history"))
    if metrics.get("unit_adjusted"):
        lines.append(t(norm, "hourly_unit_note"))
    if venue_lbl:
        lines.append(f"উৎস: {escape(venue_lbl)}" if norm == "bn" else f"Source: {escape(venue_lbl)}")
    lines.append(format_dhaka_as_of(fetched_at, norm))
    return "\n".join(lines)


async def show_hourly_view(
    update: Update, context: ContextTypes.DEFAULT_TYPE, token_id: str
) -> None:
    lang, role, nonprem, flags = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "tools_hourly", role=role):
        return
    md = _get_market(context)
    sent_cold_action = False
    if md.is_alpha_list_cold():
        await _send_cold_chat_action(update, context, ChatAction.UPLOAD_PHOTO)
        sent_cold_action = True
    if getattr(md, "_registry_snapshot", None) is None and not getattr(md, "_registry_ready", False):
        await send_transient_screen(update, context, t(lang, "cold_loading"))
        sent_cold_action = True
    tk, _, _ = await md.get_token_by_id(token_id)
    if _abort_if_superseded():
        return
    if tk is None:
        await show_tools_menu(update, context)
        return
    eff_tid = str(tk.get("registry_id") or tk.get("token_id") or token_id)
    if not sent_cold_action and md.is_klines_cold(tk, "1h", limit=25):
        await _send_cold_chat_action(update, context, ChatAction.UPLOAD_PHOTO)
    png_bytes, metrics, fetched_at, _ = await md.get_hourly_volume_package(tk)
    if _abort_if_superseded():
        return
    b_chart = _maybe_lock(t(lang, "tools_chart"), "tools_chart", nonprem, flags)
    b_price = _maybe_lock(t(lang, "tools_price"), "tools_price", nonprem, flags)
    b_spike = _maybe_lock(t(lang, "alerts_spike"), "alerts_spike", nonprem, flags)
    b_back = t(lang, "common_back")

    if not png_bytes:
        caps = md.get_token_capabilities(tk)
        sym = escape(str(tk["symbol"]).upper())
        listing_block = _listing_block(tk, lang, md=md)
        err_msg = t(lang, "hourly_unavailable_token", symbol=sym) if not caps["has_klines"] else t(lang, "data_load_failed")
        await show_screen(
            update,
            context,
            screen="tad_hourly_view",
            text=f"{err_msg}\n{listing_block}",
            rows=[[b_price, b_back]],
            button_map={
                b_price: {"action": "tad_price_card", "token_id": eff_tid},
                b_back: {"action": "tad_tools_menu"},
            },
            lang=lang,
        )
        return

    caption = render_hourly_volume_caption(tk, metrics, lang, fetched_at, snapshot=md._registry_snapshot)
    rows = [[b_chart, b_price], [b_spike, b_back]]
    bmap = {
        b_chart: {"action": "tad_chart_view", "token_id": eff_tid, "interval": "1h"},
        b_price: {"action": "tad_price_card", "token_id": eff_tid},
        b_spike: {"action": "tad_spike_pct_start", "token_id": eff_tid},
        b_back: {"action": "tad_tools_menu"},
    }
    bars = metrics.get("bars") or []
    fid_key = ("hourly", eff_tid, "1h", int(bars[-1]["open_time_ms"])) if bars else None
    await show_screen(
        update,
        context,
        screen="tad_hourly_view",
        text=caption,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"token_id": eff_tid},
        photo_bytes=png_bytes,
        photo_file_id_key=fid_key,
    )


# =====================================================================
# 7.5 INFO CARD (S9)
# =====================================================================
def render_info_card_text(
    token: dict[str, Any],
    lang: str,
    *,
    cg_detail: dict[str, Any] | None = None,
    quote: dict[str, Any] | None = None,
    snapshot: Any | None = None,
) -> str:
    norm = normalize_lang(lang)
    sym = escape(str(token.get("symbol") or "").upper())
    name = escape(str(token.get("name") or sym))
    chain = escape(str(token.get("chain_name") or token.get("chain_id") or "—"))
    contract = str(token.get("contract_address") or "").strip()
    listing_block = format_token_listing_block(token, norm, snapshot=snapshot)
    q = quote or {}

    lines = [f"ℹ️ <b>{sym}</b> ({name})", listing_block, f"Chain: {chain}"]
    if token.get("offline") or token.get("offsell"):
        lines.append(t(norm, "token_offline_badge"))

    live_p = q.get("price") if q.get("price") is not None else token.get("price")
    live_pct = q.get("percent_change_24h") if q.get("percent_change_24h") is not None else token.get("percent_change_24h")
    if live_p is not None:
        pct_s = format_percent_signed(live_pct)
        lines.append(
            f"দাম: <b>{format_token_price(live_p)}</b> ({pct_s} ২৪ ঘণ্টায়)"
            if norm == "bn"
            else f"Price: <b>{format_token_price(live_p)}</b> ({pct_s} in 24h)"
        )

    if contract:
        lines.append(f"Contract:\n<code>{escape(contract)}</code>")

    tot_s = to_decimal(token.get("total_supply"))
    circ_s = to_decimal(token.get("circulating_supply"))
    sup_parts: list[str] = []
    if tot_s is not None and tot_s > 0:
        sup_parts.append(
            f"মোট supply: {format_compact_number(tot_s)}"
            if norm == "bn"
            else f"Total supply: {format_compact_number(tot_s)}"
        )
    if circ_s is not None and circ_s > 0:
        pct_part = ""
        if tot_s is not None and tot_s > 0:
            pct = (circ_s / tot_s) * Decimal("100")
            if Decimal("0") <= pct <= Decimal("100"):
                pct_part = f" ({pct.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}%)"
        sup_parts.append(f"Circulating: {format_compact_number(circ_s)}{pct_part}")
    if sup_parts:
        lines.append(" · ".join(sup_parts))

    hl_parts: list[str] = []
    if token.get("holders") is not None and int(token["holders"]) > 0:
        hl_parts.append(f"Holders: {int(token['holders']):,}")
    vol_s = format_compact_usd(q.get("volume_24h") if q.get("volume_24h") is not None else token.get("volume_24h"))
    if vol_s != "—":
        hl_parts.append(f"24h Vol: {vol_s}")
    liq_s = format_compact_usd(q.get("liquidity") if q.get("liquidity") is not None else token.get("liquidity"))
    if liq_s != "—":
        hl_parts.append(f"Liquidity: {liq_s}")
    if hl_parts:
        lines.append(" · ".join(hl_parts))

    cap_parts: list[str] = []
    mcap_s = format_compact_usd(q.get("market_cap") if q.get("market_cap") is not None else token.get("market_cap"))
    fdv_s = format_compact_usd(q.get("fdv") if q.get("fdv") is not None else token.get("fdv"))
    if mcap_s != "—":
        cap_parts.append(f"Market cap: {mcap_s}")
    if fdv_s != "—":
        cap_parts.append(f"FDV: {fdv_s}")
    if cap_parts:
        lines.append(" · ".join(cap_parts))

    # Fixed-template Explorer link + verified CoinGecko links only
    link_parts: list[str] = []
    exp_url = build_explorer_url(token.get("chain_name"), contract, chain_id=token.get("chain_id"))
    if exp_url:
        link_parts.append(f'<a href="{escape(exp_url)}">Explorer</a>')
    if cg_detail:
        if cg_detail.get("website"):
            link_parts.append(f'<a href="{escape(cg_detail["website"])}">Website</a>')
        if cg_detail.get("twitter_url"):
            link_parts.append(f'<a href="{escape(cg_detail["twitter_url"])}">X</a>')
        if cg_detail.get("telegram_url"):
            link_parts.append(f'<a href="{escape(cg_detail["telegram_url"])}">Telegram</a>')
    if link_parts:
        lines.append(" · ".join(link_parts))
    if cg_detail:
        lines.append(t(norm, "coingecko_attr"))
    return "\n".join(lines)


async def show_info_card(
    update: Update, context: ContextTypes.DEFAULT_TYPE, token_id: str
) -> None:
    lang, role, nonprem, flags = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "tools_info", role=role):
        return
    md = _get_market(context)
    if md.is_alpha_list_cold():
        await _send_cold_chat_action(update, context, ChatAction.TYPING)
    if getattr(md, "_registry_snapshot", None) is None and not getattr(md, "_registry_ready", False):
        await send_transient_screen(update, context, t(lang, "cold_loading"))
    tk, _, _ = await md.get_token_by_id(token_id)
    if _abort_if_superseded():
        return
    if tk is None:
        await show_tools_menu(update, context)
        return
    cg_detail, quote = await asyncio.gather(
        md.get_verified_coingecko_detail(tk),
        md.get_universal_quote(tk),
        return_exceptions=True,
    )
    if _abort_if_superseded():
        return
    eff_cg = cg_detail if isinstance(cg_detail, dict) else None
    eff_q = quote if isinstance(quote, dict) else None
    text = render_info_card_text(
        tk, lang, cg_detail=eff_cg, quote=eff_q, snapshot=md._registry_snapshot
    )

    eff_tid = str(tk.get("registry_id") or tk.get("token_id") or token_id)
    b_price = _maybe_lock(t(lang, "tools_price"), "tools_price", nonprem, flags)
    b_chart = _maybe_lock(t(lang, "tools_chart"), "tools_chart", nonprem, flags)
    b_proj = _maybe_lock(t(lang, "details_project"), "details_project", nonprem, flags)
    b_back = t(lang, "common_back")
    rows = [[b_price, b_chart], [b_proj, b_back]]
    bmap = {
        b_price: {"action": "tad_price_card", "token_id": eff_tid},
        b_chart: {"action": "tad_chart_view", "token_id": eff_tid, "interval": "1h"},
        b_proj: {"action": "tad_project_card", "token_id": eff_tid},
        b_back: {"action": "tad_tools_menu"},
    }
    await show_screen(
        update,
        context,
        screen="tad_info_card",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"token_id": eff_tid},
    )


# =====================================================================
# 7.6 TOP 5 GAINERS / TOP 5 LOSERS (S10)
# =====================================================================
async def show_top_losers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lang, role, _, _ = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "tools_top_losers", role=role):
        return
    md = _get_market(context)
    if md.is_alpha_list_cold():
        await _send_cold_chat_action(update, context, ChatAction.TYPING)
    if getattr(md, "_registry_snapshot", None) is None and not getattr(md, "_registry_ready", False):
        await send_transient_screen(update, context, t(lang, "cold_loading"))
    gainers, losers, fetched_at, _ = await md.get_top_gainers_losers(top_n=5)
    if _abort_if_superseded():
        return

    lines: list[str] = [
        (
            "🚀 <b>আজকের Top 5 Gainers (২৪ ঘণ্টা · বিশ্বব্যাপী $5M+ Cap ও Binance Alpha)</b>"
            if lang == "bn"
            else "🚀 <b>Top 5 Gainers (24h · Global $5M+ Cap &amp; Binance Alpha)</b>"
        )
    ]
    if not gainers:
        lines.append("—" if lang == "en" else "এখনো পর্যাপ্ত ডেটা নেই।")
    for idx, tk in enumerate(gainers, 1):
        lines.append(
            f"{idx}. <b>{escape(str(tk['symbol']).upper())}</b> "
            f"{format_token_price(tk.get('price'))} "
            f"({format_percent_signed(tk.get('percent_change_24h'))}) · "
            f"Vol {format_compact_usd(tk.get('volume_24h'))}"
        )
        lines.append(f"   {_listing_summary_line(tk, lang, md=md)}")

    lines.append("")
    lines.append(
        "📉 <b>সবচেয়ে বেশি কমেছে Top 5</b>" if lang == "bn" else "📉 <b>Top 5 Losers (24h)</b>"
    )
    if not losers:
        lines.append("—" if lang == "en" else "এখনো পর্যাপ্ত ডেটা নেই।")
    for idx, tk in enumerate(losers, 1):
        lines.append(
            f"{idx}. <b>{escape(str(tk['symbol']).upper())}</b> "
            f"{format_token_price(tk.get('price'))} "
            f"({format_percent_signed(tk.get('percent_change_24h'))}) · "
            f"Vol {format_compact_usd(tk.get('volume_24h'))}"
        )
        lines.append(f"   {_listing_summary_line(tk, lang, md=md)}")
    lines.append("")
    lines.append(format_dhaka_as_of(fetched_at, lang))

    listed_tokens: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for tk in [*gainers, *losers]:
        tid = str(tk.get("registry_id") or tk["token_id"])
        if tid not in seen_ids:
            seen_ids.add(tid)
            listed_tokens.append(tk)

    dups = _duplicate_symbols(listed_tokens)
    unique_items = make_unique_button_labels(
        [(_token_btn_label(tk, dups), str(tk.get("registry_id") or tk["token_id"])) for tk in listed_tokens]
    )
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    cur_row: list[str] = []
    for lbl, tid in unique_items:
        cur_row.append(lbl)
        bmap[lbl] = {"action": "tad_info_card", "token_id": tid}
        if len(cur_row) == 2:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)

    b_ref = t(lang, "common_refresh")
    b_back = t(lang, "common_back")
    rows.append([b_ref, b_back])
    bmap[b_ref] = {"action": "tad_top_losers"}
    bmap[b_back] = {"action": "tad_tools_menu"}

    await show_screen(
        update,
        context,
        screen="tad_top_list",
        text="\n".join(lines),
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


# =====================================================================
# 7.7 PRICE ALERT FLOW (S12-S15)
# =====================================================================
async def show_price_alert_list(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, prefix_note: str | None = None
) -> None:
    lang, role, _, _ = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "alerts_price", role=role):
        return
    uid = int(update.effective_user.id)
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    alerts = await _list_cached_user_alerts(db, cache, "price", uid)
    cfg = await _get_cached_alert_settings(db, cache, uid)

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    if not alerts:
        text = t(lang, "price_alert_empty")
    else:
        lines = [f"🔔 <b>{t(lang, 'alerts_price')}</b>", ""]
        items: list[tuple[str, str]] = []
        for al in alerts[:12]:
            d_lbl = ("উপরে" if lang == "bn" else "above") if al["direction"] == "above" else ("নিচে" if lang == "bn" else "below")
            st_lbl = t(lang, "alert_on") if al["enabled"] else t(lang, "alert_off")
            p_str = format_token_price(al["target_price"])
            lines.append(f"• <b>{escape(al['symbol'])}</b> {d_lbl} {p_str} · {st_lbl}")
            items.append((f"🔔 {al['symbol']} {d_lbl} {p_str}", str(al["id"])))
        text = "\n".join(lines)
        for lbl, aid in make_unique_button_labels(items):
            rows.append([lbl])
            bmap[lbl] = {"action": "tad_price_alert_detail", "alert_id": aid}

    if prefix_note:
        text = f"{prefix_note}\n\n{text}"

    b_new = t(lang, "alert_new")
    b_master = t(lang, "btn_turn_off") if cfg["price_alert_enabled"] else t(lang, "btn_turn_on")
    b_back = t(lang, "common_back")
    rows.append([b_new, b_master])
    rows.append([b_back])
    bmap[b_new] = {"action": "tad_pick_token", "feature": "alerts_price"}
    bmap[b_master] = {"action": "tad_toggle_master", "kind": "price"}
    bmap[b_back] = {"action": "tad_alerts_menu"}

    await show_screen(
        update,
        context,
        screen="tad_price_alert_list",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def show_price_alert_direction(
    update: Update, context: ContextTypes.DEFAULT_TYPE, token_id: str
) -> None:
    lang, role, _, _ = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "alerts_price", role=role):
        return
    md = _get_market(context)
    tk, _, _ = await md.get_token_by_id(token_id)
    if tk is None:
        await show_price_alert_list(update, context)
        return
    caps = md.get_token_capabilities(tk)
    if not caps["has_price"]:
        b_back = t(lang, "common_back")
        await show_screen(
            update,
            context,
            screen="tad_price_alert_list",
            text=f"{t(lang, 'price_alert_no_feed', symbol=escape(str(tk.get('symbol') or '').upper()))}\n{_listing_block(tk, lang, md=md)}",
            rows=[[b_back]],
            button_map={b_back: {"action": "tad_price_alert_list"}},
            lang=lang,
        )
        return
    eff_tid = str(tk.get("registry_id") or tk.get("token_id") or token_id)
    q = await md.get_universal_quote(tk)
    cur_p = q.get("price") if q.get("price") is not None else to_decimal(tk.get("price"))
    b_above = t(lang, "price_above")
    b_below = t(lang, "price_below")
    b_cancel = t(lang, "common_cancel")
    prompt_txt = t(
        lang,
        "price_alert_dir_prompt",
        symbol=escape(str(tk["symbol"]).upper()),
        current=format_token_price(cur_p),
    )
    prompt_txt = f"{prompt_txt}\n{_listing_block(tk, lang, md=md)}"
    await show_screen(
        update,
        context,
        screen="tad_price_alert_direction",
        text=prompt_txt,
        rows=[[b_above], [b_below], [b_cancel]],
        button_map={
            b_above: {"action": "tad_price_alert_target_start", "token_id": eff_tid, "direction": "above"},
            b_below: {"action": "tad_price_alert_target_start", "token_id": eff_tid, "direction": "below"},
            b_cancel: {"action": "tad_price_alert_list"},
        },
        lang=lang,
        state_json={"token_id": eff_tid},
    )


async def show_price_alert_target_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, token_id: str, direction: str
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    md = _get_market(context)
    tk, _, _ = await md.get_token_by_id(token_id)
    if tk is None:
        await show_price_alert_list(update, context)
        return
    q = await md.get_universal_quote(tk)
    cur_p = (q.get("price") if q.get("price") is not None else to_decimal(tk.get("price"))) or Decimal("1")
    ex_p = cur_p * (Decimal("1.10") if direction == "above" else Decimal("0.90"))
    dir_lbl = t(lang, "price_above") if direction == "above" else t(lang, "price_below")
    b_cancel = t(lang, "common_cancel")
    eff_tid = str(tk.get("registry_id") or tk.get("token_id") or token_id)
    await show_screen(
        update,
        context,
        screen="tad_price_alert_target_input",
        text=t(
            lang,
            "price_alert_target_prompt",
            symbol=escape(str(tk["symbol"]).upper()),
            current=format_token_price(cur_p),
            direction=dir_lbl,
            example=format_token_price(ex_p).lstrip("$"),
        ),
        rows=[[b_cancel]],
        button_map={b_cancel: {"action": "tad_price_alert_list"}},
        lang=lang,
        state_json={"token_id": eff_tid, "direction": direction},
        ttl_seconds=300,
    )


async def handle_price_alert_target_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any], raw: str
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    st = session.get("state_json") or {}
    token_id = str(st.get("token_id") or "")
    direction = str(st.get("direction") or "above")
    md = _get_market(context)
    tk, _, _ = await md.get_token_by_id(token_id)
    if tk is None:
        await show_price_alert_list(update, context)
        return
    q = await md.get_universal_quote(tk)
    cur_p = q.get("price") if q.get("price") is not None else to_decimal(tk.get("price"))
    target = _parse_user_decimal(raw)
    if target is None or target <= 0 or (cur_p is not None and target == cur_p):
        b_cancel = t(lang, "common_cancel")
        await show_screen(
            update,
            context,
            screen="tad_price_alert_target_input",
            text=t(lang, "price_alert_invalid_target"),
            rows=[[b_cancel]],
            button_map={b_cancel: {"action": "tad_price_alert_list"}},
            lang=lang,
            state_json=st,
            ttl_seconds=300,
        )
        return

    sym = escape(str(tk["symbol"]).upper())
    dist_str = ""
    already_beyond = False
    if cur_p is not None and cur_p > 0:
        dist = ((target / cur_p) - Decimal("1")) * Decimal("100")
        dist_str = f" ({format_percent_signed(dist)} {'দূরে' if lang == 'bn' else 'away'})"
        already_beyond = (direction == "above" and cur_p >= target) or (direction == "below" and cur_p <= target)

    listing_block = _listing_block(tk, lang, md=md)
    if lang == "bn":
        dir_txt = "উপরে গেলে" if direction == "above" else "নিচে নামলে"
        lines = [
            "🔔 <b>Price Alert সেট হবে:</b>",
            listing_block,
            f"{sym} এখন {format_token_price(cur_p)}",
            f"দাম {format_token_price(target)}-এর {dir_txt} জানাবো{dist_str}",
            "একবার জানিয়ে alert বন্ধ হয়ে যাবে (অথবা Repeat বেছে নিন)",
        ]
    else:
        dir_txt = "goes above" if direction == "above" else "falls below"
        lines = [
            "🔔 <b>Price Alert to save:</b>",
            listing_block,
            f"{sym} is now {format_token_price(cur_p)}",
            f"Alert me when price {dir_txt} {format_token_price(target)}{dist_str}",
            "One-time: alert turns off after firing (or choose Repeat)",
        ]
    if already_beyond:
        lines.append("")
        lines.append(t(lang, "price_alert_already_beyond"))

    eff_tid = str(tk.get("registry_id") or tk.get("token_id") or token_id)
    b_save = t(lang, "btn_save")
    b_rep = t(lang, "btn_alert_repeat_yes")
    b_cancel = t(lang, "common_cancel")
    await show_screen(
        update,
        context,
        screen="tad_price_alert_confirm",
        text="\n".join(lines),
        rows=[[b_save], [b_rep], [b_cancel]],
        button_map={
            b_save: {
                "action": "tad_price_alert_save",
                "token_id": eff_tid,
                "direction": direction,
                "target": str(target),
                "repeat_mode": False,
            },
            b_rep: {
                "action": "tad_price_alert_save",
                "token_id": eff_tid,
                "direction": direction,
                "target": str(target),
                "repeat_mode": True,
            },
            b_cancel: {"action": "tad_price_alert_list"},
        },
        lang=lang,
        state_json={"token_id": eff_tid, "direction": direction, "target": str(target)},
    )


async def show_price_alert_detail(
    update: Update, context: ContextTypes.DEFAULT_TYPE, alert_id: str
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    db = context.bot_data["db"]
    md = _get_market(context)
    al = await db.get_price_alert(alert_id)
    if not al or int(al["user_id"]) != int(update.effective_user.id):
        await show_price_alert_list(update, context)
        return
    tk, _, _ = await md.get_token_by_id(str(al.get("registry_id") or al.get("token_id") or al.get("symbol") or ""))
    st_lbl = t(lang, "alert_on") if al["enabled"] else t(lang, "alert_off")
    d_lbl = t(lang, "price_above") if al["direction"] == "above" else t(lang, "price_below")
    listing_block = _listing_block(tk, lang, md=md)
    text = f"🔔 <b>{escape(al['symbol'])}</b>\n{listing_block}\n{d_lbl}: <b>{format_token_price(al['target_price'])}</b>\nStatus: {st_lbl}"
    b_tog = t(lang, "btn_turn_off") if al["enabled"] else t(lang, "btn_turn_on")
    b_del = t(lang, "alert_delete")
    b_back = t(lang, "common_back")
    await show_screen(
        update,
        context,
        screen="tad_price_alert_detail",
        text=text,
        rows=[[b_tog, b_del], [b_back]],
        button_map={
            b_tog: {"action": "tad_price_alert_toggle", "alert_id": alert_id},
            b_del: {"action": "tad_alert_delete_confirm", "kind": "price", "alert_id": alert_id},
            b_back: {"action": "tad_price_alert_list"},
        },
        lang=lang,
    )


# =====================================================================
# 7.8 WHALE ALERT FLOW (S16)
# =====================================================================
async def show_whale_list(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, prefix_note: str | None = None
) -> None:
    lang, role, _, _ = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "alerts_whale", role=role):
        return
    uid = int(update.effective_user.id)
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    alerts = await _list_cached_user_alerts(db, cache, "whale", uid)
    cfg = await _get_cached_alert_settings(db, cache, uid)

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    if not alerts:
        text = t(lang, "whale_alert_empty")
    else:
        lines = [f"🐋 <b>{t(lang, 'alerts_whale')}</b>", ""]
        items: list[tuple[str, str]] = []
        for al in alerts[:12]:
            side_lbl = t(lang, f"whale_{al['side']}")
            st_lbl = t(lang, "alert_on") if al["enabled"] else t(lang, "alert_off")
            amt_s = format_compact_usd(al["min_amount_usdt"])
            lines.append(f"• <b>{escape(al['symbol'])}</b> {amt_s}+ · {side_lbl} · {st_lbl}")
            items.append((f"🐋 {al['symbol']} {amt_s}+", str(al["id"])))
        text = "\n".join(lines)
        for lbl, aid in make_unique_button_labels(items):
            rows.append([lbl])
            bmap[lbl] = {"action": "tad_whale_detail", "alert_id": aid}

    if prefix_note:
        text = f"{prefix_note}\n\n{text}"

    b_new = t(lang, "alert_new")
    b_master = t(lang, "btn_turn_off") if cfg["whale_alert_enabled"] else t(lang, "btn_turn_on")
    b_back = t(lang, "common_back")
    rows.append([b_new, b_master])
    rows.append([b_back])
    bmap[b_new] = {"action": "tad_pick_token", "feature": "alerts_whale"}
    bmap[b_master] = {"action": "tad_toggle_master", "kind": "whale"}
    bmap[b_back] = {"action": "tad_alerts_menu"}

    await show_screen(
        update,
        context,
        screen="tad_whale_list",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def show_whale_amount_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, token_id: str, *, edit_alert_id: str | None = None
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    md = _get_market(context)
    tk, _, _ = await md.get_token_by_id(token_id)
    if tk is not None:
        caps = md.get_token_capabilities(tk)
        if not caps["has_trades"]:
            b_back = t(lang, "common_back")
            await show_screen(
                update,
                context,
                screen="tad_whale_list",
                text=f"{t(lang, 'whale_no_feed', symbol=escape(str(tk.get('symbol') or '').upper()))}\n{_listing_block(tk, lang, md=md)}",
                rows=[[b_back]],
                button_map={b_back: {"action": "tad_whale_list"}},
                lang=lang,
            )
            return
    eff_tid = str((tk or {}).get("registry_id") or (tk or {}).get("token_id") or token_id)
    sym = escape(str((tk or {}).get("symbol") or "TOKEN").upper())
    b_cancel = t(lang, "common_cancel")
    await show_screen(
        update,
        context,
        screen="tad_whale_amount_input",
        text=t(lang, "whale_amount_prompt", symbol=sym),
        rows=[[b_cancel]],
        button_map={b_cancel: {"action": "tad_whale_list"}},
        lang=lang,
        state_json={"token_id": eff_tid, "symbol": sym, "edit_alert_id": edit_alert_id},
        ttl_seconds=300,
    )


async def handle_whale_amount_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any], raw: str
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    st = session.get("state_json") or {}
    amt = _parse_user_decimal(raw)
    if amt is None or amt < WHALE_MIN_FLOOR_USD or amt > WHALE_MAX_CEIL_USD:
        b_cancel = t(lang, "common_cancel")
        await show_screen(
            update,
            context,
            screen="tad_whale_amount_input",
            text=t(lang, "whale_amount_invalid"),
            rows=[[b_cancel]],
            button_map={b_cancel: {"action": "tad_whale_list"}},
            lang=lang,
            state_json=st,
            ttl_seconds=300,
        )
        return

    token_id = str(st.get("token_id") or "")
    sym = str(st.get("symbol") or "TOKEN")
    edit_id = st.get("edit_alert_id")
    if edit_id:
        db = context.bot_data["db"]
        cache = context.bot_data.get("cache")
        await db.update_whale_alert(edit_id, min_amount_usdt=amt)
        if cache is not None and hasattr(cache, "invalidate_user_alerts"):
            cache.invalidate_user_alerts(int(update.effective_user.id))
        await show_whale_detail(update, context, str(edit_id))
        return

    b_buy = t(lang, "whale_buy")
    b_sell = t(lang, "whale_sell")
    b_both = t(lang, "whale_both")
    b_cancel = t(lang, "common_cancel")
    await show_screen(
        update,
        context,
        screen="tad_whale_side_pick",
        text=t(lang, "whale_side_prompt", symbol=escape(sym), amount=format_compact_usd(amt)),
        rows=[[b_buy, b_sell], [b_both], [b_cancel]],
        button_map={
            b_buy: {"action": "tad_whale_confirm", "token_id": token_id, "symbol": sym, "amount": str(amt), "side": "buy"},
            b_sell: {"action": "tad_whale_confirm", "token_id": token_id, "symbol": sym, "amount": str(amt), "side": "sell"},
            b_both: {"action": "tad_whale_confirm", "token_id": token_id, "symbol": sym, "amount": str(amt), "side": "both"},
            b_cancel: {"action": "tad_whale_list"},
        },
        lang=lang,
    )


async def show_whale_detail(
    update: Update, context: ContextTypes.DEFAULT_TYPE, alert_id: str, *, prefix_note: str | None = None
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    db = context.bot_data["db"]
    md = _get_market(context)
    al = await db.get_whale_alert(alert_id)
    if not al or int(al["user_id"]) != int(update.effective_user.id):
        await show_whale_list(update, context)
        return
    tk, _, _ = await md.get_token_by_id(str(al.get("registry_id") or al.get("token_id") or al.get("symbol") or ""))
    tokens_list = list(al.get("tokens_json") or [])
    if not tokens_list:
        tokens_list = [{"token_id": al.get("token_id"), "registry_id": al.get("registry_id") or al.get("token_id"), "symbol": al.get("symbol")}]
    watched_syms = ", ".join(escape(str(item.get("symbol") or "?").upper()) for item in tokens_list)
    t_venues = md._candidate_venues_for_token(tk, "trades") if tk else ()
    feed_lbl = _venue_display(t_venues[0]) if t_venues else (_venue_display(al.get("venue_hint")) or "Public Trade Feed")
    listing_block = _listing_block(tk, lang, md=md)
    side_lbl = t(lang, f"whale_{al['side']}")
    st_lbl = t(lang, "alert_on") if al["enabled"] else t(lang, "alert_off")
    if lang == "bn":
        text = (
            f"🐋 <b>Whale Alert সেটিংস</b>\n"
            f"Token: <b>{watched_syms}</b>\n"
            f"{listing_block}\n"
            f"সর্বনিম্ন পরিমাণ: <b>{format_compact_usd(al['min_amount_usdt'])}</b>\n"
            f"দিক: {side_lbl} · Feed: {escape(feed_lbl)}\nঅবস্থা: {st_lbl}"
        )
    else:
        text = (
            f"🐋 <b>Whale Alert settings</b>\n"
            f"Token(s): <b>{watched_syms}</b>\n"
            f"{listing_block}\n"
            f"Minimum amount: <b>{format_compact_usd(al['min_amount_usdt'])}</b>\n"
            f"Side: {side_lbl} · Feed: {escape(feed_lbl)}\nStatus: {st_lbl}"
        )
    if prefix_note:
        text = f"{prefix_note}\n\n{text}"

    b_amt = t(lang, "btn_edit_amount")
    b_side = t(lang, "btn_edit_side")
    b_tokens = t(lang, "btn_edit_tokens")
    b_tog = t(lang, "btn_turn_off") if al["enabled"] else t(lang, "btn_turn_on")
    b_del = t(lang, "alert_delete")
    b_back = t(lang, "common_back")
    await show_screen(
        update,
        context,
        screen="tad_whale_detail",
        text=text,
        rows=[[b_amt, b_side], [b_tokens, b_tog], [b_del, b_back]],
        button_map={
            b_amt: {"action": "tad_whale_edit_amount", "alert_id": alert_id, "token_id": str(al.get("token_id") or "")},
            b_side: {"action": "tad_whale_edit_side", "alert_id": alert_id},
            b_tokens: {"action": "tad_whale_edit_tokens", "alert_id": alert_id},
            b_tog: {"action": "tad_whale_toggle", "alert_id": alert_id},
            b_del: {"action": "tad_alert_delete_confirm", "kind": "whale", "alert_id": alert_id},
            b_back: {"action": "tad_whale_list"},
        },
        lang=lang,
    )


async def show_whale_edit_side_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, alert_id: str
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    db = context.bot_data["db"]
    al = await db.get_whale_alert(alert_id)
    if not al or int(al["user_id"]) != int(update.effective_user.id):
        await show_whale_list(update, context)
        return
    b_buy = t(lang, "whale_buy")
    b_sell = t(lang, "whale_sell")
    b_both = t(lang, "whale_both")
    b_cancel = t(lang, "common_cancel")
    await show_screen(
        update,
        context,
        screen="tad_whale_edit_side",
        text=t(
            lang,
            "whale_edit_side_prompt",
            symbol=escape(al["symbol"]),
            amount=format_compact_usd(al["min_amount_usdt"]),
        ),
        rows=[[b_buy, b_sell], [b_both], [b_cancel]],
        button_map={
            b_buy: {"action": "tad_whale_set_side", "alert_id": alert_id, "side": "buy"},
            b_sell: {"action": "tad_whale_set_side", "alert_id": alert_id, "side": "sell"},
            b_both: {"action": "tad_whale_set_side", "alert_id": alert_id, "side": "both"},
            b_cancel: {"action": "tad_whale_detail", "alert_id": alert_id},
        },
        lang=lang,
    )


async def show_whale_edit_tokens_menu(
    update: Update, context: ContextTypes.DEFAULT_TYPE, alert_id: str, *, prefix_note: str | None = None
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    db = context.bot_data["db"]
    al = await db.get_whale_alert(alert_id)
    if not al or int(al["user_id"]) != int(update.effective_user.id):
        await show_whale_list(update, context)
        return
    tokens_list = list(al.get("tokens_json") or [])
    if not tokens_list:
        tokens_list = [{
            "token_id": str(al.get("token_id") or ""),
            "registry_id": str(al.get("registry_id") or al.get("token_id") or ""),
            "symbol": str(al.get("symbol") or "TOKEN").upper(),
        }]
    sym_names = ", ".join(escape(str(item.get("symbol") or "?").upper()) for item in tokens_list)
    txt = f"{t(lang, 'whale_edit_tokens_prompt', count=len(tokens_list))}\n<b>{sym_names}</b>"
    if prefix_note:
        txt = f"{prefix_note}\n\n{txt}"

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    b_add = t(lang, "btn_add_token")
    rows.append([b_add])
    bmap[b_add] = {"action": "tad_pick_token", "feature": f"whale_add_token:{alert_id}", "page": 0}
    if len(tokens_list) > 1:
        rm_items: list[tuple[str, str]] = []
        for idx, item in enumerate(tokens_list):
            s_u = str(item.get("symbol") or "?").upper()
            rm_items.append((f"❌ {s_u}", str(idx)))
        for lbl, idx_s in make_unique_button_labels(rm_items):
            rows.append([lbl])
            bmap[lbl] = {"action": "tad_whale_token_remove", "alert_id": alert_id, "idx": int(idx_s)}
    b_back = t(lang, "common_back")
    rows.append([b_back])
    bmap[b_back] = {"action": "tad_whale_detail", "alert_id": alert_id}
    await show_screen(
        update,
        context,
        screen="tad_whale_edit_tokens",
        text=txt,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


# =====================================================================
# 7.9 SPIKE ALERT FLOW (S17)
# =====================================================================
async def show_spike_list(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, prefix_note: str | None = None
) -> None:
    lang, role, _, _ = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "alerts_spike", role=role):
        return
    uid = int(update.effective_user.id)
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    alerts = await _list_cached_user_alerts(db, cache, "spike", uid)
    cfg = await _get_cached_alert_settings(db, cache, uid)

    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    if not alerts:
        text = t(lang, "spike_alert_empty")
    else:
        lines = [f"⚡ <b>{t(lang, 'alerts_spike')}</b>", ""]
        items: list[tuple[str, str]] = []
        for al in alerts[:12]:
            win_s = "15m" if int(al["window_minutes"]) == 15 else "1h"
            st_lbl = t(lang, "alert_on") if al["enabled"] else t(lang, "alert_off")
            lines.append(
                f"• <b>{escape(al['symbol'])}</b> {al['min_percent']}% / {win_s} / {al['min_volume_multiple']}x · {st_lbl}"
            )
            items.append((f"⚡ {al['symbol']} {al['min_percent']}%/{win_s}", str(al["id"])))
        text = "\n".join(lines)
        for lbl, aid in make_unique_button_labels(items):
            rows.append([lbl])
            bmap[lbl] = {"action": "tad_spike_detail", "alert_id": aid}

    if prefix_note:
        text = f"{prefix_note}\n\n{text}"

    b_new = t(lang, "alert_new")
    b_master = t(lang, "btn_turn_off") if cfg["spike_alert_enabled"] else t(lang, "btn_turn_on")
    b_back = t(lang, "common_back")
    rows.append([b_new, b_master])
    rows.append([b_back])
    bmap[b_new] = {"action": "tad_pick_token", "feature": "alerts_spike"}
    bmap[b_master] = {"action": "tad_toggle_master", "kind": "spike"}
    bmap[b_back] = {"action": "tad_alerts_menu"}

    await show_screen(
        update,
        context,
        screen="tad_spike_list",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def show_spike_pct_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, token_id: str
) -> None:
    lang, role, _, _ = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "alerts_spike", role=role):
        return
    md = _get_market(context)
    tk, _, _ = await md.get_token_by_id(token_id)
    if tk is not None:
        caps = md.get_token_capabilities(tk)
        if not caps["has_klines"]:
            b_back = t(lang, "common_back")
            await show_screen(
                update,
                context,
                screen="tad_spike_list",
                text=f"{t(lang, 'spike_no_feed', symbol=escape(str(tk.get('symbol') or '').upper()))}\n{_listing_block(tk, lang, md=md)}",
                rows=[[b_back]],
                button_map={b_back: {"action": "tad_spike_list"}},
                lang=lang,
            )
            return
    eff_tid = str((tk or {}).get("registry_id") or (tk or {}).get("token_id") or token_id)
    sym = escape(str((tk or {}).get("symbol") or "TOKEN").upper())
    b_cancel = t(lang, "common_cancel")
    await show_screen(
        update,
        context,
        screen="tad_spike_pct_input",
        text=t(lang, "spike_pct_prompt", symbol=sym),
        rows=[[b_cancel]],
        button_map={b_cancel: {"action": "tad_spike_list"}},
        lang=lang,
        state_json={"token_id": eff_tid, "symbol": sym},
        ttl_seconds=300,
    )


async def handle_spike_pct_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any], raw: str
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    st = session.get("state_json") or {}
    pct = _parse_user_decimal(raw)
    if pct is None or pct < SPIKE_MIN_PCT or pct > SPIKE_MAX_PCT:
        b_cancel = t(lang, "common_cancel")
        await show_screen(
            update,
            context,
            screen="tad_spike_pct_input",
            text=t(lang, "spike_pct_invalid"),
            rows=[[b_cancel]],
            button_map={b_cancel: {"action": "tad_spike_list"}},
            lang=lang,
            state_json=st,
            ttl_seconds=300,
        )
        return
    token_id = str(st.get("token_id") or "")
    sym = str(st.get("symbol") or "TOKEN")
    b_cancel = t(lang, "common_cancel")
    await show_screen(
        update,
        context,
        screen="tad_spike_window_pick",
        text=t(lang, "spike_window_prompt", symbol=escape(sym), pct=str(pct)),
        rows=[["15m", "1h"], [b_cancel]],
        button_map={
            "15m": {"action": "tad_spike_mult_start", "token_id": token_id, "symbol": sym, "pct": str(pct), "window": 15},
            "1h": {"action": "tad_spike_mult_start", "token_id": token_id, "symbol": sym, "pct": str(pct), "window": 60},
            b_cancel: {"action": "tad_spike_list"},
        },
        lang=lang,
    )


async def handle_spike_mult_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any], raw: str
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    st = session.get("state_json") or {}
    mult = _parse_user_decimal(raw)
    if mult is None or mult < SPIKE_MIN_MULT or mult > SPIKE_MAX_MULT:
        b_cancel = t(lang, "common_cancel")
        await show_screen(
            update,
            context,
            screen="tad_spike_mult_input",
            text=t(lang, "spike_mult_invalid"),
            rows=[[b_cancel]],
            button_map={b_cancel: {"action": "tad_spike_list"}},
            lang=lang,
            state_json=st,
            ttl_seconds=300,
        )
        return
    token_id = str(st.get("token_id") or "")
    sym = str(st.get("symbol") or "TOKEN")
    pct = str(st.get("pct") or "5")
    win = int(st.get("window") or 60)
    win_lbl = "15m" if win == 15 else "1h"
    b_up = t(lang, "spike_up")
    b_dn = t(lang, "spike_down")
    b_both = t(lang, "spike_both")
    b_cancel = t(lang, "common_cancel")
    await show_screen(
        update,
        context,
        screen="tad_spike_dir_pick",
        text=t(lang, "spike_dir_prompt", symbol=escape(sym), pct=pct, window=win_lbl, mult=str(mult)),
        rows=[[b_up, b_dn], [b_both], [b_cancel]],
        button_map={
            b_up: {"action": "tad_spike_confirm", "token_id": token_id, "symbol": sym, "pct": pct, "window": win, "mult": str(mult), "direction": "up"},
            b_dn: {"action": "tad_spike_confirm", "token_id": token_id, "symbol": sym, "pct": pct, "window": win, "mult": str(mult), "direction": "down"},
            b_both: {"action": "tad_spike_confirm", "token_id": token_id, "symbol": sym, "pct": pct, "window": win, "mult": str(mult), "direction": "both"},
            b_cancel: {"action": "tad_spike_list"},
        },
        lang=lang,
    )


async def show_spike_detail(
    update: Update, context: ContextTypes.DEFAULT_TYPE, alert_id: str
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    db = context.bot_data["db"]
    md = _get_market(context)
    al = await db.get_spike_alert(alert_id)
    if not al or int(al["user_id"]) != int(update.effective_user.id):
        await show_spike_list(update, context)
        return
    tk, _, _ = await md.get_token_by_id(str(al.get("registry_id") or al.get("token_id") or al.get("symbol") or ""))
    c_venues = md._candidate_venues_for_token(tk, "klines") if tk else ()
    feed_lbl = _venue_display(c_venues[0]) if c_venues else (_venue_display(al.get("venue_hint")) or "Candle Feed")
    listing_block = _listing_block(tk, lang, md=md)
    win_s = "15m" if int(al["window_minutes"]) == 15 else "1h"
    dir_lbl = t(lang, f"spike_{al['direction']}")
    st_lbl = t(lang, "alert_on") if al["enabled"] else t(lang, "alert_off")
    text = (
        f"⚡ <b>{escape(al['symbol'])}</b>\n"
        f"{listing_block}\n"
        f"{al['min_percent']}% / {win_s} / {al['min_volume_multiple']}x · {dir_lbl}\n"
        f"Feed: {escape(feed_lbl)} · Status: {st_lbl}"
    )
    b_tog = t(lang, "btn_turn_off") if al["enabled"] else t(lang, "btn_turn_on")
    b_del = t(lang, "alert_delete")
    b_back = t(lang, "common_back")
    await show_screen(
        update,
        context,
        screen="tad_spike_detail",
        text=text,
        rows=[[b_tog, b_del], [b_back]],
        button_map={
            b_tog: {"action": "tad_spike_toggle", "alert_id": alert_id},
            b_del: {"action": "tad_alert_delete_confirm", "kind": "spike", "alert_id": alert_id},
            b_back: {"action": "tad_spike_list"},
        },
        lang=lang,
    )


# =====================================================================
# MY ALERTS (S18) — Shows All 3 Types + Pause Reasons
# =====================================================================
async def show_my_alerts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lang, role, _, _ = await _get_lang_and_lock_flags(update, context)
    uid = int(update.effective_user.id)
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    sub_svc = context.bot_data.get("subscription_service")
    md = _get_market(context)

    cfg = await _get_cached_alert_settings(db, cache, uid)
    p_alerts = await _list_cached_user_alerts(db, cache, "price", uid)
    w_alerts = await _list_cached_user_alerts(db, cache, "whale", uid)
    s_alerts = await _list_cached_user_alerts(db, cache, "spike", uid)

    if not p_alerts and not w_alerts and not s_alerts:
        b_back = t(lang, "common_back")
        await show_screen(
            update,
            context,
            screen="tad_my_alerts",
            text=t(lang, "my_alerts_empty"),
            rows=[[b_back]],
            button_map={b_back: {"action": "tad_alerts_menu"}},
            lang=lang,
        )
        return

    reg_snap = await md.ensure_registry()

    async def _resolve_alert_tok(al_row: dict[str, Any]) -> dict[str, Any] | None:
        ident = str(al_row.get("registry_id") or al_row.get("token_id") or al_row.get("symbol") or "").strip()
        if not ident:
            return None
        found = reg_snap.lookup(ident)
        if found is not None:
            return found
        tk_r, _, _ = await md.get_token_by_id(ident)
        return tk_r

    async def _pause_reason(feat: str, master_on: bool, item_on: bool, tk: dict[str, Any] | None) -> str:
        if not item_on:
            return "(তুমি বন্ধ করেছো)" if lang == "bn" else "(turned off by you)"
        if not master_on:
            return "(মাস্টার সুইচ বন্ধ)" if lang == "bn" else "(master switch off)"
        if sub_svc is not None and hasattr(sub_svc, "has_feature_access"):
            if not await sub_svc.has_feature_access(uid, feat, role=role):
                return "(Premium লকড — পজড)" if lang == "bn" else "(Premium locked — paused)"
        if tk and (tk.get("offline") or tk.get("offsell")):
            return "(token offline)"
        return ""

    lines = [f"📋 <b>{t(lang, 'alerts_mine')}</b>", ""]
    items: list[tuple[str, dict[str, Any]]] = []

    for al in p_alerts[:8]:
        tk_r = await _resolve_alert_tok(al)
        pr = await _pause_reason("alerts_price", cfg["price_alert_enabled"], al["enabled"], tk_r)
        st_lbl = f"{t(lang, 'alert_off')} {pr}" if pr else t(lang, "alert_on")
        d_txt = ("উপরে" if lang == "bn" else "above") if al["direction"] == "above" else ("নিচে" if lang == "bn" else "below")
        list_line = _listing_summary_line(tk_r, lang, md=md)
        lines.append(f"🔔 Price: <b>{escape(al['symbol'])}</b> {d_txt} {format_token_price(al['target_price'])} · {st_lbl}")
        lines.append(f"   {list_line}")
        items.append((f"🔔 {al['symbol']} {format_token_price(al['target_price'])}", {"action": "tad_price_alert_detail", "alert_id": str(al["id"])}))

    for al in w_alerts[:8]:
        tk_r = await _resolve_alert_tok(al)
        pr = await _pause_reason("alerts_whale", cfg["whale_alert_enabled"], al["enabled"], tk_r)
        st_lbl = f"{t(lang, 'alert_off')} {pr}" if pr else t(lang, "alert_on")
        list_line = _listing_summary_line(tk_r, lang, md=md)
        lines.append(f"🐋 Whale: <b>{escape(al['symbol'])}</b> {format_compact_usd(al['min_amount_usdt'])}+ {al['side']} · {st_lbl}")
        lines.append(f"   {list_line}")
        items.append((f"🐋 {al['symbol']} {format_compact_usd(al['min_amount_usdt'])}+", {"action": "tad_whale_detail", "alert_id": str(al["id"])}))

    for al in s_alerts[:8]:
        tk_r = await _resolve_alert_tok(al)
        pr = await _pause_reason("alerts_spike", cfg["spike_alert_enabled"], al["enabled"], tk_r)
        st_lbl = f"{t(lang, 'alert_off')} {pr}" if pr else t(lang, "alert_on")
        win_s = "15m" if int(al["window_minutes"]) == 15 else "1h"
        list_line = _listing_summary_line(tk_r, lang, md=md)
        lines.append(f"⚡ Spike: <b>{escape(al['symbol'])}</b> {al['min_percent']}% / {win_s} / {al['min_volume_multiple']}x · {st_lbl}")
        lines.append(f"   {list_line}")
        items.append((f"⚡ {al['symbol']} {al['min_percent']}%/{win_s}", {"action": "tad_spike_detail", "alert_id": str(al["id"])}))

    unique_pairs = make_unique_button_labels([(lbl, str(idx)) for idx, (lbl, _) in enumerate(items)])
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for lbl, idx_str in unique_pairs:
        rows.append([lbl])
        bmap[lbl] = items[int(idx_str)][1]

    b_back = t(lang, "common_back")
    rows.append([b_back])
    bmap[b_back] = {"action": "tad_alerts_menu"}

    await show_screen(
        update,
        context,
        screen="tad_my_alerts",
        text="\n".join(lines),
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


# =====================================================================
# DETAILS: 7.10 AIRDROPS, 7.11 UPCOMING, 7.12 PROJECT, 7.13 BACKERS, 7.14 UNLOCKS
# =====================================================================
async def _collect_airdrop_entries(
    db: Any, md: MarketDataService, *, cache: Any | None = None
) -> list[dict[str, Any]]:
    """Combine curated airdrops (overrides) + Binance Alpha airdrop events + live onlineAirdrop marker."""
    by_key: dict[str, dict[str, Any]] = {}

    # 1. Existing Binance Alpha Points events from announcements pipeline
    if hasattr(db, "list_events_by_subcategory"):
        try:
            sub = await db.get_subcategory_by_key("alpha_points_events") if hasattr(db, "get_subcategory_by_key") else None
            if sub:
                evs = await db.list_events_by_subcategory(int(sub["id"]))
                for ev in evs:
                    ev_id = str(ev["id"])
                    det_en = await db.get_event_detail(ev_id, "en") or {}
                    det_bn = await db.get_event_detail(ev_id, "bn") or {}
                    extra = det_en.get("extra_json") or {}
                    sym = str(ev.get("prize_token") or extra.get("token") or det_en.get("short_title") or "ALPHA").upper()
                    by_key[f"ev:{ev_id}"] = {
                        "id": f"ev:{ev_id}",
                        "symbol": sym,
                        "date": ev.get("start_at") or ev.get("created_at"),
                        "amount_text": str(ev.get("prize_pool_text") or "").strip() or None,
                        "req_en": str(extra.get("threshold") or "").strip() or None,
                        "req_bn": str((det_bn.get("extra_json") or {}).get("threshold") or extra.get("threshold") or "").strip() or None,
                        "source_url": ev.get("official_url"),
                        "is_live_marker": False,
                    }
        except Exception as exc:  # noqa: BLE001
            logger.debug("Airdrop events lookup skipped: %s", type(exc).__name__)

    # 2. Admin-curated airdrops (override matching symbol+date or add new history)
    if hasattr(db, "list_curated_details"):
        curated = await _list_curated_cached(db, cache, "airdrop", limit=100)
        for c in curated:
            body = c.get("body_json") or {}
            sym = str(c["symbol"]).upper()
            entry = {
                "id": f"cur:{c['id']}",
                "symbol": sym,
                "date": c.get("starts_at") or c.get("created_at"),
                "amount_text": str(body.get("amount_text") or "").strip() or None,
                "req_en": str(body.get("requirement_en") or "").strip() or None,
                "req_bn": str(body.get("requirement_bn") or body.get("requirement_en") or "").strip() or None,
                "source_url": c.get("source_url"),
                "is_live_marker": False,
            }
            # Override any event entry for same symbol if curated provides authoritative record
            override_k = next((k for k, v in by_key.items() if v["symbol"] == sym), None)
            if override_k:
                del by_key[override_k]
            by_key[entry["id"]] = entry

    entries = list(by_key.values())
    entries.sort(
        key=lambda e: ensure_utc(e["date"]) if isinstance(e.get("date"), datetime) else datetime(1970, 1, 1, tzinfo=timezone.utc),
        reverse=True,
    )
    return entries


async def show_airdrops_list(
    update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 0
) -> None:
    lang, role, _, _ = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "details_airdrops", role=role):
        return
    db = context.bot_data["db"]
    md = _get_market(context)
    cache = context.bot_data.get("cache")
    entries = await _collect_airdrop_entries(db, md, cache=cache)

    if not entries:
        b_back = t(lang, "common_back")
        await show_screen(
            update,
            context,
            screen="tad_airdrops_list",
            text=t(lang, "airdrops_empty"),
            rows=[[b_back]],
            button_map={b_back: {"action": "tad_details_menu"}},
            lang=lang,
        )
        return

    total_pages = max(1, (len(entries) + DETAILS_PAGE_SIZE - 1) // DETAILS_PAGE_SIZE)
    p = max(0, min(int(page), total_pages - 1))
    slice_entries = entries[p * DETAILS_PAGE_SIZE : (p + 1) * DETAILS_PAGE_SIZE]

    lines = [
        "🪂 <b>সাম্প্রতিক Alpha Airdrop</b>" if lang == "bn" else "🪂 <b>Recent Alpha Airdrops</b>",
        "",
    ]
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    num_row: list[str] = []
    parsed_amts: list[tuple[Decimal, str] | None] = [
        extract_nonstable_amount_and_token(str(e.get("amount_text") or ""))
        for e in slice_entries
    ]
    distinct_syms = sorted({p[1] for p in parsed_amts if p is not None and not is_stablecoin_token(p[1])})
    usd_by_sym: dict[str, Decimal | None] = {}
    if distinct_syms:
        resolved_prices = await asyncio.gather(
            *(_resolve_token_usd_price(context, md, sym, surface="airdrops_list") for sym in distinct_syms),
            return_exceptions=True,
        )
        for sym, res in zip(distinct_syms, resolved_prices):
            usd_by_sym[sym] = res if isinstance(res, Decimal) and res > 0 else None

    for idx, e in enumerate(slice_entries, 1):
        d_txt = format_dhaka_date_human(e["date"], lang, include_year=False) if isinstance(e.get("date"), datetime) else "—"
        usdt_note = ""
        parsed = parsed_amts[idx - 1]
        if parsed is not None:
            amt_dec, tok_sym = parsed
            p_dec = usd_by_sym.get(tok_sym)
            if p_dec is not None and p_dec > 0:
                usdt_note = f" (≈ {format_usd_value(amt_dec * p_dec)})"
        amt_part = (
            (f" · {escape(e['amount_text'])}{usdt_note} করে" if lang == "bn" else f" · {escape(e['amount_text'])}{usdt_note} each")
            if e.get("amount_text")
            else ""
        )
        lines.append(f"{idx}. <b>{escape(e['symbol'])}</b> · {d_txt}{amt_part}")
        btn_lbl = f"{idx}. {e['symbol']}"
        num_row.append(btn_lbl)
        bmap[btn_lbl] = {"action": "tad_airdrop_detail", "entry_id": e["id"], "page": p}
        if len(num_row) == 2:
            rows.append(num_row)
            num_row = []
    if num_row:
        rows.append(num_row)

    nav_row: list[str] = []
    if p > 0:
        prev_lbl = t(lang, "common_prev")
        nav_row.append(prev_lbl)
        bmap[prev_lbl] = {"action": "tad_airdrops_list", "page": p - 1}
    if p + 1 < total_pages:
        next_lbl = t(lang, "common_next")
        nav_row.append(next_lbl)
        bmap[next_lbl] = {"action": "tad_airdrops_list", "page": p + 1}
    if nav_row:
        rows.append(nav_row)

    b_back = t(lang, "common_back")
    rows.append([b_back])
    bmap[b_back] = {"action": "tad_details_menu"}

    await show_screen(
        update,
        context,
        screen="tad_airdrops_list",
        text="\n".join(lines),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"page": p},
    )


async def show_airdrop_detail(
    update: Update, context: ContextTypes.DEFAULT_TYPE, entry_id: str, page: int = 0
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    db = context.bot_data["db"]
    md = _get_market(context)
    cache = context.bot_data.get("cache")
    entries = await _collect_airdrop_entries(db, md, cache=cache)
    entry = next((e for e in entries if e["id"] == entry_id), None)
    if entry is None:
        await show_airdrops_list(update, context, page=page)
        return
    d_full = format_dhaka_date_human(entry["date"], lang, include_year=True) if isinstance(entry.get("date"), datetime) else "—"
    lines = [f"🪂 <b>{escape(entry['symbol'])} Airdrop</b> · {d_full}"]
    reg_snap = await md.ensure_registry()
    tk_air = reg_snap.lookup(f"spot:{entry['symbol']}") or next(
        iter(reg_snap.by_symbol_exact.get(str(entry["symbol"]).lower(), ())), None
    )
    if tk_air is not None:
        lines.append(_listing_block(tk_air, lang, md=md))
    if entry.get("amount_text"):
        usdt_note = ""
        missing_tok: str | None = None
        parsed = extract_nonstable_amount_and_token(str(entry["amount_text"]))
        if parsed is not None:
            amt_dec, tok_sym = parsed
            if not is_stablecoin_token(tok_sym):
                p_dec = await _resolve_token_usd_price(context, md, tok_sym, surface="airdrops_detail")
                if p_dec is not None and p_dec > 0:
                    usdt_note = f" (≈ {format_usd_value(amt_dec * p_dec)})"
                else:
                    missing_tok = tok_sym
        lines.append(
            f"পরিমাণ: <b>{escape(entry['amount_text'])}</b>{usdt_note} করে"
            if lang == "bn"
            else f"Amount: <b>{escape(entry['amount_text'])}</b>{usdt_note} each"
        )
        if missing_tok:
            lines.append(format_price_unavailable_line(missing_tok, lang))
    req_txt = entry.get("req_bn") if lang == "bn" else entry.get("req_en")
    if req_txt:
        lines.append(f"শর্ত: {escape(req_txt)}" if lang == "bn" else f"Requirement: {escape(req_txt)}")
    if entry.get("source_url") and str(entry["source_url"]).startswith("https://"):
        link_lbl = "অফিসিয়াল ঘোষণা" if lang == "bn" else "Official announcement"
        lines.append(f'<a href="{escape(str(entry["source_url"]))}">{link_lbl}</a>')

    b_back = t(lang, "common_back")
    await show_screen(
        update,
        context,
        screen="tad_airdrop_detail",
        text="\n".join(lines),
        rows=[[b_back]],
        button_map={b_back: {"action": "tad_airdrops_list", "page": page}},
        lang=lang,
    )


async def _collect_upcoming_entries(
    db: Any, md: MarketDataService, *, now_utc: datetime | None = None, cache: Any | None = None
) -> list[dict[str, Any]]:
    now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
    dated: list[dict[str, Any]] = []
    undated: list[dict[str, Any]] = []

    if hasattr(db, "list_curated_details"):
        curated = await _list_curated_cached(db, cache, "upcoming", limit=100)
        for c in curated:
            st_dt = c.get("starts_at")
            if isinstance(st_dt, datetime) and ensure_utc(st_dt) <= now_dt:
                # Past items drop off automatically (Section 7.11)
                continue
            body = c.get("body_json") or {}
            item = {
                "id": f"cur:{c['id']}",
                "project": c.get("token_name") or c["symbol"],
                "symbol": str(c["symbol"]).upper(),
                "item_type": str(body.get("type") or "TGE"),
                "starts_at": ensure_utc(st_dt) if isinstance(st_dt, datetime) else None,
                "req_en": str(body.get("requirement_en") or "").strip() or None,
                "req_bn": str(body.get("requirement_bn") or body.get("requirement_en") or "").strip() or None,
                "source_url": c.get("source_url"),
            }
            if item["starts_at"] is not None:
                dated.append(item)
            else:
                undated.append(item)

    # Also include future listingTime signals from Alpha token list (labelled clearly)
    list_res = await md.get_alpha_token_list(now_utc=now_dt)
    seen_syms = {x["symbol"] for x in dated + undated}
    for tk in list_res.data or []:
        lt = tk.get("listing_time")
        sym = str(tk.get("symbol") or "").upper()
        if isinstance(lt, datetime) and ensure_utc(lt) > now_dt and sym not in seen_syms:
            seen_syms.add(sym)
            dated.append(
                {
                    "id": f"tk:{tk['token_id']}",
                    "project": str(tk.get("name") or sym),
                    "symbol": sym,
                    "item_type": "TGE" if tk.get("online_tge") else "First Listing",
                    "starts_at": ensure_utc(lt),
                    "req_en": None,
                    "req_bn": None,
                    "source_url": None,
                }
            )

    dated.sort(key=lambda x: x["starts_at"])
    return dated + undated


async def show_upcoming_list(
    update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 0
) -> None:
    lang, role, _, _ = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "details_upcoming", role=role):
        return
    db = context.bot_data["db"]
    md = _get_market(context)
    cache = context.bot_data.get("cache")
    entries = await _collect_upcoming_entries(db, md, cache=cache)

    if not entries:
        b_back = t(lang, "common_back")
        await show_screen(
            update,
            context,
            screen="tad_upcoming_list",
            text=t(lang, "upcoming_empty"),
            rows=[[b_back]],
            button_map={b_back: {"action": "tad_details_menu"}},
            lang=lang,
        )
        return

    total_pages = max(1, (len(entries) + DETAILS_PAGE_SIZE - 1) // DETAILS_PAGE_SIZE)
    p = max(0, min(int(page), total_pages - 1))
    slice_entries = entries[p * DETAILS_PAGE_SIZE : (p + 1) * DETAILS_PAGE_SIZE]

    lines = ["📅 <b>আসন্ন</b>" if lang == "bn" else "📅 <b>Upcoming</b>", ""]
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    num_row: list[str] = []
    for idx, e in enumerate(slice_entries, 1):
        if isinstance(e.get("starts_at"), datetime):
            dt_s = f"{format_dhaka_event_datetime(e['starts_at'], lang)} {'ঢাকা' if lang == 'bn' else 'Dhaka'}"
        else:
            dt_s = "তারিখ এখনো ঘোষণা হয়নি" if lang == "bn" else "Date not announced yet"
        lines.append(
            f"{idx}. <b>{escape(e['project'])}</b> ({escape(e['symbol'])}) · {escape(e['item_type'])} · {dt_s}"
        )
        lbl = f"{idx}. {e['symbol']}"
        num_row.append(lbl)
        bmap[lbl] = {"action": "tad_upcoming_detail", "entry_id": e["id"], "page": p}
        if len(num_row) == 2:
            rows.append(num_row)
            num_row = []
    if num_row:
        rows.append(num_row)

    b_back = t(lang, "common_back")
    rows.append([b_back])
    bmap[b_back] = {"action": "tad_details_menu"}
    await show_screen(
        update,
        context,
        screen="tad_upcoming_list",
        text="\n".join(lines),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"page": p},
    )


async def show_upcoming_detail(
    update: Update, context: ContextTypes.DEFAULT_TYPE, entry_id: str, page: int = 0
) -> None:
    lang, _, _, _ = await _get_lang_and_lock_flags(update, context)
    db = context.bot_data["db"]
    md = _get_market(context)
    cache = context.bot_data.get("cache")
    entries = await _collect_upcoming_entries(db, md, cache=cache)
    e = next((x for x in entries if x["id"] == entry_id), None)
    if e is None:
        await show_upcoming_list(update, context, page=page)
        return
    if isinstance(e.get("starts_at"), datetime):
        dt_s = f"{format_dhaka_event_datetime(e['starts_at'], lang)} {'ঢাকা' if lang == 'bn' else 'Dhaka'}"
        days_rem = max(0, int((ensure_utc(e["starts_at"]) - datetime.now(timezone.utc)).total_seconds() // 86400))
        cd_line = f"⏳ আর {to_bn_digits(days_rem)} দিন" if lang == "bn" else f"⏳ In {days_rem} day(s)"
    else:
        dt_s = "তারিখ এখনো ঘোষণা হয়নি" if lang == "bn" else "Date not announced yet"
        cd_line = ""
    lines = [f"📅 <b>{escape(e['project'])}</b> ({escape(e['symbol'])})", f"Type: {escape(e['item_type'])}", f"Time: {dt_s}"]
    reg_snap = await md.ensure_registry()
    tk_upc = reg_snap.lookup(str(e.get("id") or "").removeprefix("tk:")) or next(
        iter(reg_snap.by_symbol_exact.get(str(e["symbol"]).lower(), ())), None
    )
    if tk_upc is not None:
        lines.append(_listing_block(tk_upc, lang, md=md))
    if cd_line:
        lines.append(cd_line)
    req_txt = e.get("req_bn") if lang == "bn" else e.get("req_en")
    if req_txt:
        lines.append(f"শর্ত: {escape(req_txt)}" if lang == "bn" else f"Requirement: {escape(req_txt)}")
    if e.get("source_url") and str(e["source_url"]).startswith("https://"):
        lbl = "অফিসিয়াল ঘোষণা" if lang == "bn" else "Official announcement"
        lines.append(f'<a href="{escape(str(e["source_url"]))}">{lbl}</a>')
    b_back = t(lang, "common_back")
    await show_screen(
        update,
        context,
        screen="tad_upcoming_detail",
        text="\n".join(lines),
        rows=[[b_back]],
        button_map={b_back: {"action": "tad_upcoming_list", "page": page}},
        lang=lang,
    )


async def show_project_card(
    update: Update, context: ContextTypes.DEFAULT_TYPE, token_id: str
) -> None:
    lang, role, nonprem, flags = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "details_project", role=role):
        return
    db = context.bot_data["db"]
    md = _get_market(context)
    tk, _, _ = await md.get_token_by_id(token_id)
    if tk is None:
        await show_details_menu(update, context)
        return

    cg, quote = await asyncio.gather(
        md.get_verified_coingecko_detail(tk),
        md.get_universal_quote(tk),
        return_exceptions=True,
    )
    eff_cg = cg if isinstance(cg, dict) else None
    eff_q = quote if isinstance(quote, dict) else {}
    sym = str(tk["symbol"]).upper()
    name = str(tk.get("name") or sym)
    lines = [f"🧩 <b>{escape(name)}</b> ({escape(sym)})", _listing_block(tk, lang, md=md)]

    if eff_cg and eff_cg.get("description_en"):
        desc_txt, is_en_fallback = await md.get_project_description_for_lang(
            str(eff_cg["coingecko_id"]), str(eff_cg["description_en"]), lang
        )
        lines.append(escape(desc_txt))
        if is_en_fallback and lang == "bn":
            lines.append("<i>(ইংরেজি মূল বিবরণ দেখানো হয়েছে)</i>")
        if eff_cg.get("categories"):
            cat_s = escape(", ".join(eff_cg["categories"]))
            lines.append(f"বিভাগ: {cat_s}" if lang == "bn" else f"Categories: {cat_s}")
    else:
        lines.append(
            "বিস্তারিত বিবরণ এখনো পাওয়া যায়নি।"
            if lang == "bn"
            else "Detailed description not available yet."
        )

    tot_s = to_decimal(tk.get("total_supply"))
    circ_s = to_decimal(tk.get("circulating_supply"))
    if tot_s and tot_s > 0:
        pct_s = ""
        if circ_s and circ_s > 0:
            pct = (circ_s / tot_s) * Decimal("100")
            if Decimal("0") <= pct <= Decimal("100"):
                pct_s = f" ({pct.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}%)"
        lines.append(
            (f"মোট supply: {format_compact_number(tot_s)}" if lang == "bn" else f"Total supply: {format_compact_number(tot_s)}")
            + (f" · Circulating: {format_compact_number(circ_s)}{pct_s}" if circ_s and circ_s > 0 else "")
        )
    mcap_s = format_compact_usd(eff_q.get("market_cap") if eff_q.get("market_cap") is not None else tk.get("market_cap"))
    fdv_s = format_compact_usd(eff_q.get("fdv") if eff_q.get("fdv") is not None else tk.get("fdv"))
    if mcap_s != "—" or fdv_s != "—":
        lines.append(f"Market cap: {mcap_s} · FDV: {fdv_s}")

    # Curated allocation breakdown ONLY when explicitly sourced (Section 7.12, keyed by registry_id -> symbol)
    if hasattr(db, "list_curated_details"):
        cache = context.bot_data.get("cache")
        rid_p = str(tk.get("registry_id") or "")
        proj_notes = (
            await _list_curated_cached(db, cache, "project", registry_id=rid_p, limit=1)
            if rid_p
            else []
        )
        if not proj_notes:
            proj_notes = await _list_curated_cached(db, cache, "project", symbol=sym, limit=1)
        if proj_notes:
            allocs = (proj_notes[0].get("body_json") or {}).get("allocations") or []
            if allocs:
                lines.append("Allocation:" if lang == "en" else "বণ্টন (Allocation):")
                for a in allocs[:6]:
                    lines.append(f"• {escape(str(a.get('name') or ''))}: {escape(str(a.get('percent') or ''))}%")
            if proj_notes[0].get("source_url"):
                lines.append(f'<a href="{escape(str(proj_notes[0]["source_url"]))}">{"সূত্র" if lang == "bn" else "Source"}</a>')

    link_parts: list[str] = []
    if eff_cg and eff_cg.get("website"):
        link_parts.append(f'<a href="{escape(eff_cg["website"])}">Website</a>')
    if eff_cg and eff_cg.get("twitter_url"):
        link_parts.append(f'<a href="{escape(eff_cg["twitter_url"])}">X</a>')
    exp_u = build_explorer_url(tk.get("chain_name"), tk.get("contract_address"), chain_id=tk.get("chain_id"))
    if exp_u:
        link_parts.append(f'<a href="{escape(exp_u)}">Explorer</a>')
    if link_parts:
        lines.append(" · ".join(link_parts))
    if eff_cg:
        lines.append(t(lang, "coingecko_attr"))

    eff_tid = str(tk.get("registry_id") or tk.get("token_id") or token_id)
    b_info = _maybe_lock(t(lang, "tools_info"), "tools_info", nonprem, flags)
    b_price = _maybe_lock(t(lang, "tools_price"), "tools_price", nonprem, flags)
    b_backers = _maybe_lock(t(lang, "details_backers"), "details_backers", nonprem, flags)
    b_unlocks = _maybe_lock(t(lang, "details_unlocks"), "details_unlocks", nonprem, flags)
    b_back = t(lang, "common_back")
    rows = [[b_info, b_price], [b_backers, b_unlocks], [b_back]]
    bmap = {
        b_info: {"action": "tad_info_card", "token_id": eff_tid},
        b_price: {"action": "tad_price_card", "token_id": eff_tid},
        b_backers: {"action": "tad_backers_card", "token_id": eff_tid},
        b_unlocks: {"action": "tad_unlocks_card", "token_id": eff_tid},
        b_back: {"action": "tad_details_menu"},
    }
    await show_screen(
        update,
        context,
        screen="tad_project_card",
        text="\n".join(lines),
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"token_id": eff_tid},
    )


async def show_backers_card(
    update: Update, context: ContextTypes.DEFAULT_TYPE, token_id: str
) -> None:
    lang, role, nonprem, flags = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "details_backers", role=role):
        return
    db = context.bot_data["db"]
    md = _get_market(context)
    tk, _, _ = await md.get_token_by_id(token_id)
    if tk is None:
        await show_details_menu(update, context)
        return
    sym = str(tk["symbol"]).upper()
    name = str(tk.get("name") or sym)
    eff_tid = str(tk.get("registry_id") or tk.get("token_id") or token_id)
    rid_b = str(tk.get("registry_id") or "")
    cache = context.bot_data.get("cache")
    curated = (
        await _list_curated_cached(db, cache, "backers", registry_id=rid_b, limit=1)
        if rid_b
        else []
    )
    if not curated:
        curated = await _list_curated_cached(db, cache, "backers", symbol=sym, limit=1)
    listing_block = _listing_block(tk, lang, md=md)

    if not curated:
        text = (
            f"🏦 <b>{escape(name)}</b> ({escape(sym)})\n{listing_block}\n\n"
            + (
                f"{escape(sym)}-এর backer তথ্য এখনো যাচাই করা সূত্র থেকে পাওয়া যায়নি।\nযাচাই ছাড়া আমরা অনুমান করে কিছু দেখাই না।"
                if lang == "bn"
                else f"Verified backer data for {escape(sym)} is not available yet.\nWe do not guess investor names."
            )
        )
    else:
        c = curated[0]
        body = c.get("body_json") or {}
        rounds = list(body.get("rounds") or [])
        rounds.sort(key=lambda r: str(r.get("date") or ""), reverse=True)
        tot_raised = to_decimal(body.get("total_raised"))
        if tot_raised is None and rounds:
            s_tot = sum((to_decimal(r.get("amount")) or Decimal("0") for r in rounds), Decimal("0"))
            tot_raised = s_tot if s_tot > 0 else None
        head = (
            f"🏦 <b>{escape(name)}</b> · মোট উঠেছে <b>{format_compact_usd(tot_raised)}</b>"
            if (lang == "bn" and tot_raised)
            else f"🏦 <b>{escape(name)}</b> · Total raised <b>{format_compact_usd(tot_raised)}</b>"
            if tot_raised
            else f"🏦 <b>{escape(name)}</b>"
        )
        lines = [head, listing_block]
        for r in rounds[:6]:
            r_amt = format_compact_usd(r.get("amount"))
            lines.append(f"\n<b>{escape(str(r.get('round') or 'Round'))}</b> · {escape(str(r.get('date') or ''))} · {r_amt}")
            leads = r.get("lead_investors") or []
            others = r.get("other_investors") or []
            if leads:
                lines.append(f"Lead: {escape(', '.join(str(x) for x in leads))}")
            if others:
                lbl = "অন্যান্য" if lang == "bn" else "Others"
                lines.append(f"{lbl}: {escape(', '.join(str(x) for x in others))}")
        if c.get("source_url"):
            src_lbl = "অফিসিয়াল ঘোষণা" if lang == "bn" else "Official announcement"
            lines.append(f'\n{"সূত্র" if lang == "bn" else "Source"}: <a href="{escape(str(c["source_url"]))}">{src_lbl}</a>')
        text = "\n".join(lines)

    b_proj = _maybe_lock(t(lang, "details_project"), "details_project", nonprem, flags)
    b_info = _maybe_lock(t(lang, "tools_info"), "tools_info", nonprem, flags)
    b_back = t(lang, "common_back")
    await show_screen(
        update,
        context,
        screen="tad_backers_card",
        text=text,
        rows=[[b_proj, b_info], [b_back]],
        button_map={
            b_proj: {"action": "tad_project_card", "token_id": token_id},
            b_info: {"action": "tad_info_card", "token_id": token_id},
            b_back: {"action": "tad_details_menu"},
        },
        lang=lang,
        state_json={"token_id": token_id},
    )


def _select_future_unlocks(events_list: list[dict[str, Any]], now_dt: datetime) -> list[dict[str, Any]]:
    future: list[dict[str, Any]] = []
    for ev in events_list:
        raw_d = ev.get("date")
        dt_val: datetime | None = None
        if isinstance(raw_d, datetime):
            dt_val = ensure_utc(raw_d)
        elif isinstance(raw_d, str) and raw_d.strip():
            try:
                dt_val = ensure_utc(datetime.fromisoformat(raw_d.strip().replace("Z", "+00:00")))
            except ValueError:
                dt_val = None
        if dt_val is not None and dt_val > now_dt:
            future.append({**ev, "date_dt": dt_val})
    future.sort(key=lambda x: x["date_dt"])
    return future


async def show_unlocks_card(
    update: Update, context: ContextTypes.DEFAULT_TYPE, token_id: str, *, now_utc: datetime | None = None
) -> None:
    lang, role, nonprem, flags = await _get_lang_and_lock_flags(update, context)
    if not await check_premium_access_or_prompt(update, context, "details_unlocks", role=role):
        return
    now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
    db = context.bot_data["db"]
    md = _get_market(context)
    tk, fetched_at, _ = await md.get_token_by_id(token_id)
    if tk is None:
        await show_details_menu(update, context)
        return
    sym = str(tk["symbol"]).upper()
    name = str(tk.get("name") or sym)
    rid_u = str(tk.get("registry_id") or "")
    cache = context.bot_data.get("cache")
    curated = (
        await _list_curated_cached(db, cache, "unlocks", registry_id=rid_u, limit=1)
        if rid_u
        else []
    )
    if not curated:
        curated = await _list_curated_cached(db, cache, "unlocks", symbol=sym, limit=1)
    listing_block = _listing_block(tk, lang, md=md)

    next_unlock: dict[str, Any] | None = None
    curated_id: str | None = None
    if not curated:
        text = (
            f"🔓 <b>{escape(name)}</b> ({escape(sym)})\n{listing_block}\n\n"
            + (
                f"{escape(sym)}-এর unlock তথ্য এখনো যাচাই করা সূত্র থেকে পাওয়া যায়নি।\nযাচাই ছাড়া আমরা অনুমান করে কিছু দেখাই না।"
                if lang == "bn"
                else f"Verified unlock data for {escape(sym)} is not available yet.\nWe do not guess unlock schedules."
            )
        )
    else:
        c = curated[0]
        curated_id = str(c["id"])
        future = _select_future_unlocks(list((c.get("body_json") or {}).get("unlocks") or []), now_dt)
        if not future:
            text = (
                f"🔓 <b>{escape(name)}</b> ({escape(sym)})\n{listing_block}\n\n"
                + (
                    f"{escape(sym)}-এর যাচাই করা তথ্যে আর কোনো আসন্ন unlock নেই।"
                    if lang == "bn"
                    else f"No upcoming unlock in verified data for {escape(sym)}."
                )
            )
        else:
            next_unlock = future[0]
            amt_tok = to_decimal(next_unlock.get("amount")) or Decimal("0")
            uq = await md.get_universal_quote(tk)
            cur_p = uq.get("price") if uq.get("price") is not None else to_decimal(tk.get("price"))
            if (cur_p is None or cur_p <= 0) and amt_tok > 0 and not is_stablecoin_token(sym):
                cur_p = await _resolve_token_usd_price(context, md, sym, tk=tk, surface="unlocks")
            circ_s = to_decimal(tk.get("circulating_supply"))
            d_str = format_dhaka_date_human(next_unlock["date_dt"], lang, include_year=True)

            est_part = ""
            if cur_p is not None and cur_p > 0 and amt_tok > 0:
                est_usd = amt_tok * cur_p
                est_part = f" (≈ {format_usd_value(est_usd)})"
            lines = [
                f"🔓 <b>{escape(name)}</b> {'পরের unlock' if lang == 'bn' else 'next unlock'}: <b>{d_str}</b>",
                listing_block,
                f"{'পরিমাণ' if lang == 'bn' else 'Amount'}: <b>{format_compact_number(amt_tok)} {escape(sym)}</b>{est_part}",
            ]
            if not est_part and amt_tok > 0 and not is_stablecoin_token(sym):
                lines.append(format_price_unavailable_line(sym, lang))
            if circ_s is not None and circ_s > 0 and amt_tok > 0:
                pct_circ = ((amt_tok / circ_s) * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                lines.append(
                    f"Circulating supply-এর <b>{pct_circ}%</b>"
                    if lang == "bn"
                    else f"<b>{pct_circ}%</b> of circulating supply"
                )
            if next_unlock.get("allocation"):
                lines.append(
                    f"{'কার জন্য' if lang == 'bn' else 'For'}: {escape(str(next_unlock['allocation']))}"
                )
            if len(future) > 1:
                lines.append("")
                for nxt in future[1:4]:
                    lines.append(
                        f"• {format_dhaka_date_human(nxt['date_dt'], lang)}: "
                        f"{format_compact_number(nxt.get('amount'))} {escape(sym)}"
                    )
            if c.get("source_url"):
                lines.append(f'\n<a href="{escape(str(c["source_url"]))}">{"সূত্র" if lang == "bn" else "Source"}</a>')
            if est_part:
                lines.append(format_dhaka_as_of(fetched_at, lang))
            text = "\n".join(lines)

    b_proj = _maybe_lock(t(lang, "details_project"), "details_project", nonprem, flags)
    b_info = _maybe_lock(t(lang, "tools_info"), "tools_info", nonprem, flags)
    b_back = t(lang, "common_back")
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    if next_unlock is not None and curated_id:
        b_rem = t(lang, "unlock_remind")
        rows.append([b_rem])
        bmap[b_rem] = {
            "action": "tad_unlock_remind",
            "curated_id": curated_id,
            "symbol": sym,
            "unlock_iso": next_unlock["date_dt"].isoformat(),
            "token_id": token_id,
        }
    rows.append([b_proj, b_info])
    rows.append([b_back])
    bmap[b_proj] = {"action": "tad_project_card", "token_id": token_id}
    bmap[b_info] = {"action": "tad_info_card", "token_id": token_id}
    bmap[b_back] = {"action": "tad_details_menu"}
    await show_screen(
        update,
        context,
        screen="tad_unlocks_card",
        text=text,
        rows=rows,
        button_map=bmap,
        lang=lang,
        state_json={"token_id": token_id},
    )


# =====================================================================
# CENTRAL ACTION & FREE-TEXT DISPATCHERS FOR TOOLS / ALERTS / DETAILS
# =====================================================================
async def handle_tad_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    action_obj: dict[str, Any],
) -> None:
    act = str(action_obj.get("action") or "")
    lang, role, _, _ = await _get_lang_and_lock_flags(update, context)
    uid = int(update.effective_user.id)
    db = context.bot_data["db"]

    if act == "tad_tools_menu":
        await show_tools_menu(update, context)
        return
    if act == "tad_alerts_menu":
        await show_alerts_menu(update, context)
        return
    if act == "tad_details_menu":
        await show_details_menu(update, context)
        return
    if act == "tad_pick_token":
        await show_token_picker(
            update,
            context,
            str(action_obj.get("feature") or "tools_price"),
            page=int(action_obj.get("page") or 0),
        )
        return
    if act == "tad_open_token_feature":
        feat = str(action_obj.get("feature") or "tools_price")
        tid = str(action_obj.get("token_id") or "")
        if feat.startswith("whale_add_token:"):
            aid = feat.split(":", 1)[1]
            al = await db.get_whale_alert(aid)
            if not al or int(al["user_id"]) != uid:
                await show_whale_list(update, context)
                return
            md = _get_market(context)
            tk, _, _ = await md.get_token_by_id(tid)
            if tk is None:
                await show_whale_edit_tokens_menu(update, context, aid)
                return
            if not md.get_token_capabilities(tk)["has_trades"]:
                await show_whale_edit_tokens_menu(
                    update,
                    context,
                    aid,
                    prefix_note=t(lang, "whale_no_feed", symbol=escape(str(tk["symbol"]).upper())),
                )
                return
            eff_tid = str(tk.get("registry_id") or tk.get("token_id") or tid)
            sym_u = str(tk["symbol"]).upper()
            tokens_list = list(al.get("tokens_json") or [])
            if not tokens_list:
                tokens_list = [{
                    "token_id": str(al.get("token_id") or ""),
                    "registry_id": str(al.get("registry_id") or al.get("token_id") or ""),
                    "symbol": str(al.get("symbol") or "").upper(),
                }]
            existing_keys = {str(x.get("registry_id") or x.get("token_id") or "") for x in tokens_list}
            if eff_tid not in existing_keys:
                tokens_list.append({
                    "token_id": eff_tid,
                    "registry_id": eff_tid,
                    "symbol": sym_u,
                    "contract_address": tk.get("contract_address"),
                    "chain_id": tk.get("chain_id"),
                    "alpha_id": tk.get("alpha_id"),
                    "spot_base": tk.get("spot_base"),
                })
                await db.update_whale_alert(aid, tokens_json=tokens_list)
                cache = context.bot_data.get("cache")
                if cache is not None and hasattr(cache, "invalidate_user_alerts"):
                    cache.invalidate_user_alerts(uid)
            sym_names = ", ".join(str(x.get("symbol") or "").upper() for x in tokens_list)
            await show_whale_detail(
                update,
                context,
                aid,
                prefix_note=f"{t(lang, 'whale_tokens_saved', count=len(tokens_list))}\n{escape(sym_names)}",
            )
            return
        if feat == "tools_price":
            await show_price_card(update, context, tid)
        elif feat == "tools_chart":
            await show_chart_view(update, context, tid, "1h")
        elif feat == "tools_hourly":
            await show_hourly_view(update, context, tid)
        elif feat == "tools_info":
            await show_info_card(update, context, tid)
        elif feat == "alerts_price":
            await show_price_alert_direction(update, context, tid)
        elif feat == "alerts_whale":
            await show_whale_amount_prompt(update, context, tid)
        elif feat == "alerts_spike":
            await show_spike_pct_prompt(update, context, tid)
        elif feat == "details_project":
            await show_project_card(update, context, tid)
        elif feat == "details_backers":
            await show_backers_card(update, context, tid)
        elif feat == "details_unlocks":
            await show_unlocks_card(update, context, tid)
        else:
            await show_price_card(update, context, tid)
        return
    if act == "tad_search_start":
        await show_search_prompt(update, context, return_to=str(action_obj.get("return_to") or "tools_price"))
        return
    if act == "tad_search_wider":
        await handle_search_wider(
            update,
            context,
            str(action_obj.get("query") or ""),
            str(action_obj.get("return_to") or "tools_price"),
        )
        return
    if act == "tad_price_card":
        await show_price_card(update, context, str(action_obj["token_id"]))
        return
    if act == "tad_chart_view":
        await show_chart_view(
            update, context, str(action_obj["token_id"]), str(action_obj.get("interval") or "1h")
        )
        return
    if act == "tad_hourly_view":
        await show_hourly_view(update, context, str(action_obj["token_id"]))
        return
    if act == "tad_info_card":
        await show_info_card(update, context, str(action_obj["token_id"]))
        return
    if act == "tad_top_losers":
        await show_top_losers(update, context)
        return

    # Alerts actions
    cache = context.bot_data.get("cache")
    if act == "tad_toggle_master":
        kind = str(action_obj.get("kind") or "price")
        cfg = await _get_cached_alert_settings(db, cache, uid)
        if kind == "price":
            await db.upsert_user_alert_settings(uid, price_alert_enabled=not cfg["price_alert_enabled"], initialized=True)
            if cache is not None and hasattr(cache, "invalidate_alert_settings"):
                cache.invalidate_alert_settings(uid)
            await show_price_alert_list(update, context)
        elif kind == "whale":
            await db.upsert_user_alert_settings(uid, whale_alert_enabled=not cfg["whale_alert_enabled"], initialized=True)
            if cache is not None and hasattr(cache, "invalidate_alert_settings"):
                cache.invalidate_alert_settings(uid)
            await show_whale_list(update, context)
        elif kind == "spike":
            await db.upsert_user_alert_settings(uid, spike_alert_enabled=not cfg["spike_alert_enabled"], initialized=True)
            if cache is not None and hasattr(cache, "invalidate_alert_settings"):
                cache.invalidate_alert_settings(uid)
            await show_spike_list(update, context)
        return
    if act == "tad_price_alert_list":
        await show_price_alert_list(update, context)
        return
    if act == "tad_price_alert_dir":
        await show_price_alert_direction(update, context, str(action_obj["token_id"]))
        return
    if act == "tad_price_alert_target_start":
        await show_price_alert_target_prompt(
            update, context, str(action_obj["token_id"]), str(action_obj.get("direction") or "above")
        )
        return
    if act == "tad_price_alert_save":
        tid = str(action_obj["token_id"])
        direction = str(action_obj.get("direction") or "above")
        target = Decimal(str(action_obj["target"]))
        rep = bool(action_obj.get("repeat_mode", False))
        md = _get_market(context)
        tk, _, _ = await md.get_token_by_id(tid)
        sym = str((tk or {}).get("symbol") or "TOKEN").upper()
        uq = await md.get_universal_quote(tk) if tk is not None else {}
        cur_p = uq.get("price") if uq.get("price") is not None else to_decimal((tk or {}).get("price"))
        await db.upsert_user_alert_settings(uid, price_alert_enabled=True, initialized=True)
        await db.create_price_alert(
            user_id=uid,
            token_id=tid,
            symbol=sym,
            direction=direction,
            target_price=target,
            repeat_mode=rep,
            last_checked_price=cur_p,
            **_token_identity_kwargs(tk),
        )
        if cache is not None:
            if hasattr(cache, "invalidate_alert_settings"):
                cache.invalidate_alert_settings(uid)
            if hasattr(cache, "invalidate_user_alerts"):
                cache.invalidate_user_alerts(uid)
        summary = f"{sym} {direction} {format_token_price(target)}"
        await show_price_alert_list(update, context, prefix_note=t(lang, "price_alert_saved", summary=summary))
        return
    if act == "tad_price_alert_detail":
        await show_price_alert_detail(update, context, str(action_obj["alert_id"]))
        return
    if act == "tad_price_alert_toggle":
        aid = str(action_obj["alert_id"])
        al = await db.get_price_alert(aid)
        if al and int(al["user_id"]) == uid:
            new_enabled = not bool(al.get("enabled", False))
            if new_enabled:
                md = _get_market(context)
                cur_p: Decimal | None = None
                try:
                    tk, _, _ = await md.get_token_by_id(str(al.get("registry_id") or al.get("token_id") or ""))
                    if tk is not None:
                        uq = await md.get_universal_quote(tk)
                        cur_p = uq.get("price") if uq.get("price") is not None else to_decimal(tk.get("price"))
                except Exception:  # noqa: BLE001
                    cur_p = None
                if cur_p is not None and cur_p > 0:
                    await db.update_price_alert(aid, enabled=True, last_checked_price=cur_p)
                else:
                    await db.update_price_alert(aid, enabled=True)
            else:
                await db.update_price_alert(aid, enabled=False)
            if cache is not None and hasattr(cache, "invalidate_user_alerts"):
                cache.invalidate_user_alerts(uid)
        await show_price_alert_detail(update, context, aid)
        return

    if act == "tad_whale_list":
        await show_whale_list(update, context)
        return
    if act == "tad_whale_confirm":
        tid = str(action_obj["token_id"])
        sym = str(action_obj["symbol"]).upper()
        amt = Decimal(str(action_obj["amount"]))
        side = str(action_obj["side"])
        side_lbl = t(lang, f"whale_{side}")
        md = _get_market(context)
        tk, _, _ = await md.get_token_by_id(tid)
        listing_block = _listing_block(tk, lang, md=md)
        txt = (
            f"🐋 <b>Whale Alert সেট হবে:</b>\n{listing_block}\n{escape(sym)}-এ {format_compact_usd(amt)} বা তার বেশি {side_lbl} হলে জানাবো"
            if lang == "bn"
            else f"🐋 <b>Whale Alert to save:</b>\n{listing_block}\nAlert me on {format_compact_usd(amt)}+ {side_lbl} in {escape(sym)}"
        )
        b_save = t(lang, "btn_save")
        b_cancel = t(lang, "common_cancel")
        await show_screen(
            update,
            context,
            screen="tad_whale_confirm",
            text=txt,
            rows=[[b_save], [b_cancel]],
            button_map={
                b_save: {"action": "tad_whale_save", "token_id": tid, "symbol": sym, "amount": str(amt), "side": side},
                b_cancel: {"action": "tad_whale_list"},
            },
            lang=lang,
        )
        return
    if act == "tad_whale_save":
        await db.upsert_user_alert_settings(uid, whale_alert_enabled=True, initialized=True)
        amt = Decimal(str(action_obj["amount"]))
        sym = str(action_obj["symbol"]).upper()
        side = str(action_obj["side"])
        tid = str(action_obj["token_id"])
        md = _get_market(context)
        tk, _, _ = await md.get_token_by_id(tid)
        ident = _token_identity_kwargs(tk)
        eff_rid = ident.get("registry_id") or tid
        init_tokens = [{
            "token_id": tid,
            "registry_id": eff_rid,
            "symbol": sym,
            "contract_address": ident.get("contract_address"),
            "chain_id": ident.get("chain_id"),
            "alpha_id": ident.get("alpha_id"),
            "spot_base": ident.get("spot_base"),
        }]
        await db.create_whale_alert(
            user_id=uid,
            token_id=tid,
            symbol=sym,
            min_amount_usdt=amt,
            side=side,
            tokens_json=init_tokens,
            **ident,
        )
        if cache is not None:
            if hasattr(cache, "invalidate_alert_settings"):
                cache.invalidate_alert_settings(uid)
            if hasattr(cache, "invalidate_user_alerts"):
                cache.invalidate_user_alerts(uid)
        await show_whale_list(update, context, prefix_note=t(lang, "whale_saved", summary=f"{sym} {format_compact_usd(amt)}+ ({side})"))
        return
    if act == "tad_whale_detail":
        await show_whale_detail(update, context, str(action_obj["alert_id"]))
        return
    if act == "tad_whale_edit_amount":
        await show_whale_amount_prompt(
            update, context, str(action_obj["token_id"]), edit_alert_id=str(action_obj["alert_id"])
        )
        return
    if act == "tad_whale_edit_side":
        await show_whale_edit_side_prompt(update, context, str(action_obj["alert_id"]))
        return
    if act == "tad_whale_set_side":
        aid = str(action_obj["alert_id"])
        new_side = str(action_obj.get("side") or "both")
        al = await db.get_whale_alert(aid)
        if al and int(al["user_id"]) == uid and new_side in ("buy", "sell", "both"):
            await db.update_whale_alert(aid, side=new_side)
            if cache is not None and hasattr(cache, "invalidate_user_alerts"):
                cache.invalidate_user_alerts(uid)
        await show_whale_detail(
            update,
            context,
            aid,
            prefix_note=t(lang, "whale_saved", summary=f"{(al or {}).get('symbol', '')} ({t(lang, f'whale_{new_side}')})"),
        )
        return
    if act == "tad_whale_edit_tokens":
        await show_whale_edit_tokens_menu(update, context, str(action_obj["alert_id"]))
        return
    if act == "tad_whale_token_remove":
        aid = str(action_obj["alert_id"])
        rm_idx = int(action_obj.get("idx", -1))
        al = await db.get_whale_alert(aid)
        if al and int(al["user_id"]) == uid:
            tokens_list = list(al.get("tokens_json") or [])
            if len(tokens_list) > 1 and 0 <= rm_idx < len(tokens_list):
                tokens_list.pop(rm_idx)
                lead = tokens_list[0]
                await db.update_whale_alert(
                    aid,
                    token_id=str(lead.get("token_id") or al["token_id"]),
                    symbol=str(lead.get("symbol") or al["symbol"]).upper(),
                    registry_id=str(lead.get("registry_id") or lead.get("token_id") or al.get("registry_id") or ""),
                    tokens_json=tokens_list,
                )
                if cache is not None and hasattr(cache, "invalidate_user_alerts"):
                    cache.invalidate_user_alerts(uid)
        await show_whale_edit_tokens_menu(update, context, aid)
        return
    if act == "tad_whale_toggle":
        aid = str(action_obj["alert_id"])
        al = await db.get_whale_alert(aid)
        if al and int(al["user_id"]) == uid:
            await db.update_whale_alert(aid, enabled=not al["enabled"])
            if cache is not None and hasattr(cache, "invalidate_user_alerts"):
                cache.invalidate_user_alerts(uid)
        await show_whale_detail(update, context, aid)
        return

    if act == "tad_spike_list":
        await show_spike_list(update, context)
        return
    if act == "tad_spike_pct_start":
        await show_spike_pct_prompt(update, context, str(action_obj["token_id"]))
        return
    if act == "tad_spike_mult_start":
        win = int(action_obj.get("window") or 60)
        win_lbl = "15m" if win == 15 else "1h"
        b_cancel = t(lang, "common_cancel")
        await show_screen(
            update,
            context,
            screen="tad_spike_mult_input",
            text=t(lang, "spike_mult_prompt", symbol=escape(str(action_obj["symbol"])), pct=str(action_obj["pct"]), window=win_lbl),
            rows=[[b_cancel]],
            button_map={b_cancel: {"action": "tad_spike_list"}},
            lang=lang,
            state_json={
                "token_id": str(action_obj["token_id"]),
                "symbol": str(action_obj["symbol"]),
                "pct": str(action_obj["pct"]),
                "window": win,
            },
            ttl_seconds=300,
        )
        return
    if act == "tad_spike_confirm":
        tid_s = str(action_obj["token_id"])
        sym = str(action_obj["symbol"]).upper()
        pct = Decimal(str(action_obj["pct"]))
        win = int(action_obj["window"])
        mult = Decimal(str(action_obj["mult"]))
        direction = str(action_obj["direction"])
        win_txt = ("১৫ মিনিটে" if win == 15 else "১ ঘণ্টায়") if lang == "bn" else ("15m" if win == 15 else "1 hour")
        md = _get_market(context)
        tk_s, _, _ = await md.get_token_by_id(tid_s)
        listing_block = _listing_block(tk_s, lang, md=md)
        if lang == "bn":
            d_txt = "বাড়লে" if direction == "up" else ("কমলে" if direction == "down" else "পরিবর্তন হলে")
            vol_line = "শুধু দামের পরিবর্তনে জানাবো" if mult <= 1 else f"এবং volume স্বাভাবিকের {mult} গুণ হলে জানাবো"
            txt = f"⚡ <b>Spike Alert সেট হবে:</b>\n{listing_block}\n{escape(sym)} {win_txt} {pct}% বা বেশি {d_txt}\n{vol_line}"
        else:
            d_txt = "rises" if direction == "up" else ("falls" if direction == "down" else "moves")
            vol_line = "price move only (volume multiple off)" if mult <= 1 else f"and volume is {mult}x normal or more"
            txt = f"⚡ <b>Spike Alert to save:</b>\n{listing_block}\nAlert me if {escape(sym)} {d_txt} {pct}% or more in {win_txt}\n{vol_line}"
        b_save = t(lang, "btn_save")
        b_cancel = t(lang, "common_cancel")
        await show_screen(
            update,
            context,
            screen="tad_spike_confirm",
            text=txt,
            rows=[[b_save], [b_cancel]],
            button_map={
                b_save: {**action_obj, "action": "tad_spike_save"},
                b_cancel: {"action": "tad_spike_list"},
            },
            lang=lang,
        )
        return
    if act == "tad_spike_save":
        await db.upsert_user_alert_settings(uid, spike_alert_enabled=True, initialized=True)
        tid_s = str(action_obj["token_id"])
        md = _get_market(context)
        tk_s, _, _ = await md.get_token_by_id(tid_s)
        await db.create_spike_alert(
            user_id=uid,
            token_id=tid_s,
            symbol=str(action_obj["symbol"]).upper(),
            min_percent=Decimal(str(action_obj["pct"])),
            window_minutes=int(action_obj["window"]),
            min_volume_multiple=Decimal(str(action_obj["mult"])),
            direction=str(action_obj["direction"]),
            **_token_identity_kwargs(tk_s),
        )
        if cache is not None:
            if hasattr(cache, "invalidate_alert_settings"):
                cache.invalidate_alert_settings(uid)
            if hasattr(cache, "invalidate_user_alerts"):
                cache.invalidate_user_alerts(uid)
        await show_spike_list(
            update,
            context,
            prefix_note=t(lang, "spike_saved", summary=f"{action_obj['symbol']} {action_obj['pct']}% / {action_obj['mult']}x"),
        )
        return
    if act == "tad_spike_detail":
        await show_spike_detail(update, context, str(action_obj["alert_id"]))
        return
    if act == "tad_spike_toggle":
        aid = str(action_obj["alert_id"])
        al = await db.get_spike_alert(aid)
        if al and int(al["user_id"]) == uid:
            await db.update_spike_alert(aid, enabled=not al["enabled"])
            if cache is not None and hasattr(cache, "invalidate_user_alerts"):
                cache.invalidate_user_alerts(uid)
        await show_spike_detail(update, context, aid)
        return

    if act == "tad_alert_delete_confirm":
        kind = str(action_obj["kind"])
        aid = str(action_obj["alert_id"])
        b_yes = t(lang, "btn_confirm_delete")
        b_cancel = t(lang, "common_cancel")
        back_act = f"tad_{kind}_list" if kind != "price" else "tad_price_alert_list"
        await show_screen(
            update,
            context,
            screen="tad_alert_delete_confirm",
            text=t(lang, "alert_confirm_delete"),
            rows=[[b_yes], [b_cancel]],
            button_map={
                b_yes: {"action": "tad_alert_delete_exec", "kind": kind, "alert_id": aid},
                b_cancel: {"action": back_act},
            },
            lang=lang,
        )
        return
    if act == "tad_alert_delete_exec":
        kind = str(action_obj["kind"])
        aid = str(action_obj["alert_id"])
        if kind == "price":
            await db.delete_price_alert(aid, user_id=uid)
            if cache is not None and hasattr(cache, "invalidate_user_alerts"):
                cache.invalidate_user_alerts(uid)
            await show_price_alert_list(update, context, prefix_note=t(lang, "alert_deleted"))
        elif kind == "whale":
            await db.delete_whale_alert(aid, user_id=uid)
            if cache is not None and hasattr(cache, "invalidate_user_alerts"):
                cache.invalidate_user_alerts(uid)
            await show_whale_list(update, context, prefix_note=t(lang, "alert_deleted"))
        elif kind == "spike":
            await db.delete_spike_alert(aid, user_id=uid)
            if cache is not None and hasattr(cache, "invalidate_user_alerts"):
                cache.invalidate_user_alerts(uid)
            await show_spike_list(update, context, prefix_note=t(lang, "alert_deleted"))
        return

    if act == "tad_my_alerts":
        await show_my_alerts(update, context)
        return

    # Details actions
    if act == "tad_airdrops_list":
        await show_airdrops_list(update, context, page=int(action_obj.get("page", 0)))
        return
    if act == "tad_airdrop_detail":
        await show_airdrop_detail(update, context, str(action_obj["entry_id"]), page=int(action_obj.get("page", 0)))
        return
    if act == "tad_upcoming_list":
        await show_upcoming_list(update, context, page=int(action_obj.get("page", 0)))
        return
    if act == "tad_upcoming_detail":
        await show_upcoming_detail(update, context, str(action_obj["entry_id"]), page=int(action_obj.get("page", 0)))
        return
    if act == "tad_project_card":
        await show_project_card(update, context, str(action_obj["token_id"]))
        return
    if act == "tad_backers_card":
        await show_backers_card(update, context, str(action_obj["token_id"]))
        return
    if act == "tad_unlocks_card":
        await show_unlocks_card(update, context, str(action_obj["token_id"]))
        return
    if act == "tad_unlock_remind":
        u_dt = datetime.fromisoformat(str(action_obj["unlock_iso"]))
        await db.upsert_unlock_reminder(
            user_id=uid,
            curated_id=str(action_obj["curated_id"]),
            symbol=str(action_obj["symbol"]),
            unlock_at=ensure_utc(u_dt),
        )
        d_str = format_dhaka_date_human(u_dt, lang)
        b_back = t(lang, "common_back")
        await show_screen(
            update,
            context,
            screen="tad_unlock_remind_ok",
            text=t(lang, "unlock_reminder_saved", symbol=escape(str(action_obj["symbol"])), date=d_str),
            rows=[[b_back]],
            button_map={b_back: {"action": "tad_unlocks_card", "token_id": str(action_obj["token_id"])}},
            lang=lang,
        )
        return

    await show_main_menu(update, context)


async def handle_tad_text_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    screen = str(session.get("screen") or "")
    raw = (update.effective_message.text or "").strip()
    if screen == "tad_search_input":
        await handle_search_query(update, context, session, raw)
    elif screen == "tad_price_alert_target_input":
        await handle_price_alert_target_input(update, context, session, raw)
    elif screen == "tad_whale_amount_input":
        await handle_whale_amount_input(update, context, session, raw)
    elif screen == "tad_spike_pct_input":
        await handle_spike_pct_input(update, context, session, raw)
    elif screen == "tad_spike_mult_input":
        await handle_spike_mult_input(update, context, session, raw)
    else:
        await show_main_menu(update, context)


# =====================================================================
# ADMIN CONTROLS: SOURCE HEALTH, CURATED DETAILS, KILL SWITCHES (S22)
# =====================================================================
async def show_admin_source_health(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = int(update.effective_user.id)
    role = await resolve_user_role(context, uid, update=update)
    if role not in ("owner", "admin"):
        await show_main_menu(update, context)
        return
    db = context.bot_data["db"]
    cache = context.bot_data.get("cache")
    user = await get_cached_user(context, uid)
    lang = normalize_lang((user or {}).get("language") or "en")
    md = _get_market(context)
    snap = md.source_health_snapshot()
    ba = snap["binance_alpha"]
    engine = context.bot_data.get("alerts_engine")
    al_stats: dict[str, Any] = {}
    cstates: list[dict[str, Any]] = []
    if hasattr(db, "get_admin_source_health_bundle"):
        try:
            bundle = await db.get_admin_source_health_bundle()
            cstates = bundle.get("checkers") or []
            al_stats = bundle.get("alerts_stats") or {}
            if cache is not None and hasattr(cache, "admin_stats"):
                cache.admin_stats.set("alerts_overview", al_stats)
        except Exception as b_exc:  # noqa: BLE001
            logger.debug("Admin source health bundle fallback: %s", type(b_exc).__name__)
    if not al_stats and hasattr(db, "get_alerts_overview_stats"):
        hit_as, val_as = cache.admin_stats.get("alerts_overview") if (cache is not None and hasattr(cache, "admin_stats")) else (False, None)
        if hit_as and isinstance(val_as, dict):
            al_stats = val_as
        else:
            al_stats = await db.get_alerts_overview_stats()
            if cache is not None and hasattr(cache, "admin_stats"):
                cache.admin_stats.set("alerts_overview", al_stats)

    def _fmt_ts(dt: datetime | None) -> str:
        return dt.strftime("%H:%M UTC") if isinstance(dt, datetime) else "never"

    lines = [
        "🩺 <b>Source Health &amp; Alerts Overview</b>",
        "",
        f"• Binance Alpha Tokens: <b>{ba['token_count']}</b> (list ok: {_fmt_ts(ba.get('last_list_ok'))})",
        (
            f"• Alpha Sub-feeds: ticker={_fmt_ts(ba.get('last_ticker_ok'))} · "
            f"klines={_fmt_ts(ba.get('last_klines_ok'))} · agg={_fmt_ts(ba.get('last_agg_ok'))}"
        ),
        f"• Unit Discrepancies Flagged: <b>{ba['unit_discrepancies']}</b>",
    ]
    ur = snap.get("universal_registry") or {}
    if ur:
        lines.extend(
            [
                "",
                "<b>Universal Registry (World Catalogs, secret-free):</b>",
                f"• Ready: <b>{'yes' if ur.get('ready') else 'warming'}</b> · Build: {ur.get('last_build_ms', 0)}ms · Total: <b>{ur.get('total_tokens', 0):,}</b> tokens · DEX cache: {ur.get('dex_cached_count', 0)} (hits={ur.get('dex_on_demand_hits', 0)})",
                f"• Binance Spot Universe: <b>{ur.get('spot_symbol_count', 0):,}</b> bases (age={ur.get('spot_age_s') if ur.get('spot_age_s') is not None else 'n/a'}s)",
                f"• CoinGecko Catalog: list=<b>{ur.get('cg_coin_list_count', 0):,}</b> (age={ur.get('cg_list_age_s') if ur.get('cg_list_age_s') is not None else 'n/a'}s) · markets={ur.get('cg_markets_count', 0)} (age={ur.get('cg_markets_age_s') if ur.get('cg_markets_age_s') is not None else 'n/a'}s)",
                f"• Alpha Age: {ur.get('alpha_age_s') if ur.get('alpha_age_s') is not None else 'n/a'}s",
            ]
        )
        v_cnts = ur.get("venue_counts") or {}
        if v_cnts:
            v_str = ", ".join(f"{escape(str(k))}={int(v)}" for k, v in sorted(v_cnts.items()))
            lines.append(f"• CEX Symbol Feeds: {v_str}")
    if cstates or hasattr(db, "list_checker_states"):
        try:
            if not cstates and hasattr(db, "list_checker_states"):
                cstates = await db.list_checker_states()
            ann = next((c for c in cstates if c.get("checker_name") == "announcements"), None)
            if ann:
                ann_status = "err" if ann.get("consecutive_failures") else "ok"
                lines.append(
                    f"• Announcement Pipeline: <b>{ann_status}</b> (last ok: {_fmt_ts(ann.get('last_success_at'))})"
                )
        except Exception:  # noqa: BLE001
            pass

    lines.extend(["", "<b>CoinGecko Key Slots (secret-free):</b>"])
    for sl in snap["coingecko_slots"]:
        cfg_txt = "yes" if sl["configured"] else "no"
        warn_txt = f" ⚠️ {sl['warning']}" if sl.get("warning") else ""
        ok_txt = _fmt_ts(sl.get("last_success_at"))
        lines.append(
            f"• Slot {sl['slot']}: configured={cfg_txt} · status={sl['status']} · "
            f"last_ok={ok_txt} · est_credits={sl['credits_used_estimate']}/10,000{warn_txt}"
        )

    ps = context.bot_data.get("price_service") or getattr(md, "price_service", None)
    if ps is not None and hasattr(ps, "status_summary"):
        try:
            ps_stat = ps.status_summary()
            lines.extend(["", "<b>Token Price Sources (secret-free):</b>"])
            win_src = ps_stat.get("last_success_source_label") or ps_stat.get("last_success_source") or "none"
            lines.append(f"• Latest Winning Source: <b>{escape(str(win_src))}</b>")
            raw_sources = ps_stat.get("sources")
            src_items = list(raw_sources.items()) if isinstance(raw_sources, dict) else [(r.get("name"), r) for r in (raw_sources or [])]
            for src_key, src_row in src_items:
                if not isinstance(src_row, dict):
                    continue
                s_name = escape(str(src_row.get("label") or src_row.get("name") or src_key or "?"))
                s_state = escape(str(src_row.get("status") or "unknown"))
                raw_ok = src_row.get("last_success_at")
                if isinstance(raw_ok, str) and "T" in raw_ok:
                    try:
                        s_ok = _fmt_ts(datetime.fromisoformat(raw_ok))
                    except ValueError:
                        s_ok = escape(raw_ok[:16])
                else:
                    s_ok = _fmt_ts(raw_ok)
                rest_s = int(src_row.get("rest_seconds") or 0)
                rest_txt = f" · rest={rest_s}s" if rest_s > 0 else ""
                err_cls = str(src_row.get("last_error_class") or "").strip()
                err_txt = f" · err={escape(err_cls)}" if err_cls else ""
                lines.append(f"• {s_name}: <b>{s_state}</b> · last_ok={s_ok}{rest_txt}{err_txt}")
        except Exception:  # noqa: BLE001
            pass

    lines.append("")
    lines.append("<b>Alerts Operations (counts only):</b>")
    lines.append(
        f"• Active Users: Price={al_stats.get('price_users', 0)} · Whale={al_stats.get('whale_users', 0)} · Spike={al_stats.get('spike_users', 0)}"
    )
    lines.append(
        f"• Last 24h Deliveries: Sent={al_stats.get('sent_24h', 0)} · Failed/Blocked={al_stats.get('failed_24h', 0)}"
    )
    if engine is not None:
        now_utc = datetime.now(timezone.utc)
        last_runs = [
            dt
            for dt in (
                getattr(engine, "last_price_run_at", None),
                getattr(engine, "last_whale_run_at", None),
                getattr(engine, "last_spike_run_at", None),
            )
            if isinstance(dt, datetime)
        ]
        latest_run = max(last_runs) if last_runs else None
        lag_txt = f"{max(0, int((now_utc - latest_run).total_seconds()))}s" if latest_run else "n/a"
        http_cl = context.bot_data.get("http_client")
        cms_rest_s = (
            float(http_cl.cms_backoff_remaining())
            if http_cl is not None and hasattr(http_cl, "cms_backoff_remaining")
            else 0.0
        )
        cms_txt = f"resting ({int(cms_rest_s)}s)" if cms_rest_s > 0 else "ready"
        lines.append(
            f"• Alerts Checker: last_run={_fmt_ts(latest_run)} · lag={lag_txt} · "
            f"Whale Watched Tokens=<b>{engine.watched_whale_tokens_count}</b>"
        )
        w_ok = _fmt_ts(getattr(engine, "last_whale_success_at", None))
        w_err = getattr(engine, "last_whale_error", None)
        w_fails = int(getattr(engine, "whale_consecutive_failures", 0) or 0)
        lines.append(
            f"• Whale Health: last_ok={w_ok} · fails={w_fails} · err={escape(str(w_err or 'none')[:100])}"
        )
        lines.append(f"• CMS Host Status: <b>{cms_txt}</b>")

    perf_snap = GLOBAL_PERF.summary_for_admin()
    loop_snap = perf_snap.get("event_loop_lag") or {}
    lines.append("")
    lines.append("<b>Performance Telemetry (secret-free):</b>")
    lines.append(
        f"• Cache Hit Rate: <b>{perf_snap['cache_hit_rate_pct']}%</b> "
        f"(hits={perf_snap['cache_hits']}, misses={perf_snap['cache_misses']})"
    )
    surf_stats = perf_snap.get("surface_caches") or {}
    if surf_stats:
        s_txt = ", ".join(
            f"{escape(sk)}={sv['hits']}h/{sv['misses']}m"
            for sk, sv in sorted(surf_stats.items())[:8]
        )
        lines.append(f"• Per-Surface Caches: {s_txt}")
    lines.append(
        f"• Event-Loop Lag: last={loop_snap.get('last_lag_ms', 0)}ms · p95={loop_snap.get('p95_lag_ms', 0)}ms · "
        f"max={loop_snap.get('max_lag_ms', 0)}ms · warns={loop_snap.get('warn_count', 0)}"
    )
    up_1m = perf_snap.get("upstream_calls_1m") or {}
    up_txt = ", ".join(f"{escape(k)}={v}" for k, v in sorted(up_1m.items())) or "0"
    lines.append(f"• Upstream Calls (1m): {up_txt}")
    feats = perf_snap.get("features") or {}
    if feats:
        top_feats = sorted(feats.items(), key=lambda kv: kv[1].get("last_ms", 0), reverse=True)[:5]
        for fk, fv in top_feats:
            lines.append(
                f"  · {escape(fk)}: last={fv['last_ms']:.0f}ms · avg={fv['avg_ms']:.0f}ms · p95={fv['p95_ms']:.0f}ms"
            )
    jobs_perf = perf_snap.get("jobs") or {}
    if jobs_perf:
        for jk, jv in sorted(jobs_perf.items())[:12]:
            w_tag = f" wait={escape(str(jv['wait_reason']))}" if jv.get("wait_reason") else ""
            lines.append(
                f"  · job {escape(str(jv.get('name') or jk))}: {jv['last_duration_ms']:.0f}ms ({escape(str(jv.get('outcome')))}), items={jv.get('last_items', 0)}, skips={jv['overlap_skips']}{w_tag}"
            )

    b_ref = t(lang, "common_refresh")
    b_back = t(lang, "common_back")
    await show_screen(
        update,
        context,
        screen="adm_source_health",
        text="\n".join(lines),
        rows=[[b_ref, b_back]],
        button_map={
            b_ref: {"action": "adm_source_health"},
            b_back: {"action": "adm_home"},
        },
        lang=lang,
    )


async def show_admin_kill_switches(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = int(update.effective_user.id)
    role = await resolve_user_role(context, uid, update=update)
    if role != "owner":
        await show_main_menu(update, context)
        return
    user = await get_cached_user(context, uid)
    lang = normalize_lang((user or {}).get("language") or "en")
    sub_svc = context.bot_data.get("subscription_service")
    cfg = await sub_svc.get_settings(bypass_cache=True) if sub_svc is not None else {}

    lines = ["🔌 <b>Section Kill Switches (Owner Only)</b>", ""]
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    for sec in ("tools", "alerts", "details"):
        killed = bool(cfg.get(f"kill_{sec}", False))
        st_txt = "🔴 DISABLED (maintenance)" if killed else "🟢 ENABLED"
        lines.append(f"• <b>{sec.title()}</b>: {st_txt}")
        btn_lbl = f"{'✅ Enable' if killed else '🔴 Disable'} {sec.title()}"
        rows.append([btn_lbl])
        bmap[btn_lbl] = {"action": "adm_kill_toggle", "section": sec, "killed": not killed}

    b_back = t(lang, "common_back")
    rows.append([b_back])
    bmap[b_back] = {"action": "adm_home"}
    await show_screen(
        update,
        context,
        screen="adm_kill_switches",
        text="\n".join(lines),
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def show_admin_curated_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = int(update.effective_user.id)
    role = await resolve_user_role(context, uid, update=update)
    if role not in ("owner", "admin"):
        await show_main_menu(update, context)
        return
    user = await get_cached_user(context, uid)
    lang = normalize_lang((user or {}).get("language") or "en")
    rows = [
        ["🪂 Airdrops", "📅 Upcoming"],
        ["🧩 Project Notes", "🏦 Backers"],
        ["🔓 Unlocks", t(lang, "common_back")],
    ]
    bmap = {
        "🪂 Airdrops": {"action": "adm_curated_list", "kind": "airdrop"},
        "📅 Upcoming": {"action": "adm_curated_list", "kind": "upcoming"},
        "🧩 Project Notes": {"action": "adm_curated_list", "kind": "project"},
        "🏦 Backers": {"action": "adm_curated_list", "kind": "backers"},
        "🔓 Unlocks": {"action": "adm_curated_list", "kind": "unlocks"},
        t(lang, "common_back"): {"action": "adm_home"},
    }
    await show_screen(
        update,
        context,
        screen="adm_curated_menu",
        text="🗂️ <b>Curated Details Manager</b>\nChoose a category to manage (publishing requires an https:// source URL):",
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def show_admin_curated_list(
    update: Update, context: ContextTypes.DEFAULT_TYPE, kind: str, *, prefix_note: str | None = None
) -> None:
    uid = int(update.effective_user.id)
    role = await resolve_user_role(context, uid, update=update)
    if role not in ("owner", "admin"):
        await show_main_menu(update, context)
        return
    db = context.bot_data["db"]
    user = await get_cached_user(context, uid)
    lang = normalize_lang((user or {}).get("language") or "en")
    entries = await db.list_curated_details(kind=kind, published_only=False, limit=25)
    now_dt = datetime.now(timezone.utc)

    lines = [f"🗂️ <b>Curated: {escape(kind.title())}</b> ({len(entries)})", ""]
    rows: list[list[str]] = []
    bmap: dict[str, dict[str, Any]] = {}
    items: list[tuple[str, str]] = []
    for c in entries[:12]:
        pub_s = "✅ Published" if c.get("published") else "📝 Draft"
        stale_flag = ""
        if kind == "upcoming" and isinstance(c.get("starts_at"), datetime) and ensure_utc(c["starts_at"]) <= now_dt:
            stale_flag = " ⚠️ STALE"
        elif kind == "unlocks":
            fut = _select_future_unlocks(list((c.get("body_json") or {}).get("unlocks") or []), now_dt)
            if not fut:
                stale_flag = " ⚠️ NO FUTURE UNLOCK"
        lines.append(f"• <b>{escape(c['symbol'])}</b> — {pub_s}{stale_flag}")
        items.append((f"{'✅' if c.get('published') else '📝'} {c['symbol']}", str(c["id"])))

    for lbl, cid in make_unique_button_labels(items):
        rows.append([lbl])
        bmap[lbl] = {"action": "adm_curated_item", "curated_id": cid, "kind": kind}

    b_add = "➕ Add Curated Entry"
    b_back = t(lang, "common_back")
    rows.append([b_add, b_back])
    bmap[b_add] = {"action": "adm_curated_add_start", "kind": kind}
    bmap[b_back] = {"action": "adm_curated_menu"}

    txt = "\n".join(lines)
    if prefix_note:
        txt = f"{prefix_note}\n\n{txt}"
    await show_screen(
        update,
        context,
        screen="adm_curated_list",
        text=txt,
        rows=rows,
        button_map=bmap,
        lang=lang,
    )


async def publish_curated_detail_checked(
    db: Any, curated_id: str, *, actor_id: int, publish: bool, cache: Any | None = None
) -> tuple[bool, str]:
    """Publish/unpublish curated entry; enforces https:// source_url before publishing (Section 7.13 & 21)."""
    row = await db.get_curated_detail(curated_id)
    if not row:
        return False, "Entry not found."
    if publish:
        src = str(row.get("source_url") or "").strip()
        if not src.startswith("https://") or len(src) < 12 or " " in src:
            return False, "❌ Publishing refused: a valid https:// source URL is required."
    await db.update_curated_detail(curated_id, published=publish, updated_by=int(actor_id))
    if cache is not None and hasattr(cache, "invalidate_curated"):
        cache.invalidate_curated()
    for c_ref in list(getattr(db, "_curated_caches", ()) or ()):
        if hasattr(c_ref, "invalidate_curated"):
            c_ref.invalidate_curated()
    if hasattr(db, "log_audit"):
        await db.log_audit(
            int(actor_id),
            "curated_detail_publish" if publish else "curated_detail_unpublish",
            None,
            {"curated_id": str(curated_id), "kind": row["kind"], "symbol": row["symbol"], "published": publish},
        )
    return True, ("✅ Published." if publish else "📝 Unpublished.")


async def handle_admin_tad_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict[str, Any],
    action_obj: dict[str, Any],
) -> bool:
    """Handle v2.1.0 Admin Panel actions. Returns True if handled."""
    act = str(action_obj.get("action") or "")
    uid = int(update.effective_user.id)
    role = await resolve_user_role(context, uid, update=update)
    if role not in ("owner", "admin"):
        await show_main_menu(update, context)
        return True
    db = context.bot_data["db"]
    user = await get_cached_user(context, uid)
    lang = normalize_lang((user or {}).get("language") or "en")

    if act == "adm_source_health":
        await show_admin_source_health(update, context)
        return True
    if act == "adm_kill_switches":
        await show_admin_kill_switches(update, context)
        return True
    if act == "adm_kill_toggle":
        if role != "owner":
            await show_main_menu(update, context)
            return True
        sub_svc = context.bot_data.get("subscription_service")
        if sub_svc is not None:
            await sub_svc.set_section_killed(
                str(action_obj["section"]),
                bool(action_obj["killed"]),
                actor_id=uid,
                actor_role=role,
            )
        await show_admin_kill_switches(update, context)
        return True
    if act == "adm_curated_menu":
        await show_admin_curated_menu(update, context)
        return True
    if act == "adm_curated_list":
        await show_admin_curated_list(update, context, str(action_obj["kind"]))
        return True
    if act == "adm_curated_item":
        cid = str(action_obj["curated_id"])
        kind = str(action_obj["kind"])
        row = await db.get_curated_detail(cid)
        if not row:
            await show_admin_curated_list(update, context, kind)
            return True
        pub = bool(row.get("published"))
        b_pub = "📝 Unpublish" if pub else "✅ Publish"
        b_back = t(lang, "common_back")
        txt = (
            f"🗂️ <b>{escape(row['symbol'])}</b> ({escape(kind)})\n"
            f"Status: {'Published' if pub else 'Draft'}\n"
            f"Source: {escape(str(row.get('source_url') or 'missing'))}"
        )
        await show_screen(
            update,
            context,
            screen="adm_curated_item",
            text=txt,
            rows=[[b_pub, b_back]],
            button_map={
                b_pub: {"action": "adm_curated_toggle_pub", "curated_id": cid, "kind": kind, "publish": not pub},
                b_back: {"action": "adm_curated_list", "kind": kind},
            },
            lang=lang,
        )
        return True
    if act == "adm_curated_toggle_pub":
        ok, note = await publish_curated_detail_checked(
            db, str(action_obj["curated_id"]), actor_id=uid, publish=bool(action_obj["publish"])
        )
        cache_c = context.bot_data.get("cache")
        if cache_c is not None and hasattr(cache_c, "invalidate_curated"):
            cache_c.invalidate_curated()
        await show_admin_curated_list(update, context, str(action_obj["kind"]), prefix_note=note)
        return True
    if act == "adm_curated_add_start":
        kind = str(action_obj["kind"])
        b_cancel = t(lang, "common_cancel")
        await show_screen(
            update,
            context,
            screen="adm_curated_add_input",
            text=(
                f"➕ <b>Add Curated {escape(kind.title())}</b>\n"
                "Send lines in format:\n"
                "<code>symbol: STRN\nname: StarNet\nsource: https://www.binance.com/...\n"
                "note: Round or details text</code>"
            ),
            rows=[[b_cancel]],
            button_map={b_cancel: {"action": "adm_curated_list", "kind": kind}},
            lang=lang,
            state_json={"kind": kind},
            ttl_seconds=600,
        )
        return True
    return False


async def handle_admin_curated_text_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session: dict[str, Any]
) -> None:
    uid = int(update.effective_user.id)
    role = await resolve_user_role(context, uid, update=update)
    if role not in ("owner", "admin"):
        await show_main_menu(update, context)
        return
    db = context.bot_data["db"]
    kind = str((session.get("state_json") or {}).get("kind") or "backers")
    raw = (update.effective_message.text or "").strip()
    kv: dict[str, str] = {}
    for line in raw.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kv[k.strip().lower()] = v.strip()
    sym = kv.get("symbol", "").upper()
    if not sym:
        await show_admin_curated_list(update, context, kind, prefix_note="❌ Missing required `symbol:` field.")
        return
    src = kv.get("source") or kv.get("source_url") or ""
    md = context.bot_data.get("market_data")
    reg_id_match: str | None = None
    cg_id_match: str | None = None
    ca_match: str | None = None
    ch_match: str | None = None
    match_hint = ""
    if md is not None and hasattr(md, "search_tokens_unified"):
        try:
            outcome = await md.search_tokens_unified(sym, feature=f"details_{kind}")
            if outcome.kind == "exact_list" and outcome.matches:
                top_m = outcome.matches[0]
                reg_id_match = str(top_m.get("registry_id") or "") or None
                cg_id_match = str(top_m.get("coingecko_id") or "") or None
                ca_match = str(top_m.get("contract_address") or "") or None
                ch_match = str(top_m.get("chain_id") or "") or None
            elif outcome.kind == "suggestions" and outcome.matches:
                sug_txt = ", ".join(str(m.get("symbol") or "").upper() for m in outcome.matches[:3])
                match_hint = f"\n⚠️ `{sym}` not exact in world catalog; did you mean: {sug_txt}?"
            elif outcome.kind == "no_match":
                match_hint = f"\nℹ️ `{sym}` not found in world catalog yet (kept as draft)."
        except Exception:  # noqa: BLE001
            pass
    created = await db.create_curated_detail(
        kind=kind,
        symbol=sym,
        token_name=kv.get("name") or sym,
        title_bn=kv.get("title_bn") or sym,
        title_en=kv.get("title_en") or sym,
        body_json={"note": kv.get("note", "")},
        source_url=src or None,
        published=False,
        created_by=uid,
        registry_id=reg_id_match,
        coingecko_id=cg_id_match,
        contract_address=ca_match,
        chain_id=ch_match,
    )
    if hasattr(db, "log_audit"):
        await db.log_audit(uid, "curated_detail_create", None, {"curated_id": created["id"], "kind": kind, "symbol": sym})
    cache_c = context.bot_data.get("cache")
    if cache_c is not None and hasattr(cache_c, "invalidate_curated"):
        cache_c.invalidate_curated()
    await show_admin_curated_list(
        update,
        context,
        kind,
        prefix_note=f"📝 Saved draft for {sym}. Open it to publish (requires https:// source URL).{match_hint}",
    )
