"""In-process async TTL cache for single-worker deployment with strict invalidation (§2)."""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from collections import OrderedDict

_IMMUTABLE_TYPES = (str, int, float, bool, bytes, Decimal, date, datetime, UUID, frozenset)


def _fast_clone(value: Any) -> Any:
    """Fast mutation-safe clone for cache entries (avoids copy.deepcopy overhead).

    Copies mutable containers (`dict`, `list`, `tuple`, `set`) structurally while
    reusing immutable primitives (`str`, `int`, `float`, `bool`, `None`, `Decimal`,
    `datetime`, `UUID`, `bytes`) directly. Falls back to `copy.deepcopy` only for
    unusual custom mutable objects.
    """
    if value is None or isinstance(value, _IMMUTABLE_TYPES):
        return value
    t = type(value)
    if t is dict:
        return {k: _fast_clone(v) for k, v in value.items()}
    if t is list:
        return [_fast_clone(v) for v in value]
    if t is tuple:
        return tuple(_fast_clone(v) for v in value)
    if t is set:
        return {_fast_clone(v) for v in value}
    return copy.deepcopy(value)

# Chosen TTLs (seconds) — balanced for instant UX without serving stale data:
TTL_CATEGORIES = 3600.0      # Category & subcategory tree rarely changes; invalidated on change
TTL_EVENT_LIST = 45.0        # Subcategory event lists (BN & EN separate); invalidated on any mutation
TTL_EVENT_DETAIL = 45.0      # Rendered event detail (BN & EN separate); invalidated on mutation/LB/on-chain
TTL_USER_PREFS = 300.0       # User language + notifications_on (5 min); updated immediately on change
TTL_LEADERBOARD = 60.0       # Latest leaderboard snapshot per event; invalidated immediately on change
TTL_ONCHAIN_STATS = 45.0     # Latest on-chain participant count per vault; invalidated on new scan
TTL_ALERT_SETTINGS = 120.0   # Per-user alert master switches; invalidated on toggle
TTL_USER_ALERTS = 120.0      # Per-user alerts list (price/whale/spike); invalidated on any mutation/fire
TTL_CURATED_DETAILS = 120.0  # Curated details list/detail (30s negative empty state); invalidated on admin edit
TTL_MENU_LAYOUTS = 300.0     # Role+lang menu keyboard layouts; invalidated on category/feature flip
TTL_ADMIN_STATS = 10.0       # Brief admin overview counts cache (error logs & audit never cached)
TTL_ADMIN_ROLES = 60.0       # Admin role cache (epoch-checked + immediately invalidated on admin change)

# NOTE: Admin role cache keys include db._admin_cache_epoch and are evicted immediately on mutation.


@dataclass
class _Entry:
    value: Any
    expires_at: float


class _NamespaceCache:
    """Bounded TTL map for a single cache namespace."""

    def __init__(self, default_ttl: float, max_size: int = 1024) -> None:
        self.default_ttl = default_ttl
        self.max_size = max(1, int(max_size))
        self._data: OrderedDict[Any, _Entry] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: Any) -> tuple[bool, Any]:
        entry = self._data.get(key)
        if entry is None:
            self.misses += 1
            return False, None
        if time.monotonic() >= entry.expires_at:
            del self._data[key]
            self.misses += 1
            return False, None
        self._data.move_to_end(key)
        self.hits += 1
        return True, _fast_clone(entry.value)

    def set(self, key: Any, value: Any, ttl: float | None = None) -> None:
        eff_ttl = self.default_ttl if ttl is None else ttl
        if eff_ttl <= 0:
            self._data.pop(key, None)
            return
        now = time.monotonic()
        if key in self._data:
            self._data[key] = _Entry(value=_fast_clone(value), expires_at=now + eff_ttl)
            self._data.move_to_end(key)
            return
        if len(self._data) >= self.max_size:
            # Opportunistically prune expired entries at the front, then evict LRU in O(1)
            checked = 0
            while self._data and len(self._data) >= self.max_size and checked < 8:
                first_k = next(iter(self._data))
                if now >= self._data[first_k].expires_at:
                    self._data.popitem(last=False)
                else:
                    break
                checked += 1
            while len(self._data) >= self.max_size:
                self._data.popitem(last=False)
        self._data[key] = _Entry(value=_fast_clone(value), expires_at=now + eff_ttl)

    def delete(self, key: Any) -> None:
        self._data.pop(key, None)

    def delete_matching(self, predicate: Any) -> None:
        to_del = [k for k in self._data if predicate(k)]
        for k in to_del:
            del self._data[k]

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


class BotCache:
    """Centralized single-worker cache with per-language keys and immediate invalidation."""

    def __init__(
        self,
        *,
        ttl_categories: float = TTL_CATEGORIES,
        ttl_event_list: float = TTL_EVENT_LIST,
        ttl_event_detail: float = TTL_EVENT_DETAIL,
        ttl_user_prefs: float = TTL_USER_PREFS,
        ttl_leaderboard: float = TTL_LEADERBOARD,
        ttl_onchain: float = TTL_ONCHAIN_STATS,
    ) -> None:
        self.categories = _NamespaceCache(ttl_categories, max_size=64)
        self.subcategories = _NamespaceCache(ttl_categories, max_size=128)
        self.event_lists = _NamespaceCache(ttl_event_list, max_size=256)
        self.event_details = _NamespaceCache(ttl_event_detail, max_size=1024)
        self.users = _NamespaceCache(ttl_user_prefs, max_size=5000)
        self.leaderboards = _NamespaceCache(ttl_leaderboard, max_size=256)
        self.onchain = _NamespaceCache(ttl_onchain, max_size=256)
        self.sessions = _NamespaceCache(120.0, max_size=5000)
        self.calc_home_lists = _NamespaceCache(ttl_event_list, max_size=32)
        self.user_alert_settings = _NamespaceCache(TTL_ALERT_SETTINGS, max_size=5000)
        self.user_alerts = _NamespaceCache(TTL_USER_ALERTS, max_size=5000)
        self.curated_details = _NamespaceCache(TTL_CURATED_DETAILS, max_size=256)
        self.menu_layouts = _NamespaceCache(TTL_MENU_LAYOUTS, max_size=64)
        self.rendered_screens = _NamespaceCache(60.0, max_size=512)
        self.admin_stats = _NamespaceCache(TTL_ADMIN_STATS, max_size=16)
        self.admins = _NamespaceCache(TTL_ADMIN_ROLES, max_size=512)
        self._admin_snapshot: dict[int, str] | None = None
        self._admin_snapshot_epoch: int = -1
        self._admin_snapshot_expires_at: float = 0.0

    # ---- Category & Subcategory helpers ----
    def get_categories(self) -> tuple[bool, list[dict[str, Any]] | None]:
        return self.categories.get("all")

    def set_categories(self, rows: list[dict[str, Any]]) -> None:
        self.categories.set("all", rows)

    def get_subcategories(self, category_id: int) -> tuple[bool, list[dict[str, Any]] | None]:
        return self.subcategories.get(int(category_id))

    def set_subcategories(self, category_id: int, rows: list[dict[str, Any]]) -> None:
        self.subcategories.set(int(category_id), rows)

    def invalidate_categories(self) -> None:
        self.categories.clear()
        self.subcategories.clear()
        self.rendered_screens.clear()

    def invalidate_category_visibility(self) -> None:
        """Immediately evict categories + all public-facing lists/details/menus/calculator caches on toggle."""
        self.categories.clear()
        self.subcategories.clear()
        self.event_lists.clear()
        self.event_details.clear()
        self.calc_home_lists.clear()
        self.menu_layouts.clear()
        self.rendered_screens.clear()
        self.admin_stats.clear()

    # ---- Event list & rendered detail (strictly separate keys for BN and EN) ----
    def get_event_list(self, subcategory_id: int, lang: str) -> tuple[bool, Any]:
        return self.event_lists.get((int(subcategory_id), lang))

    def set_event_list(self, subcategory_id: int, lang: str, items: Any) -> None:
        self.event_lists.set((int(subcategory_id), lang), items)

    def get_rendered_detail(self, event_id: str, lang: str) -> tuple[bool, dict[str, Any] | None]:
        return self.event_details.get((str(event_id), lang))

    def set_rendered_detail(self, event_id: str, lang: str, payload: dict[str, Any]) -> None:
        self.event_details.set((str(event_id), lang), payload)

    def get_calc_home_list(self, lang: str) -> tuple[bool, Any]:
        return self.calc_home_lists.get(lang)

    def set_calc_home_list(self, lang: str, items: Any) -> None:
        self.calc_home_lists.set(lang, items)

    def invalidate_event(self, event_id: str, subcategory_id: int | None = None) -> None:
        """Immediately evict BN + EN detail, leaderboard, on-chain, calc home list, and event lists."""
        ev_str = str(event_id)
        self.event_details.delete((ev_str, "en"))
        self.event_details.delete((ev_str, "bn"))
        self.leaderboards.delete(ev_str)
        self.onchain.delete(ev_str)
        self.calc_home_lists.clear()
        self.rendered_screens.clear()
        self.admin_stats.clear()
        if subcategory_id is not None:
            self.event_lists.delete((int(subcategory_id), "en"))
            self.event_lists.delete((int(subcategory_id), "bn"))
        else:
            # Conservative: clear all subcategory lists so no stale list can ever be shown
            self.event_lists.clear()

    # ---- User preferences (language & notification opt-in ONLY, never admin roles) ----
    def get_user(self, user_id: int) -> tuple[bool, dict[str, Any] | None]:
        return self.users.get(int(user_id))

    def set_user(self, user_id: int, user_row: dict[str, Any]) -> None:
        self.users.set(int(user_id), user_row)

    def invalidate_user(self, user_id: int) -> None:
        self.users.delete(int(user_id))
        self.admins.delete(int(user_id))

    def get_admin_role(self, user_id: int, *, epoch: int = 0) -> tuple[bool, str | None]:
        uid = int(user_id)
        ep = int(epoch)
        hit, val = self.admins.get(uid)
        if hit and isinstance(val, tuple) and len(val) == 2 and int(val[1]) == ep:
            return True, str(val[0])
        if (
            self._admin_snapshot is not None
            and self._admin_snapshot_epoch == ep
            and time.monotonic() < self._admin_snapshot_expires_at
        ):
            return True, self._admin_snapshot.get(uid, "public")
        return False, None

    def set_admin_role(self, user_id: int, role: str, *, epoch: int = 0) -> None:
        self.admins.set(int(user_id), (str(role), int(epoch)))

    def seed_admin_snapshot(
        self, admins: list[dict[str, Any]], *, epoch: int = 0, ttl: float = TTL_ADMIN_ROLES
    ) -> int:
        snap: dict[int, str] = {}
        for adm in admins:
            if not isinstance(adm, dict) or adm.get("user_id") is None:
                continue
            r = str(adm.get("role") or "admin").lower()
            snap[int(adm["user_id"])] = "owner" if r == "owner" else "admin"
        self._admin_snapshot = snap
        self._admin_snapshot_epoch = int(epoch)
        self._admin_snapshot_expires_at = time.monotonic() + float(ttl)
        for uid, role in snap.items():
            self.admins.set(uid, (role, int(epoch)), ttl=ttl)
        return len(snap)

    def invalidate_admins(self) -> None:
        self.admins.clear()
        self._admin_snapshot = None
        self._admin_snapshot_expires_at = 0.0

    # ---- Leaderboard & On-chain ----
    def get_leaderboard(self, event_id: str) -> tuple[bool, dict[str, Any] | None]:
        return self.leaderboards.get(str(event_id))

    def set_leaderboard(self, event_id: str, snapshot: dict[str, Any] | None) -> None:
        self.leaderboards.set(str(event_id), snapshot)

    def get_onchain_stats(self, event_id: str) -> tuple[bool, dict[str, Any] | None]:
        return self.onchain.get(str(event_id))

    def set_onchain_stats(self, event_id: str, stats: dict[str, Any] | None) -> None:
        self.onchain.set(str(event_id), stats)

    # ---- Per-user reply-keyboard sessions (backed by Postgres user_sessions) ----
    def get_session(self, user_id: int) -> tuple[bool, dict[str, Any] | None]:
        return self.sessions.get(int(user_id))

    def set_session(self, user_id: int, session: dict[str, Any]) -> None:
        self.sessions.set(int(user_id), session)

    def invalidate_session(self, user_id: int) -> None:
        self.sessions.delete(int(user_id))

    # ---- Alerts & Settings per-user caches (strictly keyed by user_id) ----
    def get_user_alert_settings(self, user_id: int) -> tuple[bool, dict[str, Any] | None]:
        return self.user_alert_settings.get(int(user_id))

    def set_user_alert_settings(self, user_id: int, row: dict[str, Any]) -> None:
        self.user_alert_settings.set(int(user_id), row)

    def invalidate_alert_settings(self, user_id: int) -> None:
        self.user_alert_settings.delete(int(user_id))

    def get_user_alerts(self, kind: str, user_id: int) -> tuple[bool, list[dict[str, Any]] | None]:
        return self.user_alerts.get((str(kind), int(user_id)))

    def set_user_alerts(self, kind: str, user_id: int, rows: list[dict[str, Any]]) -> None:
        self.user_alerts.set((str(kind), int(user_id)), rows)

    def invalidate_user_alerts(self, user_id: int) -> None:
        uid = int(user_id)
        for k in ("price", "whale", "spike", "unlock"):
            self.user_alerts.delete((k, uid))

    # ---- Curated Details & Role-Separated Menus ----
    def get_curated_list(self, kind: str, registry_id: str | None = None, symbol: str | None = None) -> tuple[bool, list[dict[str, Any]] | None]:
        return self.curated_details.get((str(kind), str(registry_id or ""), str(symbol or "").upper()))

    def set_curated_list(
        self, kind: str, items: list[dict[str, Any]], *, registry_id: str | None = None, symbol: str | None = None
    ) -> None:
        # Negative cache empty states briefly (30s) so newly published entries appear fast
        ttl = TTL_CURATED_DETAILS if items else 30.0
        self.curated_details.set((str(kind), str(registry_id or ""), str(symbol or "").upper()), items, ttl=ttl)

    def invalidate_curated(self) -> None:
        self.curated_details.clear()
        self.rendered_screens.clear()

    def get_rendered_screen(self, key: Any) -> tuple[bool, Any]:
        return self.rendered_screens.get(key)

    def set_rendered_screen(self, key: Any, payload: Any, *, ttl: float | None = None) -> None:
        self.rendered_screens.set(key, payload, ttl=ttl)

    def invalidate_rendered_screens(self) -> None:
        self.rendered_screens.clear()

    def get_menu_layout(self, scope: str, role: str, lang: str) -> tuple[bool, Any]:
        return self.menu_layouts.get((str(scope), str(role), str(lang)))

    def set_menu_layout(self, scope: str, role: str, lang: str, payload: Any) -> None:
        self.menu_layouts.set((str(scope), str(role), str(lang)), payload)

    def invalidate_menus(self) -> None:
        self.menu_layouts.clear()
        self.rendered_screens.clear()

    def stats(self) -> dict[str, dict[str, int]]:
        return {
            name: {
                "hits": ns.hits,
                "misses": ns.misses,
                "entries": len(ns),
            }
            for name, ns in (
                ("categories", self.categories),
                ("subcategories", self.subcategories),
                ("event_lists", self.event_lists),
                ("event_details", self.event_details),
                ("users", self.users),
                ("leaderboards", self.leaderboards),
                ("onchain", self.onchain),
                ("sessions", self.sessions),
                ("calc_home_lists", self.calc_home_lists),
                ("user_alert_settings", self.user_alert_settings),
                ("user_alerts", self.user_alerts),
                ("curated_details", self.curated_details),
                ("menu_layouts", self.menu_layouts),
                ("rendered_screens", self.rendered_screens),
                ("admins", self.admins),
                ("admin_stats", self.admin_stats),
            )
        }
