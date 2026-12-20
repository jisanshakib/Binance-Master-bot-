"""Shared test fixtures: faithful in-memory DB & fake Telegram objects for acceptance tests."""

from __future__ import annotations

import asyncio
import copy
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from telegram.error import BadRequest, Forbidden, RetryAfter

from bot.db import _UNSET

_TEST_UNSET: Any = object()
_NEXT_FAKE_MSG_ID = 1000


def _alloc_fake_msg_id() -> int:
    global _NEXT_FAKE_MSG_ID
    _NEXT_FAKE_MSG_ID += 1
    return _NEXT_FAKE_MSG_ID


class InMemoryStore:
    """Persisted state store simulating Supabase Postgres across worker restarts."""

    def __init__(self) -> None:
        self.users: dict[int, dict[str, Any]] = {}
        self.admins: dict[int, dict[str, Any]] = {}
        self.categories: list[dict[str, Any]] = [
            {
                "id": 1,
                "key": "binance_internal",
                "name_bn": "বাইন্যান্স ইন্টারনাল",
                "name_en": "Binance Internal",
                "sort_order": 1,
                "is_visible": True,
            },
            {
                "id": 2,
                "key": "binance_web3",
                "name_bn": "বাইন্যান্স ওয়েব৩",
                "name_en": "Binance Web3",
                "sort_order": 2,
                "is_visible": True,
            },
            {
                "id": 3,
                "key": "binance_alpha",
                "name_bn": "বাইন্যান্স আলফা",
                "name_en": "Binance Alpha",
                "sort_order": 3,
                "is_visible": True,
            },
        ]
        self.subcategories: list[dict[str, Any]] = [
            {
                "id": 1,
                "category_id": 1,
                "key": "spot_trading_tournament",
                "name_bn": "স্পট ট্রেডিং টুর্নামেন্ট",
                "name_en": "Spot Trading Tournament",
                "sort_order": 1,
            },
            {
                "id": 2,
                "category_id": 2,
                "key": "defi_event",
                "name_bn": "DeFi ইভেন্ট",
                "name_en": "DeFi Event",
                "sort_order": 1,
            },
            {
                "id": 3,
                "category_id": 2,
                "key": "booster_campaign",
                "name_bn": "বুস্টার ক্যাম্পেইন",
                "name_en": "Booster Campaign",
                "sort_order": 2,
            },
            {
                "id": 6,
                "category_id": 2,
                "key": "pre_tge",
                "name_bn": "Pre-TGE",
                "name_en": "Pre-TGE",
                "sort_order": 3,
            },
            {
                "id": 4,
                "category_id": 3,
                "key": "alpha_points_events",
                "name_bn": "আলফা পয়েন্টস ইভেন্ট",
                "name_en": "Alpha Points Events",
                "sort_order": 1,
            },
            {
                "id": 5,
                "category_id": 3,
                "key": "alpha_trading_competition",
                "name_bn": "আলফা ট্রেডিং কম্পিটিশন",
                "name_en": "Alpha Trading Competition",
                "sort_order": 2,
            },
        ]
        self.events: dict[str, dict[str, Any]] = {}
        self.event_details: dict[tuple[str, str], dict[str, Any]] = {}
        self.leaderboard_snapshots: list[dict[str, Any]] = []
        self.defi_vaults: dict[str, dict[str, Any]] = {}
        self.defi_mints: dict[tuple[str, str, int], dict[str, Any]] = {}
        self.notifications_log: list[dict[str, Any]] = []
        self.notification_deliveries: dict[tuple[str, str, str, int], dict[str, Any]] = {}
        self.audit_log: list[dict[str, Any]] = []
        self.checker_state: dict[str, dict[str, Any]] = {}
        self.error_logs: list[dict[str, Any]] = []
        self.user_sessions: dict[int, dict[str, Any]] = {}
        self.rate_penalties: dict[int, dict[str, Any]] = {}
        self.event_retention_tombstones: dict[tuple[str, str], dict[str, Any]] = {}
        self.ended_first_seen_markers: dict[tuple[str, str], dict[str, Any]] = {}
        self.subscriptions: dict[int, dict[str, Any]] = {}
        self.payments: dict[str, dict[str, Any]] = {}
        self.channel_admin_applications: dict[str, dict[str, Any]] = {}
        self.premium_gift_log: list[dict[str, Any]] = []
        self.premium_settings: dict[str, Any] = {
            "monthly_fee_usdt": "",
            "payment_wallet": "",
            "support_usernames": [],
            "min_months": 1,
            "max_months": 12,
            "min_channel_subs": 3000,
        }
        self.feature_flags: dict[str, bool] = {
            "binance_internal": False,
            "binance_web3": False,
            "binance_alpha": False,
            "calculators": False,
            "notifications": False,
            "live_data": False,
            "equal_share_priority": False,
            "bme_advisor": True,
        }
        self.alpha_tokens: dict[str, dict[str, Any]] = {}
        self.market_cache: dict[str, dict[str, Any]] = {}
        self.coingecko_id_map: dict[str, dict[str, Any]] = {}
        self.user_alert_settings: dict[int, dict[str, Any]] = {}
        self.price_alerts: dict[str, dict[str, Any]] = {}
        self.whale_alerts: dict[str, dict[str, Any]] = {}
        self.whale_seen_trades: set[tuple[str, int]] = set()
        self.whale_seen_trade_keys: set[tuple[str, str]] = set()
        self.market_snapshot_cache: dict[str, dict[str, Any]] = {}
        self.spike_alerts: dict[str, dict[str, Any]] = {}
        self.unlock_reminders: dict[str, dict[str, Any]] = {}
        self.alert_deliveries: dict[str, dict[str, Any]] = {}
        self.details_curated: dict[str, dict[str, Any]] = {}
        self.provider_key_health: dict[int, dict[str, Any]] = {}
        self.admin_cache_epoch: int = 0
        self.advisor_settings: dict[str, Any] = {
            "id": 1,
            "advisor_enabled": True,
            "daily_brief_hour_dhaka": 9,
            "free_daily_limit": 3,
            "premium_daily_limit": 50,
            "updated_by": None,
            "updated_at": None,
        }
        self.advisor_profiles: dict[int, dict[str, Any]] = {}
        self.advisor_daily_usage: dict[tuple[int, Any], dict[str, Any]] = {}
        self.advisor_context: dict[int, tuple[datetime, dict[str, Any]]] = {}
        self.advisor_session_messages: list[dict[str, Any]] = []
        self.advisor_pending_actions: dict[str, dict[str, Any]] = {}
        self.advisor_watches: list[dict[str, Any]] = []
        self.advisor_my_events: list[dict[str, Any]] = []
        self.advisor_action_log: list[dict[str, Any]] = []
        self.advisor_trending_counts: dict[tuple[str, str, Any], int] = {}
        self.advisor_recommended_pins: dict[str, dict[str, Any]] = {}


class InMemoryDatabase:
    """Faithful async implementation of bot.db.Database backed by InMemoryStore."""

    def __init__(self, store: InMemoryStore | None = None) -> None:
        self.store = store or InMemoryStore()

    @property
    def _admin_cache_epoch(self) -> int:
        return self.store.admin_cache_epoch

    async def upsert_user(
        self,
        user_id: int,
        username: str | None,
        *,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> dict[str, Any]:
        clean = username.lstrip("@") if username else None
        clean_fn = (first_name or "").strip() or None
        clean_ln = (last_name or "").strip() or None
        now = datetime.now(timezone.utc)
        if user_id not in self.store.users:
            self.store.users[user_id] = {
                "id": user_id,
                "username": clean,
                "first_name": clean_fn,
                "last_name": clean_ln,
                "language": None,
                "notifications_on": True,
                "sub_binance_internal": True,
                "sub_binance_web3": True,
                "sub_binance_alpha": True,
                "sub_alpha_claim": True,
                "is_blocked": False,
                "created_at": now,
                "last_seen_at": now,
            }
        else:
            u = self.store.users[user_id]
            if clean:
                u["username"] = clean
            if clean_fn is not None:
                u["first_name"] = clean_fn
            if clean_ln is not None:
                u["last_name"] = clean_ln
            u["last_seen_at"] = now
            u["is_blocked"] = False
        return copy.deepcopy(self.store.users[user_id])

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        u = self.store.users.get(user_id)
        return copy.deepcopy(u) if u else None

    async def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        clean = username.lstrip("@").strip().lower()
        for u in self.store.users.values():
            if (u.get("username") or "").lower() == clean:
                return copy.deepcopy(u)
        return None

    async def set_user_language(self, user_id: int, language: str) -> dict[str, Any]:
        if user_id not in self.store.users:
            await self.upsert_user(user_id, None)
        self.store.users[user_id]["language"] = language
        return copy.deepcopy(self.store.users[user_id])

    async def set_user_notifications(self, user_id: int, enabled: bool) -> dict[str, Any]:
        u = self.store.users[user_id]
        u["notifications_on"] = enabled
        if enabled:
            u["is_blocked"] = False
        return copy.deepcopy(u)

    async def mark_user_blocked(self, user_id: int) -> None:
        if user_id in self.store.users:
            self.store.users[user_id]["is_blocked"] = True
            self.store.users[user_id]["notifications_on"] = False

    _SUB_COLS: dict[str, str] = {
        "binance_internal": "sub_binance_internal",
        "binance_web3": "sub_binance_web3",
        "binance_alpha": "sub_binance_alpha",
    }

    async def set_user_category_subscription(
        self, user_id: int, category_key: str, enabled: bool
    ) -> dict[str, Any]:
        col = self._SUB_COLS.get(str(category_key or "").strip().lower())
        if not col:
            raise ValueError(f"Unsupported category_key: {category_key}")
        if user_id not in self.store.users:
            await self.upsert_user(user_id, None)
        self.store.users[user_id][col] = bool(enabled)
        return copy.deepcopy(self.store.users[user_id])

    async def set_user_alpha_claim_subscription(
        self, user_id: int, enabled: bool
    ) -> dict[str, Any]:
        if user_id not in self.store.users:
            await self.upsert_user(user_id, None)
        self.store.users[user_id]["sub_alpha_claim"] = bool(enabled)
        return copy.deepcopy(self.store.users[user_id])

    async def get_notifiable_users(
        self,
        category_key: str | None = None,
        *,
        is_alpha_claim: bool = False,
    ) -> list[dict[str, Any]]:
        col = (
            self._SUB_COLS.get(str(category_key).strip().lower())
            if (category_key and not is_alpha_claim)
            else None
        )
        out = []
        for u in sorted(self.store.users.values(), key=lambda x: x["id"]):
            if not u["notifications_on"] or u["is_blocked"]:
                continue
            if is_alpha_claim:
                if not u.get("sub_alpha_claim", True):
                    continue
            elif col and not u.get(col, True):
                continue
            out.append(
                {
                    "id": u["id"],
                    "username": u.get("username"),
                    "language": u.get("language") or "en",
                }
            )
        return out

    async def get_user_stats(self) -> dict[str, int]:
        us = list(self.store.users.values())
        return {
            "total_users": len(us),
            "notif_on_users": sum(1 for u in us if u["notifications_on"] and not u["is_blocked"]),
            "blocked_users": sum(1 for u in us if u["is_blocked"]),
        }

    # Admins
    async def ensure_owner(self, owner_id: int) -> None:
        self.store.admins[owner_id] = {
            "user_id": owner_id,
            "username": self.store.users.get(owner_id, {}).get("username"),
            "role": "owner",
            "appointed_by": owner_id,
            "appointed_at": datetime.now(timezone.utc),
        }
        self.store.admin_cache_epoch += 1

    async def get_admin(self, user_id: int) -> dict[str, Any] | None:
        a = self.store.admins.get(user_id)
        return copy.deepcopy(a) if a else None

    async def is_admin(self, user_id: int) -> bool:
        return user_id in self.store.admins

    async def is_owner(self, user_id: int) -> bool:
        a = self.store.admins.get(user_id)
        return a is not None and a["role"] == "owner"

    async def list_admins(self) -> list[dict[str, Any]]:
        return sorted(
            [copy.deepcopy(a) for a in self.store.admins.values()],
            key=lambda x: (0 if x["role"] == "owner" else 1, x["user_id"]),
        )

    async def add_admin(
        self, actor_id: int, target_user_id: int, username: str | None
    ) -> dict[str, Any]:
        if not await self.is_owner(actor_id):
            raise PermissionError("Only the owner can do that.")
        prev = self.store.admins.get(target_user_id)
        clean_u = username.lstrip("@") if username else None
        row = {
            "user_id": target_user_id,
            "username": clean_u if clean_u is not None else (prev.get("username") if prev else None),
            "role": prev["role"] if (prev and prev.get("role") == "owner") else "admin",
            "appointed_by": actor_id,
            "appointed_at": datetime.now(timezone.utc),
        }
        self.store.admins[target_user_id] = row
        self.store.admin_cache_epoch += 1
        return copy.deepcopy(row)

    async def remove_admin(self, actor_id: int, target_user_id: int) -> bool:
        if not await self.is_owner(actor_id):
            raise PermissionError("Only the owner can do that.")
        target = self.store.admins.get(target_user_id)
        if not target:
            return False
        if target["role"] == "owner":
            raise PermissionError("Cannot remove the owner.")
        del self.store.admins[target_user_id]
        self.store.admin_cache_epoch += 1
        return True

    # Categories & Subcategories
    async def list_categories(self) -> list[dict[str, Any]]:
        return copy.deepcopy(sorted(self.store.categories, key=lambda c: c["sort_order"]))

    async def get_category(self, category_id: int) -> dict[str, Any] | None:
        for c in self.store.categories:
            if c["id"] == category_id:
                return copy.deepcopy(c)
        return None

    async def get_category_by_key(self, key: str) -> dict[str, Any] | None:
        for c in self.store.categories:
            if c["key"] == key:
                return copy.deepcopy(c)
        return None

    async def set_category_visibility(
        self, category_id: int, is_visible: bool
    ) -> dict[str, Any] | None:
        for c in self.store.categories:
            if c["id"] == int(category_id):
                c["is_visible"] = bool(is_visible)
                return copy.deepcopy(c)
        return None

    async def list_subcategories(self, category_id: int) -> list[dict[str, Any]]:
        return copy.deepcopy(
            sorted(
                [s for s in self.store.subcategories if s["category_id"] == category_id],
                key=lambda s: s["sort_order"],
            )
        )

    async def get_subcategory(self, subcategory_id: int) -> dict[str, Any] | None:
        for s in self.store.subcategories:
            if s["id"] == subcategory_id:
                cat = await self.get_category(s["category_id"])
                out = copy.deepcopy(s)
                if cat:
                    out["category_key"] = cat["key"]
                    out["category_name_bn"] = cat["name_bn"]
                    out["category_name_en"] = cat["name_en"]
                    out["category_is_visible"] = bool(cat.get("is_visible", True))
                return out
        return None

    async def get_subcategory_by_key(self, key: str) -> dict[str, Any] | None:
        for s in self.store.subcategories:
            if s["key"] == key:
                return await self.get_subcategory(s["id"])
        return None

    # Events & Details
    async def get_event(self, event_id: str) -> dict[str, Any] | None:
        ev = self.store.events.get(str(event_id))
        return copy.deepcopy(ev) if ev else None

    async def get_event_by_source(
        self, source: str, source_event_id: str
    ) -> dict[str, Any] | None:
        for ev in self.store.events.values():
            if ev["source"] == source and ev["source_event_id"] == source_event_id:
                return copy.deepcopy(ev)
        return None

    async def get_event_by_official_url(
        self, official_url: str
    ) -> dict[str, Any] | None:
        clean = official_url.strip().rstrip("/")
        for ev in self.store.events.values():
            if (ev.get("official_url") or "").strip().rstrip("/") == clean:
                return copy.deepcopy(ev)
        return None

    async def get_event_detail(
        self, event_id: str, language: str
    ) -> dict[str, Any] | None:
        det = self.store.event_details.get((str(event_id), language))
        return copy.deepcopy(det) if det else None

    async def get_event_with_detail(
        self, event_id: str, language: str
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        ev = await self.get_event(event_id)
        if not ev:
            return None
        det = await self.get_event_detail(event_id, language) or await self.get_event_detail(
            event_id, "en" if language == "bn" else "bn"
        )
        if not det:
            return None
        sub = await self.get_subcategory(ev["subcategory_id"])
        if sub:
            ev["category_id"] = sub["category_id"]
            ev["category_key"] = sub.get("category_key")
            ev["category_is_visible"] = bool(sub.get("category_is_visible", True))
        else:
            ev["category_is_visible"] = True
        return ev, det

    async def list_visible_events_for_subcategory(
        self, subcategory_id: int, language: str, now_utc: datetime | None = None
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        from bot.config import EVENT_RETENTION_DAYS

        now_dt = now_utc or datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(days=EVENT_RETENTION_DAYS)
        sub = await self.get_subcategory(subcategory_id)
        if sub is not None and not sub.get("category_is_visible", True):
            return []
        matched = []
        for ev in self.store.events.values():
            if ev["subcategory_id"] != subcategory_id:
                continue
            if ev["is_hidden"] or ev["needs_review"]:
                continue
            if ev["status"] not in ("running", "upcoming", "ended"):
                continue
            if ev["status"] == "ended" and ev["end_at"] < cutoff:
                continue
            det = await self.get_event_detail(ev["id"], language) or await self.get_event_detail(
                ev["id"], "en"
            )
            if det:
                matched.append((copy.deepcopy(ev), det))

        def _sort_key(pair: tuple[dict[str, Any], dict[str, Any]]) -> Any:
            ev = pair[0]
            st = ev["status"]
            if st == "running":
                return (0, ev["end_at"].timestamp())
            if st == "upcoming":
                return (1, ev["start_at"].timestamp())
            return (2, -ev["end_at"].timestamp())

        matched.sort(key=_sort_key)
        return matched

    async def list_events_for_admin(
        self, status_filter: str = "running", language: str = "en"
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        out = []
        for ev in self.store.events.values():
            ok = False
            if status_filter == "running":
                ok = ev["status"] == "running" and not ev["is_hidden"] and not ev["needs_review"]
            elif status_filter == "upcoming":
                ok = ev["status"] == "upcoming" and not ev["is_hidden"] and not ev["needs_review"]
            elif status_filter == "ended":
                ok = ev["status"] == "ended" and not ev["is_hidden"]
            elif status_filter == "hidden":
                ok = (ev["is_hidden"] or ev["status"] == "hidden") and ev["status"] != "deleted"
            elif status_filter == "deleted":
                ok = ev["status"] == "deleted"
            elif status_filter == "review":
                ok = ev["needs_review"] and ev["status"] != "deleted" and not ev["is_hidden"]
            if ok:
                det = await self.get_event_detail(ev["id"], language) or await self.get_event_detail(
                    ev["id"], "en"
                )
                if det:
                    out.append((copy.deepcopy(ev), det))
        return out

    async def count_events_by_state(self) -> dict[str, int]:
        evs = list(self.store.events.values())
        return {
            "running_events": sum(
                1 for e in evs if e["status"] == "running" and not e["is_hidden"] and not e["needs_review"]
            ),
            "review_events": sum(
                1 for e in evs if e["needs_review"] and e["status"] != "deleted" and not e["is_hidden"]
            ),
        }

    async def count_pending_review_by_sector(self) -> dict[str, int]:
        from bot.services.events import REVIEW_SECTOR_SPECS, classify_review_sector

        counts = {key: 0 for key, _, _, _ in REVIEW_SECTOR_SPECS}
        sub_by_id = {s["id"]: s for s in self.store.subcategories}
        cat_by_id = {c["id"]: c for c in self.store.categories}
        for ev in self.store.events.values():
            if not ev.get("needs_review") or ev.get("status") == "deleted" or ev.get("is_hidden"):
                continue
            sub = sub_by_id.get(ev.get("subcategory_id")) or {}
            cat = cat_by_id.get(sub.get("category_id")) or {}
            det_en = await self.get_event_detail(ev["id"], "en")
            sec = classify_review_sector(
                ev,
                category_key=cat.get("key"),
                subcategory_key=sub.get("key"),
                detail=det_en,
            )
            counts[sec] = counts.get(sec, 0) + 1
        return counts

    async def list_pending_review_events_by_sector(
        self, sector_key: str, language: str = "en"
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        from bot.services.events import classify_review_sector

        if sector_key in ("binance_internal", "binance_alpha", "binance_web3"):
            return await self.list_pending_review_events_by_category(sector_key, language=language)

        sub_by_id = {s["id"]: s for s in self.store.subcategories}
        cat_by_id = {c["id"]: c for c in self.store.categories}
        matched: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for ev in self.store.events.values():
            if not ev.get("needs_review") or ev.get("status") == "deleted" or ev.get("is_hidden"):
                continue
            sub = sub_by_id.get(ev.get("subcategory_id")) or {}
            cat = cat_by_id.get(sub.get("category_id")) or {}
            det_en = await self.get_event_detail(ev["id"], "en")
            sec = classify_review_sector(
                ev,
                category_key=cat.get("key"),
                subcategory_key=sub.get("key"),
                detail=det_en,
            )
            if sec != sector_key:
                continue
            det = await self.get_event_detail(ev["id"], language) or det_en
            if det:
                ev_copy = copy.deepcopy(ev)
                ev_copy["category_key"] = cat.get("key") or ""
                ev_copy["category_name_bn"] = cat.get("name_bn") or ""
                ev_copy["category_name_en"] = cat.get("name_en") or ""
                ev_copy["review_sector"] = sec
                matched.append((ev_copy, det))
        matched.sort(
            key=lambda p: (
                p[0].get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
                str(p[0].get("id") or ""),
            ),
            reverse=True,
        )
        return matched

    async def count_pending_review_by_category(self) -> dict[str, int]:
        counts = {c["key"]: 0 for c in sorted(self.store.categories, key=lambda x: x["sort_order"])}
        sub_to_cat = {s["id"]: s["category_id"] for s in self.store.subcategories}
        cat_id_to_key = {c["id"]: c["key"] for c in self.store.categories}
        for ev in self.store.events.values():
            if not ev.get("needs_review") or ev.get("status") == "deleted" or ev.get("is_hidden"):
                continue
            cid = sub_to_cat.get(ev.get("subcategory_id"))
            ckey = cat_id_to_key.get(cid)
            if ckey in counts:
                counts[ckey] += 1
        return counts

    async def list_pending_review_events_by_category(
        self, category_key: str, language: str = "en"
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        cat = await self.get_category_by_key(category_key)
        if not cat:
            return []
        sub_ids = {s["id"] for s in self.store.subcategories if s["category_id"] == cat["id"]}
        matched: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for ev in self.store.events.values():
            if ev.get("subcategory_id") not in sub_ids:
                continue
            if not ev.get("needs_review") or ev.get("status") == "deleted" or ev.get("is_hidden"):
                continue
            det = await self.get_event_detail(ev["id"], language) or await self.get_event_detail(ev["id"], "en")
            if det:
                ev_copy = copy.deepcopy(ev)
                ev_copy["category_key"] = cat["key"]
                ev_copy["category_name_bn"] = cat["name_bn"]
                ev_copy["category_name_en"] = cat["name_en"]
                matched.append((ev_copy, det))
        matched.sort(
            key=lambda p: (
                p[0].get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
                str(p[0].get("id") or ""),
            ),
            reverse=True,
        )
        return matched

    async def list_active_events_by_type(self, event_type: str) -> list[dict[str, Any]]:
        return [
            copy.deepcopy(e)
            for e in self.store.events.values()
            if e["event_type"] == event_type
            and e["status"] in ("running", "upcoming")
            and not e["is_hidden"]
            and not e["needs_review"]
        ]

    async def list_spot_events_for_event_id_setup(
        self, language: str = "en"
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for ev in self.store.events.values():
            if (
                ev["event_type"] == "spot_tournament"
                and ev["status"] in ("running", "upcoming")
                and not ev["is_hidden"]
                and not ev["needs_review"]
            ):
                det = await self.get_event_detail(ev["id"], language) or await self.get_event_detail(
                    ev["id"], "en"
                )
                if det:
                    pairs.append((copy.deepcopy(ev), det))

        def _sort_key(pair: tuple[dict[str, Any], dict[str, Any]]) -> Any:
            e = pair[0]
            s_ts = e["start_at"].timestamp() if isinstance(e.get("start_at"), datetime) else 0.0
            c_ts = e["created_at"].timestamp() if isinstance(e.get("created_at"), datetime) else 0.0
            return (0 if e["status"] == "running" else 1, -s_ts, -c_ts)

        pairs.sort(key=_sort_key)
        return pairs

    async def list_running_spot_events_with_details(
        self, language: str
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        sub_vis = {
            s["id"]: bool(
                next(
                    (c.get("is_visible", True) for c in self.store.categories if c["id"] == s["category_id"]),
                    True,
                )
            )
            for s in self.store.subcategories
        }
        pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for ev in self.store.events.values():
            if (
                ev["event_type"] == "spot_tournament"
                and ev["status"] == "running"
                and sub_vis.get(ev["subcategory_id"], True)
                and not ev["is_hidden"]
                and not ev["needs_review"]
            ):
                det = (
                    self.store.event_details.get((str(ev["id"]), language))
                    or self.store.event_details.get((str(ev["id"]), "en"))
                )
                pairs.append(
                    (
                        copy.deepcopy(ev),
                        copy.deepcopy(det)
                        if det
                        else {
                            "event_id": ev["id"],
                            "language": language,
                            "title": "",
                            "short_title": "",
                            "how_to_join": "",
                            "reward_text": "",
                            "rank_table_json": [],
                            "extra_json": {},
                        },
                    )
                )
        pairs.sort(
            key=lambda p: p[0]["end_at"].timestamp()
            if isinstance(p[0].get("end_at"), datetime)
            else float("inf")
        )
        return pairs

    async def list_published_non_ended_events(self) -> list[dict[str, Any]]:
        return [
            copy.deepcopy(e)
            for e in self.store.events.values()
            if e["status"] in ("running", "upcoming")
            and not e["is_hidden"]
            and not e["needs_review"]
        ]

    async def list_recently_ended_spot_events(
        self,
        within_hours: int = 480,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        now_dt = now_utc or datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(hours=max(1, int(within_hours)))
        return [
            copy.deepcopy(e)
            for e in self.store.events.values()
            if e["event_type"] == "spot_tournament"
            and e["status"] == "ended"
            and not e["is_hidden"]
            and not e["needs_review"]
            and e["end_at"] >= cutoff
        ]

    async def list_ended_alpha_events_for_claim_alerts(
        self,
        lookback_days: int = 45,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        now_dt = now_utc or datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(days=max(1, int(lookback_days)))
        return [
            copy.deepcopy(e)
            for e in self.store.events.values()
            if e["event_type"] == "alpha_trading"
            and e["status"] == "ended"
            and not e["is_hidden"]
            and not e["needs_review"]
            and e["end_at"] >= cutoff
        ]

    async def list_published_non_ended_events_with_both_details(
        self,
    ) -> list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]]:
        out: list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]] = []
        evs = [
            e
            for e in self.store.events.values()
            if e["status"] in ("running", "upcoming")
            and not e["is_hidden"]
            and not e["needs_review"]
        ]
        for ev in evs:
            ev_id = str(ev["id"])
            det_en = self.store.event_details.get((ev_id, "en"))
            det_bn = self.store.event_details.get((ev_id, "bn"))
            out.append(
                (
                    copy.deepcopy(ev),
                    copy.deepcopy(det_en) if det_en else None,
                    copy.deepcopy(det_bn) if det_bn else None,
                )
            )
        return out

    async def insert_event_with_details(
        self,
        event_data: dict[str, Any],
        detail_en: dict[str, Any],
        detail_bn: dict[str, Any],
    ) -> dict[str, Any]:
        # Enforce UNIQUE(source, source_event_id)
        for ev in self.store.events.values():
            if ev["source"] == event_data["source"] and ev["source_event_id"] == event_data["source_event_id"]:
                raise ValueError("Duplicate (source, source_event_id)")
        ev_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc)
        row = {
            **copy.deepcopy(event_data),
            "id": ev_id,
            "created_at": event_data.get("created_at") or now,
            "updated_at": event_data.get("updated_at") or now,
        }
        self.store.events[ev_id] = row
        for lang, det in (("en", detail_en), ("bn", detail_bn)):
            self.store.event_details[(ev_id, lang)] = {
                "event_id": ev_id,
                "language": lang,
                "title": det["title"],
                "short_title": det["short_title"],
                "how_to_join": det["how_to_join"],
                "reward_text": det.get("reward_text", ""),
                "rank_table_json": copy.deepcopy(det.get("rank_table_json") or []),
                "extra_json": copy.deepcopy(det.get("extra_json") or {}),
            }
        return copy.deepcopy(row)

    async def update_event_fields(
        self, event_id: str, fields: dict[str, Any]
    ) -> dict[str, Any]:
        from bot.db import Database

        unknown = set(fields.keys()) - Database.ALLOWED_EVENT_UPDATE_COLUMNS
        if unknown:
            raise ValueError(f"Disallowed column(s) in update_event_fields: {sorted(unknown)}")
        ev = self.store.events[str(event_id)]
        ev.update(copy.deepcopy(fields))
        ev["updated_at"] = datetime.now(timezone.utc)
        return copy.deepcopy(ev)

    async def upsert_event_detail(
        self, event_id: str, language: str, detail: dict[str, Any]
    ) -> dict[str, Any]:
        ev_id = str(event_id)
        row = {
            "event_id": ev_id,
            "language": language,
            "title": detail["title"],
            "short_title": detail["short_title"],
            "how_to_join": detail["how_to_join"],
            "reward_text": detail.get("reward_text", ""),
            "rank_table_json": copy.deepcopy(detail.get("rank_table_json") or []),
            "extra_json": copy.deepcopy(detail.get("extra_json") or {}),
        }
        self.store.event_details[(ev_id, language)] = row
        if ev_id in self.store.events:
            self.store.events[ev_id]["updated_at"] = datetime.now(timezone.utc)
        return copy.deepcopy(row)

    # Leaderboard snapshots
    async def get_latest_leaderboard(self, event_id: str) -> dict[str, Any] | None:
        snaps = [
            s for s in self.store.leaderboard_snapshots if s["event_id"] == str(event_id)
        ]
        if not snaps:
            return None
        return copy.deepcopy(snaps[-1])

    async def insert_leaderboard_snapshot(
        self,
        event_id: str,
        snapshot_hash: str,
        top_10: list[dict[str, Any]],
        total_participants: int | None,
        total_volume: Decimal | None,
        fetched_at: datetime | None = None,
    ) -> dict[str, Any]:
        eff_fetched = (
            fetched_at.astimezone(timezone.utc)
            if isinstance(fetched_at, datetime) and fetched_at.tzinfo is not None
            else (
                fetched_at.replace(tzinfo=timezone.utc)
                if isinstance(fetched_at, datetime)
                else datetime.now(timezone.utc)
            )
        )
        row = {
            "id": len(self.store.leaderboard_snapshots) + 1,
            "event_id": str(event_id),
            "snapshot_hash": snapshot_hash,
            "top_10_json": copy.deepcopy(top_10),
            "total_participants": total_participants,
            "total_volume": total_volume,
            "fetched_at": eff_fetched,
        }
        self.store.leaderboard_snapshots.append(row)
        return copy.deepcopy(row)

    # DeFi Vaults & Mints
    async def upsert_defi_vault(self, vault: dict[str, Any]) -> dict[str, Any]:
        ev_id = str(vault["event_id"])
        existing = self.store.defi_vaults.get(ev_id)
        row = copy.deepcopy(vault)
        row["event_id"] = ev_id
        row["receipt_token"] = str(row["receipt_token"]).lower()
        if existing:
            row["last_scanned_block"] = max(
                int(existing.get("last_scanned_block") or 0),
                int(row.get("last_scanned_block") or 0),
            )
        self.store.defi_vaults[ev_id] = row
        return copy.deepcopy(row)

    async def get_defi_vault(self, event_id: str) -> dict[str, Any] | None:
        v = self.store.defi_vaults.get(str(event_id))
        return copy.deepcopy(v) if v else None

    async def list_active_defi_vaults(self) -> list[dict[str, Any]]:
        out = []
        for ev_id, v in self.store.defi_vaults.items():
            ev = self.store.events.get(ev_id)
            if ev and ev["status"] in ("running", "upcoming") and not ev["is_hidden"]:
                out.append(copy.deepcopy(v))
        return out

    async def insert_defi_mints_batch(
        self, event_id: str, mints: list[dict[str, Any]]
    ) -> int:
        ev_id = str(event_id)
        inserted = 0
        for m in mints:
            key = (ev_id, str(m["tx_hash"]).lower(), int(m["log_index"]))
            if key in self.store.defi_mints:
                continue
            self.store.defi_mints[key] = {
                "event_id": ev_id,
                "tx_hash": key[1],
                "log_index": key[2],
                "block_number": int(m["block_number"]),
                "recipient": str(m["recipient"]).lower(),
                "amount_raw": Decimal(str(m["amount_raw"])),
                "first_seen_at": datetime.now(timezone.utc),
            }
            inserted += 1
        return inserted

    async def update_vault_last_scanned_block(
        self, event_id: str, last_scanned_block: int
    ) -> None:
        v = self.store.defi_vaults[str(event_id)]
        v["last_scanned_block"] = max(int(v.get("last_scanned_block") or 0), int(last_scanned_block))

    async def get_defi_onchain_stats(self, event_id: str) -> dict[str, Any] | None:
        vault = await self.get_defi_vault(event_id)
        if not vault:
            return None
        ev_id = str(event_id)
        decimals = int(vault["receipt_decimals"])
        scale = Decimal(10) ** decimals
        min_dep = Decimal(str(vault["min_deposit"]))
        low_band = min_dep * Decimal("0.9") * scale
        high_band = min_dep * Decimal("1.1") * scale

        mints = [m for m in self.store.defi_mints.values() if m["event_id"] == ev_id]
        recipients = {m["recipient"] for m in mints}
        total_raw = sum((m["amount_raw"] for m in mints), Decimal("0"))
        typical = sum(1 for m in mints if low_band <= m["amount_raw"] <= high_band)
        est = None
        if vault.get("share_rule") == "equal" and vault.get("prize_pool_usd") and len(recipients) > 0:
            est = Decimal(str(vault["prize_pool_usd"])) / Decimal(len(recipients))

        return {
            "mint_events": len(mints),
            "unique_participants": len(recipients),
            "total_minted": total_raw / scale,
            "typical_joins": typical,
            "estimated_reward_per_person": est,
            "last_scanned_block": int(vault["last_scanned_block"]),
        }

    # Notifications Log
    async def has_notification_been_sent(
        self, event_id: str | None, kind: str, dedupe_key: str
    ) -> bool:
        ev_str = str(event_id) if event_id is not None else None
        for row in self.store.notifications_log:
            if (
                row["event_id"] == ev_str
                and row["kind"] == kind
                and row["dedupe_key"] == dedupe_key
            ):
                return True
        return False

    async def claim_notification(
        self,
        event_id: str | None,
        kind: str,
        dedupe_key: str,
        *,
        legacy_dedupe_keys: list[str] | tuple[str, ...] | None = None,
        suppressed: bool = False,
        suppressed_reason: str | None = None,
        force_resume: bool = False,
    ) -> dict[str, Any]:
        ev_str = str(event_id) if event_id else None
        legacy_keys = {str(k) for k in (legacy_dedupe_keys or ()) if k and str(k) != dedupe_key}
        if legacy_keys and ev_str is not None:
            for row in self.store.notifications_log:
                if row["event_id"] == ev_str and row["kind"] == kind and row["dedupe_key"] in legacy_keys:
                    return {"claimed": False, "claim_id": row.get("id"), "status": "sent", "resumed": False}

        now_dt = datetime.now(timezone.utc)
        for row in self.store.notifications_log:
            if row["event_id"] == ev_str and row["kind"] == kind and row["dedupe_key"] == dedupe_key:
                ex_id = int(row["id"])
                ex_status = str(row.get("status") or "sent")
                if suppressed or ex_status in ("sent", "suppressed", "failed"):
                    return {"claimed": False, "claim_id": ex_id, "status": ex_status, "resumed": False}
                stale = (now_dt - (row.get("updated_at") or now_dt)) >= timedelta(seconds=120)
                if force_resume or ex_status == "claimed" or (ex_status == "sending" and stale):
                    row["status"] = "sending"
                    row["updated_at"] = now_dt
                    return {"claimed": True, "claim_id": ex_id, "status": "sending", "resumed": True}
                return {"claimed": False, "claim_id": ex_id, "status": ex_status, "resumed": False}

        new_id = max((int(r.get("id") or 0) for r in self.store.notifications_log), default=0) + 1
        initial_status = "suppressed" if suppressed else "sending"
        self.store.notifications_log.append(
            {
                "id": new_id,
                "event_id": ev_str,
                "kind": kind,
                "dedupe_key": dedupe_key,
                "sent_at": now_dt,
                "sent_count": 0,
                "failed_count": 0,
                "suppressed": bool(suppressed),
                "suppressed_reason": suppressed_reason,
                "status": initial_status,
                "updated_at": now_dt,
            }
        )
        return {"claimed": not suppressed, "claim_id": new_id, "status": initial_status, "resumed": False}

    async def update_notification_claim(
        self,
        claim_id: int | None,
        *,
        status: str | None = None,
        sent_count: int | None = None,
        failed_count: int | None = None,
        suppressed: bool | None = None,
        suppressed_reason: str | None = None,
    ) -> None:
        if claim_id is None:
            return
        for row in self.store.notifications_log:
            if row.get("id") == int(claim_id):
                if status is not None:
                    row["status"] = str(status)
                if sent_count is not None:
                    row["sent_count"] = int(sent_count)
                if failed_count is not None:
                    row["failed_count"] = int(failed_count)
                if suppressed is not None:
                    row["suppressed"] = bool(suppressed)
                if suppressed_reason is not None:
                    row["suppressed_reason"] = suppressed_reason
                row["updated_at"] = datetime.now(timezone.utc)
                return

    async def list_incomplete_notification_claims(
        self, *, max_age_hours: int = 24, limit: int = 50
    ) -> list[dict[str, Any]]:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max(1, int(max_age_hours)))
        out = [
            copy.deepcopy(r)
            for r in self.store.notifications_log
            if r.get("status") in ("claimed", "sending")
            and r.get("dedupe_key") is not None
            and (r.get("sent_at") or datetime.now(timezone.utc)) >= cutoff
        ]
        out.sort(key=lambda r: r.get("sent_at") or datetime.now(timezone.utc))
        return out[:max(1, int(limit))]

    async def claim_user_notification_delivery(
        self,
        *,
        claim_id: int | None,
        event_id: str | None,
        kind: str,
        dedupe_key: str,
        user_id: int,
        retry_failed: bool = False,
    ) -> bool:
        ev_str = str(event_id) if event_id else None
        scope_key = ev_str or "global"
        uid = int(user_id)
        key = (scope_key, kind, dedupe_key, uid)
        existing = self.store.notification_deliveries.get(key)
        now_dt = datetime.now(timezone.utc)
        if existing is not None:
            if retry_failed and existing.get("status") == "failed":
                existing["status"] = "claimed"
                existing["updated_at"] = now_dt
                return True
            return False
        self.store.notification_deliveries[key] = {
            "id": len(self.store.notification_deliveries) + 1,
            "claim_id": claim_id,
            "event_id": ev_str,
            "scope_key": scope_key,
            "kind": kind,
            "dedupe_key": dedupe_key,
            "user_id": uid,
            "status": "claimed",
            "created_at": now_dt,
            "updated_at": now_dt,
        }
        return True

    async def mark_user_notification_delivery(
        self,
        *,
        event_id: str | None,
        kind: str,
        dedupe_key: str,
        user_id: int,
        status: str,
    ) -> None:
        scope_key = (str(event_id) if event_id else None) or "global"
        row = self.store.notification_deliveries.get((scope_key, kind, dedupe_key, int(user_id)))
        if row is not None:
            row["status"] = str(status)
            row["updated_at"] = datetime.now(timezone.utc)

    async def log_notification(
        self,
        event_id: str | None,
        kind: str,
        dedupe_key: str | None,
        sent_count: int,
        failed_count: int,
        *,
        suppressed: bool = False,
        suppressed_reason: str | None = None,
    ) -> bool:
        ev_str = str(event_id) if event_id else None
        if dedupe_key is not None:
            for existing in self.store.notifications_log:
                if (
                    existing["event_id"] == ev_str
                    and existing["kind"] == kind
                    and existing["dedupe_key"] == dedupe_key
                ):
                    return False
        new_id = max((int(r.get("id") or 0) for r in self.store.notifications_log), default=0) + 1
        now_dt = datetime.now(timezone.utc)
        final_status = "suppressed" if suppressed else ("sent" if (sent_count > 0 or failed_count == 0) else "failed")
        self.store.notifications_log.append(
            {
                "id": new_id,
                "event_id": ev_str,
                "kind": kind,
                "dedupe_key": dedupe_key,
                "sent_at": now_dt,
                "sent_count": sent_count,
                "failed_count": failed_count,
                "suppressed": bool(suppressed),
                "suppressed_reason": suppressed_reason,
                "status": final_status,
                "updated_at": now_dt,
            }
        )
        return True

    # Audit & Checker State
    async def log_audit(
        self,
        admin_id: int,
        action: str,
        event_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.store.audit_log.append(
            {
                "admin_id": admin_id,
                "action": action,
                "event_id": str(event_id) if event_id else None,
                "details": copy.deepcopy(details or {}),
                "created_at": datetime.now(timezone.utc),
            }
        )

    async def record_checker_run(
        self, checker_name: str, success: bool, error_msg: str | None = None
    ) -> None:
        prev = self.store.checker_state.get(checker_name) or {}
        now = datetime.now(timezone.utc)
        self.store.checker_state[checker_name] = {
            "checker_name": checker_name,
            "last_run_at": now,
            "last_success_at": now if success else prev.get("last_success_at"),
            "last_error": None if success else error_msg,
            "consecutive_failures": 0 if success else int(prev.get("consecutive_failures") or 0) + 1,
        }

    async def get_last_check_time(self) -> datetime | None:
        if not self.store.checker_state:
            return None
        return max(v["last_run_at"] for v in self.store.checker_state.values())

    async def list_checker_states(self) -> list[dict[str, Any]]:
        return sorted(
            [copy.deepcopy(v) for v in self.store.checker_state.values()],
            key=lambda x: x["checker_name"],
        )

    async def delete_retired_checker_states(
        self, names: tuple[str, ...] | list[str] = ("alpha", "web3")
    ) -> int:
        removed = 0
        for name in names or ():
            if name in self.store.checker_state:
                self.store.checker_state.pop(name, None)
                removed += 1
        return removed

    # Error Logs
    async def upsert_error_log(
        self,
        *,
        log_id: str,
        dedupe_hash: str,
        severity: str,
        component: str,
        event_id: str | None,
        event_name: str | None,
        error_type: str,
        error_message: str,
        traceback_short: str,
        bot_action: str,
        retry_count: int = 0,
        now_utc: datetime | None = None,
    ) -> tuple[dict[str, Any], bool]:
        ts = now_utc or datetime.now(timezone.utc)
        for row in reversed(self.store.error_logs):
            if row["dedupe_hash"] == dedupe_hash:
                row["occurrence_count"] += 1
                row["last_seen_at"] = ts
                row["retry_count"] = max(row["retry_count"], int(retry_count))
                if bot_action:
                    row["bot_action"] = bot_action
                if traceback_short:
                    row["traceback_short"] = traceback_short
                if severity == "CRITICAL" or (severity == "ERROR" and row["severity"] != "CRITICAL"):
                    row["severity"] = severity
                return copy.deepcopy(row), False

        if any(r["log_id"] == log_id for r in self.store.error_logs):
            raise RuntimeError(
                f'duplicate key value violates unique constraint "error_logs_log_id_key": {log_id}'
            )

        row = {
            "id": len(self.store.error_logs) + 1,
            "log_id": log_id,
            "dedupe_hash": dedupe_hash,
            "severity": severity,
            "component": component,
            "event_id": str(event_id) if event_id else None,
            "event_name": event_name,
            "error_type": error_type,
            "error_message": error_message,
            "traceback_short": traceback_short,
            "bot_action": bot_action,
            "retry_count": int(retry_count),
            "occurrence_count": 1,
            "first_seen_at": ts,
            "last_seen_at": ts,
        }
        self.store.error_logs.append(row)
        return copy.deepcopy(row), True

    async def get_error_log(self, log_id: str) -> dict[str, Any] | None:
        for row in self.store.error_logs:
            if row["log_id"] == log_id:
                return copy.deepcopy(row)
        return None

    async def list_error_logs(
        self, filter_key: str = "all", limit: int = 10, offset: int = 0
    ) -> tuple[list[dict[str, Any]], int]:
        def _match(r: dict[str, Any]) -> bool:
            if filter_key == "critical":
                return r["severity"] == "CRITICAL"
            if filter_key == "error":
                return r["severity"] == "ERROR"
            if filter_key == "warning":
                return r["severity"] == "WARNING"
            if filter_key == "checker":
                return r["component"] in ("announcements", "alpha", "web3", "leaderboard", "onchain")
            if filter_key == "telegram":
                return r["component"] in ("telegram", "notify")
            if filter_key == "db":
                return r["component"] == "db"
            return True

        filtered = [copy.deepcopy(r) for r in self.store.error_logs if _match(r)]
        filtered.sort(key=lambda r: (r["last_seen_at"], r["id"]), reverse=True)
        return filtered[offset : offset + limit], len(filtered)

    async def get_error_logs_summary(
        self, now_utc: datetime | None = None
    ) -> dict[str, Any]:
        now_dt = now_utc or datetime.now(timezone.utc)
        since_24h = now_dt - timedelta(hours=24)
        rows = self.store.error_logs
        crit_rows = [r for r in rows if r["severity"] == "CRITICAL"]
        return {
            "critical_24h": sum(1 for r in rows if r["severity"] == "CRITICAL" and r["last_seen_at"] >= since_24h),
            "error_24h": sum(1 for r in rows if r["severity"] == "ERROR" and r["last_seen_at"] >= since_24h),
            "warning_24h": sum(1 for r in rows if r["severity"] == "WARNING" and r["last_seen_at"] >= since_24h),
            "info_24h": sum(1 for r in rows if r["severity"] == "INFO" and r["last_seen_at"] >= since_24h),
            "last_critical_at": max((r["last_seen_at"] for r in crit_rows), default=None),
            "total_rows": len(rows),
            "checkers": await self.list_checker_states(),
        }

    async def clear_error_logs(self, actor_id: int) -> int:
        if not await self.is_owner(actor_id):
            raise PermissionError("Only the owner can do that.")
        cnt = len(self.store.error_logs)
        self.store.error_logs.clear()
        return cnt

    async def prune_error_logs(
        self,
        *,
        now_utc: datetime | None = None,
        info_warn_days: int = 14,
        err_crit_days: int = 60,
        max_rows: int = 10_000,
    ) -> int:
        now_dt = now_utc or datetime.now(timezone.utc)
        iw_cutoff = now_dt - timedelta(days=info_warn_days)
        ec_cutoff = now_dt - timedelta(days=err_crit_days)
        before = len(self.store.error_logs)
        kept = [
            r
            for r in self.store.error_logs
            if not (
                (r["severity"] in ("INFO", "WARNING") and r["last_seen_at"] < iw_cutoff)
                or (r["severity"] in ("ERROR", "CRITICAL") and r["last_seen_at"] < ec_cutoff)
            )
        ]
        kept.sort(key=lambda r: (r["last_seen_at"], r["id"]), reverse=True)
        kept = kept[:max_rows]
        self.store.error_logs = kept
        return before - len(kept)

    # Durable per-user reply keyboard sessions
    async def save_user_session(
        self,
        user_id: int,
        *,
        screen: str,
        language: str | None,
        button_map: dict[str, Any],
        keyboard_rows: list[list[str]],
        state_json: dict[str, Any] | None = None,
        ttl_seconds: int = 86_400,
        screen_message_id: Any = _TEST_UNSET,
        screen_message_sent_at: Any = _TEST_UNSET,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        uid = int(user_id)
        prev = self.store.user_sessions.get(uid) or {}
        st = copy.deepcopy(state_json or {})
        if screen_message_id is _TEST_UNSET and screen_message_sent_at is _TEST_UNSET:
            mid = prev.get("screen_message_id")
            mts = prev.get("screen_message_sent_at")
            if mid is not None and "_screen_msg_id" not in st:
                st["_screen_msg_id"] = int(mid)
            if isinstance(mts, datetime) and "_screen_msg_sent_at" not in st:
                st["_screen_msg_sent_at"] = mts.astimezone(timezone.utc).isoformat()
        else:
            mid = int(screen_message_id) if screen_message_id is not None else None
            mts = screen_message_sent_at if screen_message_sent_at is not _TEST_UNSET else None
            if mid is not None:
                st["_screen_msg_id"] = mid
            else:
                st.pop("_screen_msg_id", None)
            if isinstance(mts, datetime):
                st["_screen_msg_sent_at"] = mts.astimezone(timezone.utc).isoformat()
            else:
                st.pop("_screen_msg_sent_at", None)
        row = {
            "user_id": uid,
            "screen": screen,
            "language": language,
            "button_map": copy.deepcopy(button_map),
            "keyboard_rows": copy.deepcopy(keyboard_rows),
            "state_json": st,
            "screen_message_id": mid,
            "screen_message_sent_at": mts,
            "updated_at": now,
            "expires_at": now + timedelta(seconds=ttl_seconds),
        }
        prev_mid = prev.get("screen_message_id")
        prev_mts = prev.get("screen_message_sent_at")
        prev_st = prev.get("state_json") or {}
        if prev_mid is None and isinstance(prev_st, dict) and prev_st.get("_screen_msg_id") is not None:
            try:
                prev_mid = int(prev_st["_screen_msg_id"])
            except (TypeError, ValueError):
                prev_mid = None
        if prev_mts is None and isinstance(prev_st, dict):
            prev_mts = prev_st.get("_screen_msg_sent_at")
        prev_extras = copy.deepcopy(prev_st.get("_extra_screen_msgs")) if isinstance(prev_st, dict) else None

        self.store.user_sessions[uid] = row
        out = copy.deepcopy(row)
        out["_prev_screen_message_id"] = prev_mid
        out["_prev_screen_message_sent_at"] = prev_mts
        out["_prev_extra_screen_msgs"] = prev_extras
        return out

    async def update_user_session_screen_message(
        self,
        user_id: int,
        *,
        screen_message_id: Any = _TEST_UNSET,
        screen_message_sent_at: Any = _TEST_UNSET,
        extra_delete_ids: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        uid = int(user_id)
        row = self.store.user_sessions.get(uid)
        if row is None:
            return None
        st = dict(row.get("state_json") or {})
        if screen_message_id is not _TEST_UNSET:
            row["screen_message_id"] = int(screen_message_id) if screen_message_id is not None else None
            if row["screen_message_id"] is not None:
                st["_screen_msg_id"] = row["screen_message_id"]
            else:
                st.pop("_screen_msg_id", None)
        if screen_message_sent_at is not _TEST_UNSET:
            row["screen_message_sent_at"] = screen_message_sent_at
            if isinstance(screen_message_sent_at, datetime):
                st["_screen_msg_sent_at"] = screen_message_sent_at.astimezone(timezone.utc).isoformat()
            else:
                st.pop("_screen_msg_sent_at", None)
        if extra_delete_ids is not None:
            if extra_delete_ids:
                st["_extra_screen_msgs"] = copy.deepcopy(extra_delete_ids[-10:])
            else:
                st.pop("_extra_screen_msgs", None)
        row["state_json"] = st
        row["updated_at"] = datetime.now(timezone.utc)
        return copy.deepcopy(row)

    async def get_user_session(self, user_id: int) -> dict[str, Any] | None:
        row = self.store.user_sessions.get(int(user_id))
        return copy.deepcopy(row) if row else None

    async def get_user_sessions_batch(
        self, user_ids: list[int] | set[int] | tuple[int, ...]
    ) -> dict[int, dict[str, Any]]:
        out: dict[int, dict[str, Any]] = {}
        for uid in user_ids:
            row = self.store.user_sessions.get(int(uid))
            if row is not None:
                out[int(uid)] = copy.deepcopy(row)
        return out

    async def delete_user_session(self, user_id: int) -> None:
        self.store.user_sessions.pop(int(user_id), None)

    async def upsert_rate_penalty(
        self,
        user_id: int,
        *,
        username: str | None = None,
        violation_count: int = 0,
        paused_until: datetime | None = None,
        last_violation_at: datetime | None = None,
        penalties_today: int = 0,
        penalties_today_date: Any | None = None,
    ) -> dict[str, Any]:
        uid = int(user_id)
        prev = self.store.rate_penalties.get(uid) or {}
        clean_u = username.lstrip("@") if username else prev.get("username")
        row = {
            "user_id": uid,
            "username": clean_u,
            "violation_count": int(violation_count),
            "paused_until": paused_until,
            "last_violation_at": last_violation_at,
            "penalties_today": int(penalties_today),
            "penalties_today_date": penalties_today_date,
            "updated_at": datetime.now(timezone.utc),
        }
        self.store.rate_penalties[uid] = row
        return copy.deepcopy(row)

    async def list_active_rate_penalties(
        self, now_utc: datetime | None = None
    ) -> list[dict[str, Any]]:
        now_dt = now_utc or datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(hours=24)
        out: list[dict[str, Any]] = []
        for row in self.store.rate_penalties.values():
            pu = row.get("paused_until")
            lv = row.get("last_violation_at")
            pd = row.get("penalties_today_date")
            if (
                (isinstance(pu, datetime) and pu >= cutoff)
                or (isinstance(lv, datetime) and lv >= cutoff)
                or pd == now_dt.date()
            ):
                out.append(copy.deepcopy(row))
        return out

    async def list_sent_notification_keys_for_events(
        self, event_ids: list[str]
    ) -> set[tuple[str, str, str]]:
        id_set = {str(eid) for eid in event_ids if eid is not None}
        if not id_set:
            return set()
        out: set[tuple[str, str, str]] = set()
        for row in self.store.notifications_log:
            eid = str(row.get("event_id") or "")
            dk = row.get("dedupe_key")
            if eid in id_set and dk is not None:
                out.add((eid, str(row.get("kind") or ""), str(dk)))
        return out

    async def record_event_tombstone(
        self,
        source: str,
        source_event_id: str,
        *,
        official_url: str | None = None,
        event_type: str | None = None,
        ended_at: datetime | None = None,
        deleted_at: datetime | None = None,
    ) -> bool:
        key = (str(source), str(source_event_id))
        prev = self.store.event_retention_tombstones.get(key) or {}
        norm_url = (official_url or "").strip().rstrip("/") or prev.get("official_url")
        self.store.event_retention_tombstones[key] = {
            "source": str(source),
            "source_event_id": str(source_event_id),
            "official_url": norm_url,
            "event_type": event_type or prev.get("event_type"),
            "ended_at": ended_at or prev.get("ended_at"),
            "deleted_at": deleted_at or datetime.now(timezone.utc),
        }
        return True

    async def is_event_tombstoned(
        self,
        source: str,
        source_event_id: str,
        *,
        official_url: str | None = None,
    ) -> bool:
        if (str(source), str(source_event_id)) in self.store.event_retention_tombstones:
            return True
        norm_url = (official_url or "").strip().rstrip("/").lower()
        if norm_url:
            for row in self.store.event_retention_tombstones.values():
                if (row.get("official_url") or "").strip().rstrip("/").lower() == norm_url:
                    return True
        return False

    async def list_ended_booster_events_for_claim_alerts(
        self,
        lookback_days: int = 20,
        now_utc: datetime | None = None,
    ) -> list[dict[str, Any]]:
        now_dt = now_utc or datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(days=max(1, int(lookback_days)))
        res = []
        for e in self.store.events.values():
            if (
                e.get("event_type") == "booster"
                and e.get("status") == "ended"
                and not e.get("is_hidden")
                and not e.get("needs_review")
                and isinstance(e.get("end_at"), datetime)
                and e["end_at"] >= cutoff
            ):
                res.append(copy.deepcopy(e))
        res.sort(key=lambda x: x["end_at"], reverse=True)
        return res

    async def record_ended_first_seen(
        self,
        source: str,
        source_event_id: str,
        end_at: datetime,
        *,
        official_url: str | None = None,
        now_utc: datetime | None = None,
    ) -> bool:
        ts = now_utc or datetime.now(timezone.utc)
        key = (str(source), str(source_event_id))
        prev = self.store.ended_first_seen_markers.get(key)
        norm_url = (official_url or "").strip().rstrip("/") or (prev or {}).get("official_url")
        self.store.ended_first_seen_markers[key] = {
            "source": str(source),
            "source_event_id": str(source_event_id),
            "official_url": norm_url,
            "seen_end_at": end_at,
            "first_seen_at": (prev or {}).get("first_seen_at") or ts,
            "last_seen_at": ts,
        }
        return True

    async def get_ended_first_seen(
        self,
        source: str,
        source_event_id: str,
        *,
        official_url: str | None = None,
    ) -> dict[str, Any] | None:
        key = (str(source), str(source_event_id))
        if key in self.store.ended_first_seen_markers:
            return copy.deepcopy(self.store.ended_first_seen_markers[key])
        norm_url = (official_url or "").strip().rstrip("/").lower() or None
        if norm_url:
            for row in self.store.ended_first_seen_markers.values():
                u = (row.get("official_url") or "").strip().rstrip("/").lower()
                if u and u == norm_url:
                    return copy.deepcopy(row)
        return None

    async def list_known_tombstone_and_ended_codes(
        self,
        source: str,
        source_event_ids: Iterable[str],
    ) -> tuple[set[str], set[str]]:
        codes = {str(c).strip() for c in source_event_ids if str(c).strip()}
        tomb: set[str] = set()
        ended: set[str] = set()
        for c in codes:
            if (str(source), c) in self.store.event_retention_tombstones:
                tomb.add(c)
            if (str(source), c) in self.store.ended_first_seen_markers:
                ended.add(c)
        return tomb, ended

    async def clear_ended_first_seen(self, source: str, source_event_id: str) -> bool:
        return self.store.ended_first_seen_markers.pop((str(source), str(source_event_id)), None) is not None

    async def cleanup_created_after_end_events(
        self, *, now_utc: datetime | None = None
    ) -> dict[str, Any]:
        now_dt = now_utc or datetime.now(timezone.utc)
        removed_ids: list[str] = []
        manual_or_locked: list[dict[str, Any]] = []
        kept_running_when_added = 0
        checked = 0

        for ev in list(self.store.events.values()):
            end_at = ev.get("end_at")
            created_at = ev.get("created_at")
            if not isinstance(end_at, datetime) or not isinstance(created_at, datetime):
                continue
            checked += 1
            c_u = created_at.astimezone(timezone.utc) if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
            e_u = end_at.astimezone(timezone.utc) if end_at.tzinfo else end_at.replace(tzinfo=timezone.utc)
            if c_u <= e_u:
                kept_running_when_added += 1
                continue
            locked = list(ev.get("locked_fields") or [])
            if bool(ev.get("is_manual")) or len(locked) > 0:
                det_en = self.store.event_details.get((str(ev["id"]), "en")) or {}
                manual_or_locked.append(
                    {
                        "id": str(ev["id"]),
                        "source": str(ev["source"]),
                        "source_event_id": str(ev["source_event_id"]),
                        "title": str(det_en.get("title") or ev["source_event_id"]),
                        "reason": "manual" if ev.get("is_manual") else "locked_fields",
                    }
                )
                continue
            eid = str(ev["id"])
            removed_ids.append(eid)
            await self.record_ended_first_seen(
                ev["source"],
                ev["source_event_id"],
                end_at,
                official_url=ev.get("official_url"),
                now_utc=now_dt,
            )
            self.store.events.pop(eid, None)
            self.store.defi_vaults.pop(eid, None)
            for k in [k for k in self.store.event_details if k[0] == eid]:
                self.store.event_details.pop(k, None)
            for k in [k for k in self.store.defi_mints if k[0] == eid]:
                self.store.defi_mints.pop(k, None)
            self.store.notifications_log = [
                n for n in self.store.notifications_log if str(n.get("event_id") or "") != eid
            ]
            self.store.leaderboard_snapshots = [
                s for s in self.store.leaderboard_snapshots if str(s.get("event_id") or "") != eid
            ]

        return {
            "checked": checked,
            "removed": len(removed_ids),
            "removed_ids": sorted(removed_ids),
            "kept_running_when_added": kept_running_when_added,
            "kept_manual_or_locked": len(manual_or_locked),
            "manual_or_locked_rows": manual_or_locked,
        }

    async def prune_expired_events(
        self,
        *,
        retention_days: int = 20,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        days = max(1, int(retention_days))
        now_dt = now_utc or datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(days=days)
        expired: list[dict[str, Any]] = []
        for ev in list(self.store.events.values()):
            end_at = ev.get("end_at")
            if not isinstance(end_at, datetime):
                continue
            end_utc = end_at.astimezone(timezone.utc) if end_at.tzinfo else end_at.replace(tzinfo=timezone.utc)
            locked = list(ev.get("locked_fields") or [])
            if "retention_exempt" in locked:
                continue
            if end_utc <= cutoff:
                expired.append(ev)

        if not expired:
            return {
                "deleted_events": 0,
                "deleted_event_ids": [],
                "deleted_notifications": 0,
                "tombstones_recorded": 0,
                "retention_days": days,
                "cutoff_utc": cutoff.isoformat(),
            }

        del_ids = {str(ev["id"]) for ev in expired}
        for ev in expired:
            await self.record_event_tombstone(
                ev["source"],
                ev["source_event_id"],
                official_url=ev.get("official_url"),
                event_type=ev.get("event_type"),
                ended_at=ev.get("end_at"),
                deleted_at=now_dt,
            )

        before_notifs = len(self.store.notifications_log)
        self.store.notifications_log = [
            n for n in self.store.notifications_log if str(n.get("event_id") or "") not in del_ids
        ]
        deleted_notifs = before_notifs - len(self.store.notifications_log)

        for eid in del_ids:
            self.store.events.pop(eid, None)
            self.store.defi_vaults.pop(eid, None)
        for k in [k for k in self.store.event_details if k[0] in del_ids]:
            self.store.event_details.pop(k, None)
        for k in [k for k in self.store.defi_mints if k[0] in del_ids]:
            self.store.defi_mints.pop(k, None)
        self.store.leaderboard_snapshots = [
            s for s in self.store.leaderboard_snapshots if str(s.get("event_id") or "") not in del_ids
        ]

        return {
            "deleted_events": len(del_ids),
            "deleted_event_ids": sorted(del_ids),
            "deleted_notifications": deleted_notifs,
            "tombstones_recorded": len(del_ids),
            "retention_days": days,
            "cutoff_utc": cutoff.isoformat(),
        }

    async def prune_expired_sessions(self, now_utc: datetime | None = None) -> int:
        now_dt = now_utc or datetime.now(timezone.utc)
        del_cutoff = now_dt - timedelta(hours=48)
        stale = []
        for uid, row in self.store.user_sessions.items():
            exp = row.get("expires_at")
            mts = row.get("screen_message_sent_at")
            if isinstance(exp, datetime) and exp < now_dt and (not isinstance(mts, datetime) or mts < del_cutoff):
                stale.append(uid)
        for uid in stale:
            self.store.user_sessions.pop(uid, None)
        return len(stale)

    async def prune_old_rate_penalties(
        self, keep_days: int = 7, now_utc: datetime | None = None
    ) -> int:
        now_dt = now_utc or datetime.now(timezone.utc)
        cutoff = now_dt - timedelta(days=max(2, int(keep_days)))
        stale = []
        for uid, row in self.store.rate_penalties.items():
            pu = row.get("paused_until")
            lv = row.get("last_violation_at")
            pd = row.get("penalties_today_date")
            if (
                (not isinstance(pu, datetime) or pu < cutoff)
                and (not isinstance(lv, datetime) or lv < cutoff)
                and (pd is None or pd < cutoff.date())
            ):
                stale.append(uid)
        for uid in stale:
            self.store.rate_penalties.pop(uid, None)
        return len(stale)

    async def prune_old_leaderboard_snapshots(self, keep_per_event: int = 5) -> int:
        keep_n = max(1, int(keep_per_event))
        by_ev: dict[str, list[dict[str, Any]]] = {}
        for s in self.store.leaderboard_snapshots:
            by_ev.setdefault(str(s["event_id"]), []).append(s)
        kept: list[dict[str, Any]] = []
        removed = 0
        for snaps in by_ev.values():
            if len(snaps) > keep_n:
                removed += len(snaps) - keep_n
                kept.extend(snaps[-keep_n:])
            else:
                kept.extend(snaps)
        self.store.leaderboard_snapshots = kept
        return removed

    async def get_rate_penalty_stats(
        self, now_utc: datetime | None = None
    ) -> dict[str, int]:
        now_dt = now_utc or datetime.now(timezone.utc)
        today_d = now_dt.date()
        paused = 0
        today_total = 0
        for row in self.store.rate_penalties.values():
            pu = row.get("paused_until")
            if isinstance(pu, datetime) and pu > now_dt:
                paused += 1
            if row.get("penalties_today_date") == today_d:
                today_total += int(row.get("penalties_today") or 0)
        return {"currently_paused": paused, "penalties_today": today_total}

    # ------------------------------------------------------------------
    # BME Premium Subscription System (v2.0.0 in-memory mirror)
    # ------------------------------------------------------------------
    async def get_subscription(self, user_id: int) -> dict[str, Any] | None:
        row = self.store.subscriptions.get(int(user_id))
        return copy.deepcopy(row) if row else None

    async def upsert_subscription(
        self,
        user_id: int,
        *,
        plan: str,
        starts_at: datetime,
        expires_at: datetime | None,
        unlimited: bool,
        source: str,
        status: str = "active",
        granted_by: int | None = None,
        note: str | None = None,
        reset_reminders: bool = True,
    ) -> dict[str, Any]:
        uid = int(user_id)
        if uid not in self.store.users:
            await self.upsert_user(uid, None)
        prev = self.store.subscriptions.get(uid) or {}
        row = {
            "user_id": uid,
            "plan": plan,
            "starts_at": starts_at,
            "expires_at": expires_at,
            "unlimited": bool(unlimited),
            "source": source,
            "status": status,
            "renew_reminder_sent_for": None if reset_reminders else prev.get("renew_reminder_sent_for"),
            "expiry_notified_for": None if reset_reminders else prev.get("expiry_notified_for"),
            "granted_by": granted_by,
            "note": note if note is not None else prev.get("note"),
            "updated_at": datetime.now(timezone.utc),
        }
        self.store.subscriptions[uid] = row
        return copy.deepcopy(row)

    async def mark_subscription_status(
        self,
        user_id: int,
        status: str,
        *,
        unlimited: bool | None = None,
        expires_at: Any = _TEST_UNSET,
        expiry_notified_for: datetime | None = None,
        renew_reminder_sent_for: datetime | None = None,
        cancelled_by: int | None = None,
        cancelled_at: datetime | None = None,
        cancel_reason: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        uid = int(user_id)
        row = self.store.subscriptions.get(uid)
        if not row:
            return None
        row["status"] = status
        if unlimited is not None:
            row["unlimited"] = bool(unlimited)
        if expires_at is not _TEST_UNSET:
            row["expires_at"] = expires_at
        if expiry_notified_for is not None:
            row["expiry_notified_for"] = expiry_notified_for
        if renew_reminder_sent_for is not None:
            row["renew_reminder_sent_for"] = renew_reminder_sent_for
        if cancelled_by is not None:
            row["cancelled_by"] = int(cancelled_by)
        if cancelled_at is not None:
            row["cancelled_at"] = cancelled_at
        if cancel_reason is not None:
            row["cancel_reason"] = cancel_reason
        if note is not None:
            row["note"] = note
        row["updated_at"] = datetime.now(timezone.utc)
        return copy.deepcopy(row)

    async def claim_subscription_reminder(
        self,
        user_id: int,
        *,
        kind: str,
        target_expires_at: datetime,
    ) -> bool:
        uid = int(user_id)
        row = self.store.subscriptions.get(uid)
        if not row:
            return False
        if kind == "renew":
            if row.get("renew_reminder_sent_for") == target_expires_at:
                return False
            row["renew_reminder_sent_for"] = target_expires_at
            row["updated_at"] = datetime.now(timezone.utc)
            return True
        if kind == "expiry":
            if row.get("expiry_notified_for") == target_expires_at:
                return False
            row["status"] = "expired"
            row["expiry_notified_for"] = target_expires_at
            row["updated_at"] = datetime.now(timezone.utc)
            return True
        raise ValueError(f"Unknown subscription reminder kind: {kind}")

    async def list_subscriptions(self, *, limit: int = 200) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for uid, s in self.store.subscriptions.items():
            u = self.store.users.get(uid) or {}
            merged = copy.deepcopy(s)
            merged["username"] = u.get("username")
            merged["language"] = u.get("language")
            out.append(merged)
        out.sort(key=lambda r: (0 if r["status"] == "active" else 1, 0 if r["unlimited"] else 1), reverse=False)
        return out[:limit]

    async def list_subscriptions_needing_reminder(
        self, now_utc: datetime, horizon_hours: int = 48
    ) -> list[dict[str, Any]]:
        cutoff = now_utc + timedelta(hours=horizon_hours)
        out: list[dict[str, Any]] = []
        for uid, s in self.store.subscriptions.items():
            if s.get("status") != "active" or s.get("unlimited"):
                continue
            exp = s.get("expires_at")
            if not isinstance(exp, datetime):
                continue
            if now_utc < exp <= cutoff and s.get("renew_reminder_sent_for") != exp:
                u = self.store.users.get(uid) or {}
                merged = copy.deepcopy(s)
                merged["username"] = u.get("username")
                merged["language"] = u.get("language")
                out.append(merged)
        return out

    async def list_expired_active_subscriptions(self, now_utc: datetime) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for uid, s in self.store.subscriptions.items():
            if s.get("status") != "active" or s.get("unlimited"):
                continue
            exp = s.get("expires_at")
            if isinstance(exp, datetime) and exp <= now_utc:
                u = self.store.users.get(uid) or {}
                merged = copy.deepcopy(s)
                merged["username"] = u.get("username")
                merged["language"] = u.get("language")
                out.append(merged)
        return out

    async def get_payment_by_tx_hash(self, tx_hash: str) -> dict[str, Any] | None:
        row = self.store.payments.get((tx_hash or "").strip().lower())
        return copy.deepcopy(row) if row else None

    async def record_payment_and_activate_subscription(
        self,
        *,
        tx_hash: str,
        user_id: int,
        plan: str,
        plan_months: int,
        days_granted: int,
        required_amount: Decimal,
        amount: Decimal,
        sender: str,
        recipient: str,
        token_contract: str,
        block_number: int | None,
        tx_timestamp: datetime | None,
        payment_status: str,
        starts_at: datetime,
        expires_at: datetime,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        h = tx_hash.strip().lower()
        if h in self.store.payments:
            raise ValueError("tx_already_used")
        uid = int(user_id)
        if uid not in self.store.users:
            await self.upsert_user(uid, None)
        pay_row = {
            "id": str(uuid.uuid4()),
            "tx_hash": h,
            "user_id": uid,
            "plan_months": int(plan_months),
            "days_granted": int(days_granted),
            "required_amount": Decimal(str(required_amount)),
            "amount": Decimal(str(amount)),
            "sender": sender.strip().lower(),
            "recipient": recipient.strip().lower(),
            "token_contract": token_contract.strip().lower(),
            "block_number": block_number,
            "tx_timestamp": tx_timestamp,
            "status": payment_status,
            "verified_at": datetime.now(timezone.utc),
        }
        self.store.payments[h] = pay_row
        sub_row = await self.upsert_subscription(
            uid,
            plan=plan,
            starts_at=starts_at,
            expires_at=expires_at,
            unlimited=False,
            source="payment",
            status="active",
            reset_reminders=True,
        )
        return copy.deepcopy(pay_row), copy.deepcopy(sub_row)

    async def list_recent_payments(self, *, limit: int = 50) -> list[dict[str, Any]]:
        rows = sorted(
            self.store.payments.values(),
            key=lambda r: r.get("verified_at") or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        out = []
        for r in rows[:limit]:
            m = copy.deepcopy(r)
            u = self.store.users.get(int(r["user_id"])) or {}
            m["username"] = u.get("username")
            out.append(m)
        return out

    async def get_payment_revenue_stats(
        self, *, now_utc: datetime | None = None
    ) -> dict[str, Any]:
        now_dt = now_utc or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        dhaka_offset = timedelta(hours=6)
        dhaka_today = (now_dt + dhaka_offset).date()
        day_dates = [dhaka_today - timedelta(days=i) for i in range(6, -1, -1)]
        by_day: dict[Any, Decimal] = {}
        total_rev = Decimal("0")
        for p in self.store.payments.values():
            amt = Decimal(str(p.get("amount") or "0"))
            total_rev += amt
            vt = p.get("verified_at")
            if isinstance(vt, datetime):
                vt_utc = vt if vt.tzinfo else vt.replace(tzinfo=timezone.utc)
                d_day = (vt_utc + dhaka_offset).date()
                by_day[d_day] = by_day.get(d_day, Decimal("0")) + amt
        en_days = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
        bn_days = ("সোম", "মঙ্গল", "বুধ", "বৃহঃ", "শুক্র", "শনি", "রবি")
        series = [
            {
                "date": d.isoformat(),
                "day_en": en_days[d.weekday()],
                "day_bn": bn_days[d.weekday()],
                "amount_usdt": f"{by_day.get(d, Decimal('0')):.2f}",
            }
            for d in day_dates
        ]
        return {
            "total_revenue_usdt": f"{total_rev:.2f}",
            "revenue_last_7_days": series,
        }

    async def create_channel_admin_application(
        self,
        *,
        user_id: int,
        username: str,
        channel_link: str,
        subs: int,
        contact_username: str | None = None,
        canonical_channel_key: str | None = None,
        member_count_at_submit: int | None = None,
        checked_at: datetime | None = None,
    ) -> dict[str, Any]:
        uid = int(user_id)
        if uid not in self.store.users:
            await self.upsert_user(uid, username)
        clean_key = (canonical_channel_key or "").strip().lower() or None
        if clean_key:
            for existing in self.store.channel_admin_applications.values():
                if (
                    existing.get("canonical_channel_key") == clean_key
                    and existing.get("status") in ("pending", "approved")
                    and existing.get("released_at") is None
                    and not existing.get("is_legacy_duplicate", False)
                ):
                    raise ValueError("unique_violation:uq_channel_apps_canonical_active")
        app_id = str(uuid.uuid4())
        eff_subs = int(member_count_at_submit if member_count_at_submit is not None else subs)
        eff_checked = checked_at or datetime.now(timezone.utc)
        clean_contact = (contact_username or "").strip().lstrip("@").lower() or None
        row = {
            "id": app_id,
            "user_id": uid,
            "username": (username or "").lstrip("@"),
            "contact_username": clean_contact,
            "channel_link": channel_link.strip(),
            "canonical_channel_key": clean_key,
            "subs": eff_subs,
            "member_count_at_submit": eff_subs,
            "checked_at": eff_checked,
            "status": "pending",
            "review_note": None,
            "reviewed_by": None,
            "reviewed_at": None,
            "released_by": None,
            "released_at": None,
            "is_legacy_duplicate": False,
            "created_at": datetime.now(timezone.utc),
        }
        self.store.channel_admin_applications[app_id] = row
        return copy.deepcopy(row)

    async def get_active_channel_application_by_key(
        self, canonical_channel_key: str, *, exclude_app_id: str | None = None
    ) -> dict[str, Any] | None:
        key = str(canonical_channel_key or "").strip().lower()
        if not key:
            return None
        matches = [
            r
            for r in self.store.channel_admin_applications.values()
            if r.get("canonical_channel_key") == key
            and r.get("status") in ("pending", "approved")
            and r.get("released_at") is None
            and (exclude_app_id is None or str(r["id"]) != str(exclude_app_id))
        ]
        if not matches:
            return None
        matches.sort(key=lambda r: r["created_at"])
        return copy.deepcopy(matches[0])

    async def get_latest_rejected_channel_application(
        self, user_id: int, canonical_channel_key: str
    ) -> dict[str, Any] | None:
        key = str(canonical_channel_key or "").strip().lower()
        if not key:
            return None
        matches = [
            r
            for r in self.store.channel_admin_applications.values()
            if int(r["user_id"]) == int(user_id)
            and r.get("canonical_channel_key") == key
            and r.get("status") == "rejected"
        ]
        if not matches:
            return None
        matches.sort(key=lambda r: r.get("reviewed_at") or r["created_at"], reverse=True)
        return copy.deepcopy(matches[0])

    async def release_channel_admin_application(
        self, app_id: str, *, released_by: int
    ) -> dict[str, Any] | None:
        row = self.store.channel_admin_applications.get(str(app_id))
        if not row:
            return None
        row["released_by"] = int(released_by)
        row["released_at"] = datetime.now(timezone.utc)
        return copy.deepcopy(row)

    async def release_user_active_channel_applications(
        self,
        user_id: int,
        *,
        released_by: int,
        reason: str | None = None,
    ) -> list[dict[str, Any]]:
        uid = int(user_id)
        clean_reason = (reason or "").strip() or None
        released: list[dict[str, Any]] = []
        now_dt = datetime.now(timezone.utc)
        for row in self.store.channel_admin_applications.values():
            if (
                int(row["user_id"]) == uid
                and row.get("status") in ("pending", "approved")
                and row.get("released_at") is None
            ):
                row["released_by"] = int(released_by)
                row["released_at"] = now_dt
                if clean_reason:
                    row["review_note"] = clean_reason
                released.append(copy.deepcopy(row))
        return released

    async def update_channel_application_member_count(
        self, app_id: str, *, member_count: int, checked_at: datetime | None = None
    ) -> dict[str, Any] | None:
        row = self.store.channel_admin_applications.get(str(app_id))
        if not row:
            return None
        row["subs"] = int(member_count)
        if row.get("member_count_at_submit") is None:
            row["member_count_at_submit"] = int(member_count)
        row["checked_at"] = checked_at or datetime.now(timezone.utc)
        return copy.deepcopy(row)

    async def list_duplicate_channel_applications(self) -> list[dict[str, Any]]:
        by_key: dict[str, list[dict[str, Any]]] = {}
        for r in self.store.channel_admin_applications.values():
            k = r.get("canonical_channel_key")
            if k and r.get("status") in ("pending", "approved") and r.get("released_at") is None:
                by_key.setdefault(k, []).append(r)
        out: list[dict[str, Any]] = []
        for k, rows in sorted(by_key.items()):
            if len(rows) > 1:
                rows.sort(key=lambda x: x["created_at"])
                out.extend(copy.deepcopy(rows))
        return out

    async def get_gift_by_request_id(self, request_id: str) -> dict[str, Any] | None:
        rid = str(request_id or "").strip()
        if not rid:
            return None
        for r in self.store.premium_gift_log:
            if r.get("request_id") == rid:
                return copy.deepcopy(r)
        return None

    async def insert_gift_log(
        self,
        *,
        request_id: str | None,
        admin_id: int,
        target_user_id: int,
        days: int,
        old_expires_at: datetime | None,
        new_expires_at: datetime,
        notification_delivered: bool,
    ) -> dict[str, Any]:
        rid = str(request_id or "").strip() or None
        if rid:
            for existing in self.store.premium_gift_log:
                if existing.get("request_id") == rid:
                    raise ValueError("unique_violation:premium_gift_log_request_id_key")
        row = {
            "id": str(uuid.uuid4()),
            "request_id": rid,
            "admin_id": int(admin_id),
            "target_user_id": int(target_user_id),
            "days": int(days),
            "old_expires_at": old_expires_at,
            "new_expires_at": new_expires_at,
            "notification_delivered": bool(notification_delivered),
            "created_at": datetime.now(timezone.utc),
        }
        self.store.premium_gift_log.append(row)
        return copy.deepcopy(row)

    async def list_all_bot_users(
        self,
        *,
        search: str | None = None,
        status_filter: str = "all",
        limit: int = 50,
        offset: int = 0,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        now_dt = now_utc or datetime.now(timezone.utc)
        q_clean = (search or "").strip().lstrip("@").lower()
        sf = str(status_filter or "all").strip().lower()
        all_rows: list[dict[str, Any]] = []
        active_all = 0
        for uid, u in self.store.users.items():
            sub = self.store.subscriptions.get(uid)
            adm = self.store.admins.get(uid)
            is_active = False
            if sub and sub.get("status") == "active":
                if sub.get("unlimited"):
                    is_active = True
                else:
                    exp = sub.get("expires_at")
                    if isinstance(exp, datetime):
                        exp_u = exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)
                        if exp_u > now_dt:
                            is_active = True
            if is_active:
                active_all += 1
            all_rows.append(
                {
                    "user_id": int(uid),
                    "username": u.get("username"),
                    "first_name": u.get("first_name"),
                    "last_name": u.get("last_name"),
                    "language": u.get("language") or "en",
                    "is_blocked": bool(u.get("is_blocked", False)),
                    "created_at": u.get("created_at"),
                    "last_seen_at": u.get("last_seen_at"),
                    "admin_role": (adm or {}).get("role"),
                    "plan": (sub or {}).get("plan"),
                    "starts_at": (sub or {}).get("starts_at"),
                    "expires_at": (sub or {}).get("expires_at"),
                    "unlimited": bool((sub or {}).get("unlimited", False)),
                    "source": (sub or {}).get("source"),
                    "sub_status": (sub or {}).get("status"),
                    "_is_active": is_active,
                    "_has_sub": sub is not None,
                }
            )
        all_rows.sort(
            key=lambda r: (
                r["created_at"].timestamp() if isinstance(r.get("created_at"), datetime) else 0.0,
                r["user_id"],
            ),
            reverse=True,
        )
        filtered = all_rows
        if q_clean:
            def _matches(r: dict[str, Any]) -> bool:
                uname = (r.get("username") or "").lower()
                fn = (r.get("first_name") or "").lower()
                ln = (r.get("last_name") or "").lower()
                full = f"{fn} {ln}".strip()
                return (
                    q_clean in uname
                    or q_clean in fn
                    or q_clean in ln
                    or q_clean in full
                    or q_clean in str(r["user_id"])
                )
            filtered = [r for r in filtered if _matches(r)]
        if sf == "active":
            filtered = [r for r in filtered if r["_is_active"]]
        elif sf == "free":
            filtered = [r for r in filtered if not r["_is_active"]]
        elif sf == "expired":
            filtered = [r for r in filtered if r["_has_sub"] and not r["_is_active"]]

        total_all = len(all_rows)
        filtered_total = len(filtered)
        page_rows = filtered[max(0, int(offset)) : max(0, int(offset)) + max(1, min(int(limit), 500))]
        for r in page_rows:
            r.pop("_is_active", None)
            r.pop("_has_sub", None)
        return {
            "total": total_all,
            "active_total": active_all,
            "free_total": total_all - active_all,
            "filtered_total": filtered_total,
            "users": copy.deepcopy(page_rows),
        }

    async def get_channel_admin_application(self, app_id: str) -> dict[str, Any] | None:
        row = self.store.channel_admin_applications.get(str(app_id))
        return copy.deepcopy(row) if row else None

    async def get_latest_channel_admin_application_for_user(self, user_id: int) -> dict[str, Any] | None:
        uid = int(user_id)
        matches = [
            r for r in self.store.channel_admin_applications.values() if int(r["user_id"]) == uid
        ]
        if not matches:
            return None
        matches.sort(key=lambda r: r["created_at"], reverse=True)
        return copy.deepcopy(matches[0])

    async def list_channel_admin_applications(
        self, *, status: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        rows = list(self.store.channel_admin_applications.values())
        if status:
            rows = [r for r in rows if r["status"] == status]
        rows.sort(key=lambda r: (0 if r["status"] == "pending" else 1, -r["created_at"].timestamp()))
        return copy.deepcopy(rows[:limit])

    async def update_channel_admin_application_status(
        self,
        app_id: str,
        *,
        status: str,
        reviewed_by: int,
        review_note: str | None = None,
    ) -> dict[str, Any] | None:
        row = self.store.channel_admin_applications.get(str(app_id))
        if not row:
            return None
        row["status"] = status
        row["reviewed_by"] = int(reviewed_by)
        row["review_note"] = review_note
        row["reviewed_at"] = datetime.now(timezone.utc)
        return copy.deepcopy(row)

    async def get_all_premium_settings(self) -> dict[str, Any]:
        return copy.deepcopy(self.store.premium_settings)

    async def set_premium_setting(self, key: str, value: Any, *, updated_by: int | None = None) -> None:
        self.store.premium_settings[str(key)] = copy.deepcopy(value)

    async def get_all_feature_flags(self) -> dict[str, bool]:
        return dict(self.store.feature_flags)

    async def set_feature_flag(self, feature: str, is_free: bool, *, updated_by: int | None = None) -> None:
        self.store.feature_flags[str(feature)] = bool(is_free)

    async def list_non_premium_broadcast_targets(
        self, *, now_utc: datetime | None = None
    ) -> list[dict[str, Any]]:
        now_dt = now_utc or datetime.now(timezone.utc)
        out: list[dict[str, Any]] = []
        for uid, u in sorted(self.store.users.items()):
            if uid in self.store.admins:
                continue
            sub = self.store.subscriptions.get(uid)
            is_prem = False
            if sub and sub.get("status") == "active":
                if sub.get("unlimited"):
                    is_prem = True
                else:
                    exp = sub.get("expires_at")
                    if isinstance(exp, datetime):
                        exp_utc = exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)
                        if exp_utc > now_dt:
                            is_prem = True
            if is_prem:
                continue
            out.append(
                {
                    "id": int(uid),
                    "username": u.get("username"),
                    "language": u.get("language") or "en",
                    "notifications_on": bool(u.get("notifications_on", True)),
                    "is_blocked": bool(u.get("is_blocked", False)),
                }
            )
        return out

    async def count_non_premium_affected_users(
        self, *, now_utc: datetime | None = None
    ) -> int:
        targets = await self.list_non_premium_broadcast_targets(now_utc=now_utc)
        return sum(1 for u in targets if not u.get("is_blocked", False))

    # ------------------------------------------------------------------
    # Tools / Alerts / Details (v2.1.0 in-memory mirror)
    # ------------------------------------------------------------------
    async def upsert_alpha_tokens(
        self, tokens: list[dict[str, Any]], *, now_utc: datetime | None = None
    ) -> int:
        ts = now_utc or datetime.now(timezone.utc)
        if not tokens:
            return 0
        seen: set[str] = set()
        for tk in tokens:
            tid = str(tk.get("token_id") or "").strip()
            if not tid:
                continue
            seen.add(tid)
            prev = self.store.alpha_tokens.get(tid, {})
            merged = dict(prev)
            merged.update(copy.deepcopy(tk))
            merged["token_id"] = tid
            merged["offline"] = bool(tk.get("offline", False))
            merged["offsell"] = bool(tk.get("offsell", False))
            merged["online_tge"] = bool(tk.get("online_tge", False))
            merged["online_airdrop"] = bool(tk.get("online_airdrop", False))
            merged["last_seen_at"] = ts
            merged["raw_updated_at"] = ts
            self.store.alpha_tokens[tid] = merged
        for tid, row in self.store.alpha_tokens.items():
            if tid not in seen and not row.get("offline", False):
                row["offline"] = True
                row["raw_updated_at"] = ts
        return len(seen)

    async def get_alpha_token(self, token_id: str) -> dict[str, Any] | None:
        row = self.store.alpha_tokens.get(str(token_id))
        return copy.deepcopy(row) if row else None

    async def list_alpha_tokens(self, *, include_offline: bool = True) -> list[dict[str, Any]]:
        rows = [
            copy.deepcopy(r)
            for r in self.store.alpha_tokens.values()
            if include_offline or not r.get("offline", False)
        ]
        rows.sort(
            key=lambda r: (Decimal(str(r.get("volume_24h") or 0)), str(r.get("symbol") or "")),
            reverse=True,
        )
        return rows

    async def get_market_cache(self, cache_key: str) -> dict[str, Any] | None:
        row = self.store.market_cache.get(str(cache_key))
        return copy.deepcopy(row) if row else None

    async def set_market_cache(
        self,
        cache_key: str,
        payload: Any,
        *,
        source: str,
        ttl_seconds: int,
        now_utc: datetime | None = None,
    ) -> None:
        now_dt = now_utc or datetime.now(timezone.utc)
        self.store.market_cache[str(cache_key)] = {
            "cache_key": str(cache_key),
            "payload": copy.deepcopy(payload),
            "source": str(source),
            "fetched_at": now_dt,
            "expires_at": now_dt + timedelta(seconds=max(1, int(ttl_seconds))),
        }

    async def get_coingecko_id_map(self, token_id: str) -> dict[str, Any] | None:
        row = self.store.coingecko_id_map.get(str(token_id))
        return copy.deepcopy(row) if row else None

    async def upsert_coingecko_id_map(
        self,
        *,
        token_id: str,
        symbol: str,
        contract_address: str | None,
        coingecko_id: str | None,
        match_method: str,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        ts = now_utc or datetime.now(timezone.utc)
        row = {
            "token_id": str(token_id),
            "symbol": str(symbol or ""),
            "contract_address": contract_address,
            "coingecko_id": coingecko_id,
            "match_method": str(match_method),
            "verified_at": ts,
        }
        self.store.coingecko_id_map[str(token_id)] = row
        return copy.deepcopy(row)

    async def get_user_alert_settings(self, user_id: int) -> dict[str, Any]:
        row = self.store.user_alert_settings.get(int(user_id))
        if row:
            return copy.deepcopy(row)
        return {
            "user_id": int(user_id),
            "price_alert_enabled": False,
            "whale_alert_enabled": False,
            "spike_alert_enabled": False,
            "initialized": False,
            "updated_at": None,
        }

    async def upsert_user_alert_settings(
        self,
        user_id: int,
        *,
        price_alert_enabled: bool | None = None,
        whale_alert_enabled: bool | None = None,
        spike_alert_enabled: bool | None = None,
        initialized: bool | None = None,
    ) -> dict[str, Any]:
        cur_cfg = await self.get_user_alert_settings(user_id)
        row = {
            "user_id": int(user_id),
            "price_alert_enabled": cur_cfg["price_alert_enabled"] if price_alert_enabled is None else bool(price_alert_enabled),
            "whale_alert_enabled": cur_cfg["whale_alert_enabled"] if whale_alert_enabled is None else bool(whale_alert_enabled),
            "spike_alert_enabled": cur_cfg["spike_alert_enabled"] if spike_alert_enabled is None else bool(spike_alert_enabled),
            "initialized": cur_cfg.get("initialized", False) if initialized is None else bool(initialized),
            "updated_at": datetime.now(timezone.utc),
        }
        self.store.user_alert_settings[int(user_id)] = row
        return copy.deepcopy(row)

    async def create_price_alert(
        self,
        *,
        user_id: int,
        token_id: str,
        symbol: str,
        direction: str,
        target_price: Decimal,
        repeat_mode: bool = False,
        last_checked_price: Decimal | None = None,
        registry_id: str | None = None,
        coingecko_id: str | None = None,
        contract_address: str | None = None,
        chain_id: str | None = None,
        alpha_id: str | None = None,
        spot_base: str | None = None,
        venue_hint: str | None = None,
    ) -> dict[str, Any]:
        aid = str(uuid.uuid4())
        row = {
            "id": aid,
            "user_id": int(user_id),
            "token_id": str(token_id),
            "symbol": str(symbol),
            "direction": str(direction),
            "target_price": Decimal(str(target_price)),
            "repeat_mode": bool(repeat_mode),
            "armed": True,
            "enabled": True,
            "created_at": datetime.now(timezone.utc),
            "triggered_at": None,
            "last_checked_price": Decimal(str(last_checked_price)) if last_checked_price is not None else None,
            "dedup_key": None,
            "registry_id": registry_id or str(token_id),
            "coingecko_id": coingecko_id,
            "contract_address": contract_address,
            "chain_id": chain_id,
            "alpha_id": alpha_id,
            "spot_base": spot_base,
            "venue_hint": venue_hint,
        }
        self.store.price_alerts[aid] = row
        return copy.deepcopy(row)

    async def list_price_alerts(
        self, *, user_id: int | None = None, enabled_only: bool = False
    ) -> list[dict[str, Any]]:
        out = [
            copy.deepcopy(r)
            for r in self.store.price_alerts.values()
            if (user_id is None or int(r["user_id"]) == int(user_id))
            and (not enabled_only or r.get("enabled", False))
        ]
        out.sort(key=lambda r: r["created_at"], reverse=True)
        return out

    async def get_price_alert(self, alert_id: str) -> dict[str, Any] | None:
        row = self.store.price_alerts.get(str(alert_id))
        return copy.deepcopy(row) if row else None

    async def update_price_alert(
        self,
        alert_id: str,
        *,
        target_price: Decimal | None = None,
        enabled: bool | None = None,
        armed: bool | None = None,
        triggered_at: Any = _TEST_UNSET,
        last_checked_price: Any = _TEST_UNSET,
        dedup_key: Any = _TEST_UNSET,
    ) -> dict[str, Any] | None:
        row = self.store.price_alerts.get(str(alert_id))
        if not row:
            return None
        if target_price is not None:
            row["target_price"] = Decimal(str(target_price))
        if enabled is not None:
            row["enabled"] = bool(enabled)
        if armed is not None:
            row["armed"] = bool(armed)
        if triggered_at is not _TEST_UNSET:
            row["triggered_at"] = triggered_at
        if last_checked_price is not _TEST_UNSET:
            row["last_checked_price"] = Decimal(str(last_checked_price)) if last_checked_price is not None else None
        if dedup_key is not _TEST_UNSET:
            row["dedup_key"] = dedup_key
        return copy.deepcopy(row)

    async def delete_price_alert(self, alert_id: str, *, user_id: int | None = None) -> bool:
        row = self.store.price_alerts.get(str(alert_id))
        if not row:
            return False
        if user_id is not None and int(row["user_id"]) != int(user_id):
            return False
        del self.store.price_alerts[str(alert_id)]
        return True

    async def create_whale_alert(
        self,
        *,
        user_id: int,
        token_id: str | None,
        symbol: str,
        min_amount_usdt: Decimal,
        side: str = "both",
        registry_id: str | None = None,
        coingecko_id: str | None = None,
        contract_address: str | None = None,
        chain_id: str | None = None,
        alpha_id: str | None = None,
        spot_base: str | None = None,
        venue_hint: str | None = None,
        tokens_json: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        aid = str(uuid.uuid4())
        init_tokens = copy.deepcopy(tokens_json) if tokens_json is not None else (
            [
                {
                    "token_id": str(token_id),
                    "registry_id": str(registry_id or token_id),
                    "symbol": str(symbol),
                    "coingecko_id": coingecko_id,
                    "contract_address": contract_address,
                    "chain_id": chain_id,
                    "alpha_id": alpha_id,
                    "spot_base": spot_base,
                    "venue_hint": venue_hint,
                }
            ]
            if token_id
            else []
        )
        row = {
            "id": aid,
            "user_id": int(user_id),
            "token_id": token_id,
            "symbol": str(symbol),
            "min_amount_usdt": Decimal(str(min_amount_usdt)),
            "side": str(side),
            "enabled": True,
            "last_fired_at": None,
            "pending_count": 0,
            "created_at": datetime.now(timezone.utc),
            "registry_id": registry_id or token_id,
            "coingecko_id": coingecko_id,
            "contract_address": contract_address,
            "chain_id": chain_id,
            "alpha_id": alpha_id,
            "spot_base": spot_base,
            "venue_hint": venue_hint,
            "tokens_json": init_tokens,
        }
        self.store.whale_alerts[aid] = row
        return copy.deepcopy(row)

    async def list_whale_alerts(
        self, *, user_id: int | None = None, enabled_only: bool = False
    ) -> list[dict[str, Any]]:
        out = [
            copy.deepcopy(r)
            for r in self.store.whale_alerts.values()
            if (user_id is None or int(r["user_id"]) == int(user_id))
            and (not enabled_only or r.get("enabled", False))
        ]
        out.sort(key=lambda r: r["created_at"], reverse=True)
        return out

    async def get_whale_alert(self, alert_id: str) -> dict[str, Any] | None:
        row = self.store.whale_alerts.get(str(alert_id))
        return copy.deepcopy(row) if row else None

    async def update_whale_alert(
        self,
        alert_id: str,
        *,
        min_amount_usdt: Decimal | None = None,
        side: str | None = None,
        enabled: bool | None = None,
        last_fired_at: Any = _TEST_UNSET,
        pending_count: int | None = None,
        token_id: Any = _TEST_UNSET,
        symbol: str | None = None,
        registry_id: Any = _TEST_UNSET,
        tokens_json: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        row = self.store.whale_alerts.get(str(alert_id))
        if not row:
            return None
        if min_amount_usdt is not None:
            row["min_amount_usdt"] = Decimal(str(min_amount_usdt))
        if side is not None:
            row["side"] = str(side)
        if enabled is not None:
            row["enabled"] = bool(enabled)
        if last_fired_at is not _TEST_UNSET:
            row["last_fired_at"] = last_fired_at
        if pending_count is not None:
            row["pending_count"] = int(pending_count)
        if token_id is not _TEST_UNSET:
            row["token_id"] = token_id
        if symbol is not None:
            row["symbol"] = str(symbol)
        if registry_id is not _TEST_UNSET:
            row["registry_id"] = registry_id
        if tokens_json is not None:
            row["tokens_json"] = copy.deepcopy(tokens_json)
        return copy.deepcopy(row)

    async def delete_whale_alert(self, alert_id: str, *, user_id: int | None = None) -> bool:
        row = self.store.whale_alerts.get(str(alert_id))
        if not row:
            return False
        if user_id is not None and int(row["user_id"]) != int(user_id):
            return False
        del self.store.whale_alerts[str(alert_id)]
        return True

    async def mark_whale_trade_seen(self, token_id: str, aggregate_trade_id: int) -> bool:
        k = (str(token_id), int(aggregate_trade_id))
        if k in self.store.whale_seen_trades:
            return False
        self.store.whale_seen_trades.add(k)
        return True

    async def mark_whale_trades_seen_batch(
        self, token_id: str, aggregate_trade_ids: list[int]
    ) -> set[int]:
        fresh: set[int] = set()
        for aid in aggregate_trade_ids:
            if await self.mark_whale_trade_seen(token_id, int(aid)):
                fresh.add(int(aid))
        return fresh

    async def mark_whale_trade_keys_seen_batch(
        self, token_key: str, trade_keys: list[str]
    ) -> set[str]:
        fresh: set[str] = set()
        for tk_key in trade_keys:
            ks = str(tk_key).strip()
            if not ks:
                continue
            k = (str(token_key), ks)
            if k not in self.store.whale_seen_trade_keys:
                self.store.whale_seen_trade_keys.add(k)
                fresh.add(ks)
        return fresh

    async def save_market_snapshot(
        self,
        snapshot_key: str,
        payload_json: Any,
        *,
        item_count: int = 0,
        fetched_at: datetime | None = None,
    ) -> None:
        ts = fetched_at or datetime.now(timezone.utc)
        self.store.market_snapshot_cache[str(snapshot_key)] = {
            "snapshot_key": str(snapshot_key),
            "payload_json": copy.deepcopy(payload_json),
            "item_count": int(item_count),
            "fetched_at": ts,
        }

    async def load_market_snapshot(self, snapshot_key: str) -> dict[str, Any] | None:
        row = self.store.market_snapshot_cache.get(str(snapshot_key))
        return copy.deepcopy(row) if row else None

    async def migrate_legacy_alert_identities(self, registry_snapshot: Any) -> int:
        if registry_snapshot is None:
            return 0
        updated = 0
        for d in (self.store.price_alerts, self.store.whale_alerts, self.store.spike_alerts):
            for r in d.values():
                if not r.get("registry_id"):
                    tid = str(r.get("token_id") or "").strip()
                    tk = registry_snapshot.lookup(tid) if tid else None
                    if tk is not None:
                        r["registry_id"] = str(tk.get("registry_id") or tid)
                        if not r.get("coingecko_id"):
                            r["coingecko_id"] = tk.get("coingecko_id")
                        if not r.get("contract_address"):
                            r["contract_address"] = tk.get("contract_address")
                        if not r.get("chain_id"):
                            r["chain_id"] = tk.get("chain_id")
                        if not r.get("alpha_id"):
                            r["alpha_id"] = tk.get("alpha_id")
                        if not r.get("spot_base"):
                            r["spot_base"] = tk.get("spot_base")
                        updated += 1
        return updated

    async def get_users_map(self, user_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
        out: dict[int, dict[str, Any]] = {}
        for uid in user_ids:
            u_int = int(uid)
            u = self.store.users.get(u_int)
            if u is not None:
                out[u_int] = copy.deepcopy(u)
        return out

    async def get_user_alert_settings_map(self, user_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
        out: dict[int, dict[str, Any]] = {}
        for uid in user_ids:
            u_int = int(uid)
            row = self.store.user_alert_settings.get(u_int)
            if row:
                out[u_int] = copy.deepcopy(row)
            else:
                out[u_int] = {
                    "user_id": u_int,
                    "price_alert_enabled": False,
                    "whale_alert_enabled": False,
                    "spike_alert_enabled": False,
                    "initialized": False,
                    "updated_at": None,
                }
        return out

    async def get_active_subscriptions_map(
        self, user_ids: Iterable[int], *, now_utc: datetime | None = None
    ) -> dict[int, dict[str, Any]]:
        now_dt = now_utc or datetime.now(timezone.utc)
        out: dict[int, dict[str, Any]] = {}
        for uid in user_ids:
            u_int = int(uid)
            sub = self.store.subscriptions.get(u_int)
            if sub and sub.get("status") == "active":
                exp = sub.get("expires_at")
                if sub.get("unlimited") or (isinstance(exp, datetime) and exp > now_dt):
                    out[u_int] = copy.deepcopy(sub)
        return out

    async def bulk_update_price_alert_checked(
        self, updates: list[tuple[str, Decimal]]
    ) -> int:
        for aid, p in updates:
            row = self.store.price_alerts.get(str(aid))
            if row is not None:
                row["last_checked_price"] = Decimal(str(p))
        return len(updates)

    async def create_spike_alert(
        self,
        *,
        user_id: int,
        token_id: str | None,
        symbol: str,
        min_percent: Decimal,
        window_minutes: int = 60,
        min_volume_multiple: Decimal = Decimal("1"),
        direction: str = "both",
        registry_id: str | None = None,
        coingecko_id: str | None = None,
        contract_address: str | None = None,
        chain_id: str | None = None,
        alpha_id: str | None = None,
        spot_base: str | None = None,
        venue_hint: str | None = None,
    ) -> dict[str, Any]:
        aid = str(uuid.uuid4())
        row = {
            "id": aid,
            "user_id": int(user_id),
            "token_id": token_id,
            "symbol": str(symbol),
            "min_percent": Decimal(str(min_percent)),
            "window_minutes": int(window_minutes),
            "min_volume_multiple": Decimal(str(min_volume_multiple)),
            "direction": str(direction),
            "enabled": True,
            "last_fired_at": None,
            "created_at": datetime.now(timezone.utc),
            "registry_id": registry_id or token_id,
            "coingecko_id": coingecko_id,
            "contract_address": contract_address,
            "chain_id": chain_id,
            "alpha_id": alpha_id,
            "spot_base": spot_base,
            "venue_hint": venue_hint,
        }
        self.store.spike_alerts[aid] = row
        return copy.deepcopy(row)

    async def list_spike_alerts(
        self, *, user_id: int | None = None, enabled_only: bool = False
    ) -> list[dict[str, Any]]:
        out = [
            copy.deepcopy(r)
            for r in self.store.spike_alerts.values()
            if (user_id is None or int(r["user_id"]) == int(user_id))
            and (not enabled_only or r.get("enabled", False))
        ]
        out.sort(key=lambda r: r["created_at"], reverse=True)
        return out

    async def get_spike_alert(self, alert_id: str) -> dict[str, Any] | None:
        row = self.store.spike_alerts.get(str(alert_id))
        return copy.deepcopy(row) if row else None

    async def update_spike_alert(
        self,
        alert_id: str,
        *,
        min_percent: Decimal | None = None,
        window_minutes: int | None = None,
        min_volume_multiple: Decimal | None = None,
        direction: str | None = None,
        enabled: bool | None = None,
        last_fired_at: Any = _TEST_UNSET,
    ) -> dict[str, Any] | None:
        row = self.store.spike_alerts.get(str(alert_id))
        if not row:
            return None
        if min_percent is not None:
            row["min_percent"] = Decimal(str(min_percent))
        if window_minutes is not None:
            row["window_minutes"] = int(window_minutes)
        if min_volume_multiple is not None:
            row["min_volume_multiple"] = Decimal(str(min_volume_multiple))
        if direction is not None:
            row["direction"] = str(direction)
        if enabled is not None:
            row["enabled"] = bool(enabled)
        if last_fired_at is not _TEST_UNSET:
            row["last_fired_at"] = last_fired_at
        return copy.deepcopy(row)

    async def delete_spike_alert(self, alert_id: str, *, user_id: int | None = None) -> bool:
        row = self.store.spike_alerts.get(str(alert_id))
        if not row:
            return False
        if user_id is not None and int(row["user_id"]) != int(user_id):
            return False
        del self.store.spike_alerts[str(alert_id)]
        return True

    async def upsert_unlock_reminder(
        self,
        *,
        user_id: int,
        curated_id: str,
        symbol: str,
        unlock_at: datetime,
    ) -> dict[str, Any]:
        dkey = f"unlock:{int(user_id)}:{str(curated_id)}:{int(unlock_at.timestamp())}"
        for r in self.store.unlock_reminders.values():
            if r.get("dedup_key") == dkey:
                r["enabled"] = True
                return copy.deepcopy(r)
        rid = str(uuid.uuid4())
        row = {
            "id": rid,
            "user_id": int(user_id),
            "curated_id": str(curated_id),
            "symbol": str(symbol),
            "unlock_at": unlock_at,
            "enabled": True,
            "fired_at": None,
            "dedup_key": dkey,
            "created_at": datetime.now(timezone.utc),
        }
        self.store.unlock_reminders[rid] = row
        return copy.deepcopy(row)

    async def list_pending_unlock_reminders(self) -> list[dict[str, Any]]:
        out = [
            copy.deepcopy(r)
            for r in self.store.unlock_reminders.values()
            if r.get("enabled", False) and r.get("fired_at") is None
        ]
        out.sort(key=lambda r: r["unlock_at"])
        return out

    async def mark_unlock_reminder_fired(self, reminder_id: str, *, fired_at: datetime) -> None:
        row = self.store.unlock_reminders.get(str(reminder_id))
        if row:
            row["fired_at"] = fired_at
            row["enabled"] = False

    async def has_alert_delivery(self, dedup_key: str) -> bool:
        return str(dedup_key) in self.store.alert_deliveries

    async def record_alert_delivery(
        self,
        *,
        user_id: int,
        alert_type: str,
        dedup_key: str,
        payload_summary: str,
        delivery_status: str = "sent",
        error_class: str | None = None,
    ) -> bool:
        dk = str(dedup_key)
        if dk in self.store.alert_deliveries:
            return False
        self.store.alert_deliveries[dk] = {
            "id": len(self.store.alert_deliveries) + 1,
            "user_id": int(user_id),
            "alert_type": str(alert_type),
            "dedup_key": dk,
            "payload_summary": str(payload_summary)[:400],
            "sent_at": datetime.now(timezone.utc),
            "delivery_status": str(delivery_status),
            "error_class": error_class,
        }
        return True

    async def claim_alert_delivery(
        self,
        *,
        user_id: int,
        alert_type: str,
        dedup_key: str,
        payload_summary: str,
    ) -> bool:
        return await self.record_alert_delivery(
            user_id=user_id,
            alert_type=alert_type,
            dedup_key=dedup_key,
            payload_summary=payload_summary,
            delivery_status="claimed",
        )

    async def finalize_alert_delivery(
        self,
        dedup_key: str,
        *,
        delivery_status: str,
        error_class: str | None = None,
    ) -> None:
        row = self.store.alert_deliveries.get(str(dedup_key))
        if row is not None:
            row["delivery_status"] = str(delivery_status)
            row["error_class"] = error_class
            row["sent_at"] = datetime.now(timezone.utc)

    async def get_alerts_overview_stats(self, *, now_utc: datetime | None = None) -> dict[str, int]:
        now_dt = now_utc or datetime.now(timezone.utc)
        since_24h = now_dt - timedelta(hours=24)
        p_u = sum(1 for r in self.store.user_alert_settings.values() if r.get("price_alert_enabled"))
        w_u = sum(1 for r in self.store.user_alert_settings.values() if r.get("whale_alert_enabled"))
        s_u = sum(1 for r in self.store.user_alert_settings.values() if r.get("spike_alert_enabled"))
        sent_24 = sum(
            1
            for r in self.store.alert_deliveries.values()
            if r.get("delivery_status") == "sent" and r["sent_at"] >= since_24h
        )
        fail_24 = sum(
            1
            for r in self.store.alert_deliveries.values()
            if r.get("delivery_status") in ("failed", "blocked") and r["sent_at"] >= since_24h
        )
        return {
            "price_users": p_u,
            "whale_users": w_u,
            "spike_users": s_u,
            "sent_24h": sent_24,
            "failed_24h": fail_24,
        }

    async def create_curated_detail(
        self,
        *,
        kind: str,
        symbol: str,
        token_name: str,
        title_bn: str,
        title_en: str,
        body_json: dict[str, Any],
        source_url: str | None,
        starts_at: datetime | None = None,
        ends_at: datetime | None = None,
        published: bool = False,
        created_by: int | None = None,
        registry_id: str | None = None,
        coingecko_id: str | None = None,
        contract_address: str | None = None,
        chain_id: str | None = None,
    ) -> dict[str, Any]:
        cid = str(uuid.uuid4())
        now_dt = datetime.now(timezone.utc)
        row = {
            "id": cid,
            "kind": str(kind),
            "symbol": str(symbol).strip().upper(),
            "token_name": str(token_name or "").strip(),
            "title_bn": str(title_bn or "").strip(),
            "title_en": str(title_en or "").strip(),
            "body_json": copy.deepcopy(body_json or {}),
            "source_url": (source_url or "").strip() or None,
            "starts_at": starts_at,
            "ends_at": ends_at,
            "published": bool(published),
            "created_by": created_by,
            "updated_by": created_by,
            "created_at": now_dt,
            "updated_at": now_dt,
            "registry_id": registry_id,
            "coingecko_id": coingecko_id,
            "contract_address": contract_address,
            "chain_id": chain_id,
        }
        self.store.details_curated[cid] = row
        return copy.deepcopy(row)

    async def update_curated_detail(
        self,
        curated_id: str,
        *,
        title_bn: str | None = None,
        title_en: str | None = None,
        body_json: dict[str, Any] | None = None,
        source_url: Any = _TEST_UNSET,
        starts_at: Any = _TEST_UNSET,
        ends_at: Any = _TEST_UNSET,
        published: bool | None = None,
        updated_by: int | None = None,
    ) -> dict[str, Any] | None:
        row = self.store.details_curated.get(str(curated_id))
        if not row:
            return None
        if title_bn is not None:
            row["title_bn"] = title_bn
        if title_en is not None:
            row["title_en"] = title_en
        if body_json is not None:
            row["body_json"] = copy.deepcopy(body_json)
        if source_url is not _TEST_UNSET:
            row["source_url"] = source_url
        if starts_at is not _TEST_UNSET:
            row["starts_at"] = starts_at
        if ends_at is not _TEST_UNSET:
            row["ends_at"] = ends_at
        if published is not None:
            row["published"] = bool(published)
        if updated_by is not None:
            row["updated_by"] = int(updated_by)
        row["updated_at"] = datetime.now(timezone.utc)
        return copy.deepcopy(row)

    async def get_curated_detail(self, curated_id: str) -> dict[str, Any] | None:
        row = self.store.details_curated.get(str(curated_id))
        return copy.deepcopy(row) if row else None

    async def list_curated_details(
        self,
        *,
        kind: str | None = None,
        symbol: str | None = None,
        registry_id: str | None = None,
        published_only: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        out = [
            copy.deepcopy(r)
            for r in self.store.details_curated.values()
            if (kind is None or r["kind"] == kind)
            and (registry_id is None or str(r.get("registry_id") or "") == str(registry_id).strip())
            and (symbol is None or r["symbol"].lower() == str(symbol).strip().lower())
            and (not published_only or r.get("published", False))
        ]
        out.sort(key=lambda r: (r.get("starts_at") or r["created_at"]), reverse=True)
        return out[:limit]

    async def upsert_provider_key_health(
        self,
        key_slot: int,
        *,
        status: str,
        last_success_at: Any = _TEST_UNSET,
        last_error_at: Any = _TEST_UNSET,
        last_error_class: Any = _TEST_UNSET,
        cooldown_until: Any = _TEST_UNSET,
        credits_used_estimate_this_month: int | None = None,
        month_key: str | None = None,
    ) -> dict[str, Any]:
        slot = int(key_slot)
        existing = await self.get_provider_key_health(slot)
        row = {
            "key_slot": slot,
            "status": str(status),
            "last_success_at": existing["last_success_at"] if last_success_at is _TEST_UNSET else last_success_at,
            "last_error_at": existing["last_error_at"] if last_error_at is _TEST_UNSET else last_error_at,
            "last_error_class": existing["last_error_class"] if last_error_class is _TEST_UNSET else last_error_class,
            "cooldown_until": existing["cooldown_until"] if cooldown_until is _TEST_UNSET else cooldown_until,
            "credits_used_estimate_this_month": (
                existing["credits_used_estimate_this_month"]
                if credits_used_estimate_this_month is None
                else int(credits_used_estimate_this_month)
            ),
            "month_key": existing["month_key"] if month_key is None else str(month_key),
        }
        self.store.provider_key_health[slot] = row
        return copy.deepcopy(row)

    async def get_provider_key_health(self, key_slot: int) -> dict[str, Any]:
        row = self.store.provider_key_health.get(int(key_slot))
        if row:
            return copy.deepcopy(row)
        return {
            "key_slot": int(key_slot),
            "status": "unknown",
            "last_success_at": None,
            "last_error_at": None,
            "last_error_class": None,
            "cooldown_until": None,
            "credits_used_estimate_this_month": 0,
            "month_key": "",
        }

    async def list_provider_key_health(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(v) for _, v in sorted(self.store.provider_key_health.items())]

    def touch_user_last_seen_async(self, user_id: int, *, debounce_seconds: float = 60.0) -> None:
        _ = (user_id, debounce_seconds)

    async def flush_last_seen_updates(self, *, max_batch: int = 500) -> int:
        _ = max_batch
        return 0

    async def get_admin_source_health_bundle(self, *, now_utc: datetime | None = None) -> dict[str, Any]:
        checkers = await self.list_checker_states()
        err_summary = await self.get_error_logs_summary(now_utc=now_utc)
        alerts_stats = await self.get_alerts_overview_stats(now_utc=now_utc)
        cg_keys = await self.list_provider_key_health()
        return {
            "checkers": checkers,
            "error_summary": err_summary,
            "alerts_stats": alerts_stats,
            "cg_keys": cg_keys,
        }

    # --- BME Advisor v2.2.0 InMemory methods ---
    async def get_advisor_settings(self) -> dict[str, Any]:
        return copy.deepcopy(self.store.advisor_settings)

    async def update_advisor_settings(
        self,
        *,
        advisor_enabled: Any = _UNSET,
        daily_brief_hour_dhaka: Any = _UNSET,
        free_daily_limit: Any = _UNSET,
        premium_daily_limit: Any = _UNSET,
        updated_by: int | None = None,
    ) -> dict[str, Any]:
        st = self.store.advisor_settings
        if advisor_enabled is not _UNSET:
            st["advisor_enabled"] = bool(advisor_enabled)
        if daily_brief_hour_dhaka is not _UNSET:
            st["daily_brief_hour_dhaka"] = max(0, min(23, int(daily_brief_hour_dhaka)))
        if free_daily_limit is not _UNSET:
            st["free_daily_limit"] = max(0, min(1000, int(free_daily_limit)))
        if premium_daily_limit is not _UNSET:
            st["premium_daily_limit"] = max(0, min(1000, int(premium_daily_limit)))
        st["updated_by"] = updated_by
        st["updated_at"] = datetime.now(timezone.utc)
        return copy.deepcopy(st)

    async def get_advisor_profile(self, user_id: int) -> dict[str, Any] | None:
        row = self.store.advisor_profiles.get(int(user_id))
        return copy.deepcopy(row) if row is not None else None

    async def upsert_advisor_profile(
        self,
        user_id: int,
        *,
        budget_usdt: Any = _UNSET,
        alpha_points: Any = _UNSET,
        alpha_points_stated_at: Any = _UNSET,
        preferred_category: Any = _UNSET,
        risk_style: Any = _UNSET,
        beginner_mode: Any = _UNSET,
        daily_brief_opt_in: Any = _UNSET,
    ) -> dict[str, Any]:
        uid = int(user_id)
        now_dt = datetime.now(timezone.utc)
        prev = self.store.advisor_profiles.get(uid) or {
            "user_id": uid,
            "budget_usdt": None,
            "alpha_points": None,
            "alpha_points_stated_at": None,
            "preferred_category": None,
            "risk_style": None,
            "beginner_mode": False,
            "daily_brief_opt_in": False,
            "daily_brief_last_sent_date": None,
            "created_at": now_dt,
            "updated_at": now_dt,
        }
        if budget_usdt is not _UNSET:
            prev["budget_usdt"] = budget_usdt
        if alpha_points is not _UNSET:
            prev["alpha_points"] = alpha_points
        if alpha_points_stated_at is not _UNSET:
            prev["alpha_points_stated_at"] = alpha_points_stated_at
        if preferred_category is not _UNSET:
            prev["preferred_category"] = preferred_category
        if risk_style is not _UNSET:
            prev["risk_style"] = risk_style
        if beginner_mode is not _UNSET:
            prev["beginner_mode"] = bool(beginner_mode)
        if daily_brief_opt_in is not _UNSET:
            prev["daily_brief_opt_in"] = bool(daily_brief_opt_in)
        prev["updated_at"] = now_dt
        self.store.advisor_profiles[uid] = prev
        return copy.deepcopy(prev)

    async def delete_advisor_profile_figures(self, user_id: int) -> bool:
        uid = int(user_id)
        row = self.store.advisor_profiles.get(uid)
        if row is not None:
            row["budget_usdt"] = None
            row["alpha_points"] = None
            row["alpha_points_stated_at"] = None
            row["preferred_category"] = None
            row["risk_style"] = None
            row["updated_at"] = datetime.now(timezone.utc)
        return True

    async def get_advisor_daily_usage(self, user_id: int, usage_date_dhaka: Any) -> int:
        row = self.store.advisor_daily_usage.get((int(user_id), usage_date_dhaka))
        return int(row["question_count"]) if row else 0

    async def rollback_advisor_daily_usage(self, user_id: int, usage_date_dhaka: Any) -> int:
        key = (int(user_id), usage_date_dhaka)
        row = self.store.advisor_daily_usage.get(key)
        if not row:
            return 0
        row["question_count"] = max(0, int(row["question_count"]) - 1)
        return int(row["question_count"])

    async def atomic_increment_advisor_daily_usage(
        self, user_id: int, usage_date_dhaka: Any, *, limit: int, premium_at_count: bool
    ) -> tuple[bool, int]:
        key = (int(user_id), usage_date_dhaka)
        row = self.store.advisor_daily_usage.get(key)
        cur = int(row["question_count"]) if row else 0
        if limit <= 0 or cur >= int(limit):
            return False, cur
        new_c = cur + 1
        self.store.advisor_daily_usage[key] = {
            "user_id": int(user_id),
            "usage_date_dhaka": usage_date_dhaka,
            "question_count": new_c,
            "premium_at_count": bool(premium_at_count),
            "limit_applied": int(limit),
            "updated_at": datetime.now(timezone.utc),
        }
        return True, new_c

    async def get_advisor_stats_for_date(self, usage_date_dhaka: Any) -> dict[str, Any]:
        tot = free_q = prem_q = 0
        for (uid, d), row in self.store.advisor_daily_usage.items():
            if d == usage_date_dhaka:
                c = int(row["question_count"])
                tot += c
                if row.get("premium_at_count"):
                    prem_q += c
                else:
                    free_q += c
        briefs = sum(1 for p in self.store.advisor_profiles.values() if p.get("daily_brief_last_sent_date") == usage_date_dhaka)
        return {
            "total_questions": tot,
            "free_questions": free_q,
            "premium_questions": prem_q,
            "active_watches": len(self.store.advisor_watches),
            "briefs_sent_today": briefs,
            "actions_today": len(self.store.advisor_action_log),
        }

    async def get_advisor_context(self, user_id: int, *, now_utc: datetime | None = None) -> dict[str, Any] | None:
        now_dt = now_utc or datetime.now(timezone.utc)
        hit = self.store.advisor_context.get(int(user_id))
        if not hit:
            return None
        exp, ctx_j = hit
        if exp <= now_dt:
            return None
        return copy.deepcopy(ctx_j)

    async def upsert_advisor_context(self, user_id: int, context_json: dict[str, Any], *, expires_at: datetime) -> None:
        self.store.advisor_context[int(user_id)] = (expires_at, copy.deepcopy(context_json))

    async def delete_advisor_context(self, user_id: int) -> None:
        self.store.advisor_context.pop(int(user_id), None)

    async def append_advisor_session_message(
        self,
        user_id: int,
        session_id: str,
        role: str,
        text: str,
        *,
        answer_payload: dict[str, Any] | None = None,
        session_expires_at: datetime | None = None,
    ) -> None:
        exp = session_expires_at or (datetime.now(timezone.utc) + timedelta(minutes=20))
        self.store.advisor_session_messages.append({
            "id": len(self.store.advisor_session_messages) + 1,
            "user_id": int(user_id),
            "session_id": str(session_id),
            "role": str(role),
            "text": str(text)[:2000],
            "answer_payload": copy.deepcopy(answer_payload),
            "created_at": datetime.now(timezone.utc),
            "session_expires_at": exp,
        })

    async def list_advisor_session_messages(
        self, user_id: int, session_id: str, *, now_utc: datetime | None = None
    ) -> list[dict[str, Any]]:
        now_dt = now_utc or datetime.now(timezone.utc)
        return [
            copy.deepcopy(m)
            for m in self.store.advisor_session_messages
            if m["user_id"] == int(user_id) and m["session_id"] == str(session_id) and m["session_expires_at"] > now_dt
        ]

    async def delete_advisor_session(self, user_id: int, session_id: str | None = None) -> int:
        uid = int(user_id)
        before = len(self.store.advisor_session_messages)
        if session_id:
            self.store.advisor_session_messages = [
                m for m in self.store.advisor_session_messages
                if not (m["user_id"] == uid and m["session_id"] == str(session_id))
            ]
        else:
            self.store.advisor_session_messages = [m for m in self.store.advisor_session_messages if m["user_id"] != uid]
        self.store.advisor_context.pop(uid, None)
        for tk in [k for k, v in self.store.advisor_pending_actions.items() if v["user_id"] == uid]:
            self.store.advisor_pending_actions.pop(tk, None)
        return before - len(self.store.advisor_session_messages)

    async def create_advisor_pending_action(
        self,
        *,
        token: str,
        user_id: int,
        surface: str,
        pending_kind: str,
        intent: str,
        parameters: dict[str, Any],
        options_json: list[dict[str, Any]],
        expires_at: datetime,
    ) -> None:
        self.store.advisor_pending_actions[str(token)] = {
            "token": str(token),
            "user_id": int(user_id),
            "surface": str(surface),
            "pending_kind": str(pending_kind),
            "intent": str(intent),
            "parameters": copy.deepcopy(parameters),
            "options_json": copy.deepcopy(options_json),
            "consumed": False,
            "expires_at": expires_at,
            "created_at": datetime.now(timezone.utc),
        }

    async def consume_advisor_pending_action(
        self, token: str, user_id: int, *, surface: str, now_utc: datetime | None = None
    ) -> dict[str, Any] | None:
        now_dt = now_utc or datetime.now(timezone.utc)
        row = self.store.advisor_pending_actions.get(str(token))
        if (
            not row
            or row["consumed"]
            or row["user_id"] != int(user_id)
            or row["surface"] != str(surface)
            or row["expires_at"] <= now_dt
        ):
            return None
        row["consumed"] = True
        return copy.deepcopy(row)

    async def add_advisor_watch(self, user_id: int, event_id: str, *, created_reward_usdt: Any = None) -> dict[str, Any]:
        for w in self.store.advisor_watches:
            if w["user_id"] == int(user_id) and str(w["event_id"]) == str(event_id):
                return copy.deepcopy(w)
        row = {
            "id": len(self.store.advisor_watches) + 1,
            "user_id": int(user_id),
            "event_id": str(event_id),
            "created_reward_usdt": created_reward_usdt,
            "last_alerted_reward_usdt": created_reward_usdt,
            "trigger_state": {},
            "created_at": datetime.now(timezone.utc),
        }
        self.store.advisor_watches.append(row)
        return copy.deepcopy(row)

    async def list_advisor_watches(self, user_id: int) -> list[dict[str, Any]]:
        return [copy.deepcopy(w) for w in self.store.advisor_watches if w["user_id"] == int(user_id)]

    async def list_all_active_advisor_watches(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(w) for w in self.store.advisor_watches]

    async def update_advisor_watch_trigger(
        self, watch_id: int, *, last_alerted_reward_usdt: Any = _UNSET, trigger_state: dict[str, Any]
    ) -> None:
        for w in self.store.advisor_watches:
            if int(w["id"]) == int(watch_id):
                if last_alerted_reward_usdt is not _UNSET:
                    w["last_alerted_reward_usdt"] = last_alerted_reward_usdt
                w["trigger_state"] = copy.deepcopy(trigger_state)

    async def remove_advisor_watch(self, user_id: int, event_id: str) -> bool:
        before = len(self.store.advisor_watches)
        self.store.advisor_watches = [
            w for w in self.store.advisor_watches
            if not (w["user_id"] == int(user_id) and str(w["event_id"]) == str(event_id))
        ]
        return len(self.store.advisor_watches) < before

    async def add_advisor_my_event(self, user_id: int, event_id: str, *, joined_note: str | None = None) -> dict[str, Any]:
        for e in self.store.advisor_my_events:
            if e["user_id"] == int(user_id) and str(e["event_id"]) == str(event_id):
                if joined_note:
                    e["joined_note"] = joined_note
                return copy.deepcopy(e)
        row = {
            "id": len(self.store.advisor_my_events) + 1,
            "user_id": int(user_id),
            "event_id": str(event_id),
            "joined_note": joined_note,
            "claim_reminders_sent": {},
            "created_at": datetime.now(timezone.utc),
        }
        self.store.advisor_my_events.append(row)
        return copy.deepcopy(row)

    async def list_advisor_my_events(self, user_id: int) -> list[dict[str, Any]]:
        return [copy.deepcopy(e) for e in self.store.advisor_my_events if e["user_id"] == int(user_id)]

    async def list_all_advisor_my_events(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(e) for e in self.store.advisor_my_events]

    async def update_advisor_my_event_reminders(self, entry_id: int, claim_reminders_sent: dict[str, Any]) -> None:
        for e in self.store.advisor_my_events:
            if int(e["id"]) == int(entry_id):
                e["claim_reminders_sent"] = copy.deepcopy(claim_reminders_sent)

    async def remove_advisor_my_event(self, user_id: int, event_id: str) -> bool:
        before = len(self.store.advisor_my_events)
        self.store.advisor_my_events = [
            e for e in self.store.advisor_my_events
            if not (e["user_id"] == int(user_id) and str(e["event_id"]) == str(event_id))
        ]
        return len(self.store.advisor_my_events) < before

    async def log_advisor_action(
        self,
        actor_user_id: int,
        actor_role: str,
        action: str,
        *,
        target: str | None = None,
        parameters: dict[str, Any] | None = None,
        before_value: str | None = None,
        after_value: str | None = None,
        surface: str = "bot",
    ) -> None:
        self.store.advisor_action_log.append({
            "id": len(self.store.advisor_action_log) + 1,
            "actor_user_id": int(actor_user_id),
            "actor_role": str(actor_role),
            "action": str(action),
            "target": target,
            "parameters": copy.deepcopy(parameters or {}),
            "before_value": before_value,
            "after_value": after_value,
            "surface": str(surface),
            "created_at": datetime.now(timezone.utc),
        })

    async def list_advisor_action_logs(self, *, limit: int = 25) -> list[dict[str, Any]]:
        return [copy.deepcopy(x) for x in reversed(self.store.advisor_action_log[-limit:])]

    async def increment_advisor_trending(self, question_type: str, language_bucket: str, day_dhaka: Any) -> None:
        key = (str(question_type), str(language_bucket), day_dhaka)
        self.store.advisor_trending_counts[key] = self.store.advisor_trending_counts.get(key, 0) + 1

    async def list_advisor_trending_rows(self, since_day_dhaka: Any) -> list[dict[str, Any]]:
        return [
            {"question_type": qt, "language_bucket": lb, "day_dhaka": d, "answer_count": cnt}
            for (qt, lb, d), cnt in self.store.advisor_trending_counts.items()
            if d >= since_day_dhaka
        ]

    async def get_advisor_recommended_pins(self) -> list[dict[str, Any]]:
        rows = [copy.deepcopy(v) for v in self.store.advisor_recommended_pins.values()]
        rows.sort(key=lambda r: (r.get("sort_order") if r.get("sort_order") is not None else 999, r["question_type"]))
        return rows

    async def set_advisor_recommended_pin(
        self,
        question_type: str,
        *,
        pinned: Any = _UNSET,
        hidden: Any = _UNSET,
        sort_order: Any = _UNSET,
        updated_by: int | None = None,
    ) -> dict[str, Any]:
        qt = str(question_type)
        prev = self.store.advisor_recommended_pins.get(qt) or {
            "question_type": qt, "pinned": False, "hidden": False, "sort_order": None, "updated_by": None, "updated_at": datetime.now(timezone.utc)
        }
        if pinned is not _UNSET:
            prev["pinned"] = bool(pinned)
        if hidden is not _UNSET:
            prev["hidden"] = bool(hidden)
        if sort_order is not _UNSET:
            prev["sort_order"] = sort_order
        prev["updated_by"] = updated_by
        prev["updated_at"] = datetime.now(timezone.utc)
        self.store.advisor_recommended_pins[qt] = prev
        return copy.deepcopy(prev)

    async def reset_advisor_trending_counts(self, *, also_clear_pins: bool = False) -> None:
        self.store.advisor_trending_counts.clear()
        if also_clear_pins:
            self.store.advisor_recommended_pins.clear()

    async def list_daily_brief_candidates(self) -> list[dict[str, Any]]:
        out = []
        for uid, ap in self.store.advisor_profiles.items():
            u = self.store.users.get(uid) or {}
            if ap.get("daily_brief_opt_in") and not u.get("is_blocked") and u.get("notifications_on", True):
                out.append({**copy.deepcopy(ap), "language": u.get("language") or "en", "is_blocked": False, "notifications_on": True})
        return out

    async def mark_daily_brief_sent(self, user_id: int, sent_date_dhaka: Any) -> bool:
        ap = self.store.advisor_profiles.get(int(user_id))
        if not ap or ap.get("daily_brief_last_sent_date") == sent_date_dhaka:
            return False
        ap["daily_brief_last_sent_date"] = sent_date_dhaka
        ap["updated_at"] = datetime.now(timezone.utc)
        return True

    async def prune_expired_advisor_data(self, *, now_utc: datetime | None = None) -> int:
        now_dt = now_utc or datetime.now(timezone.utc)
        before = len(self.store.advisor_session_messages)
        self.store.advisor_session_messages = [m for m in self.store.advisor_session_messages if m["session_expires_at"] > now_dt]
        for uid in [k for k, (exp, _) in self.store.advisor_context.items() if exp <= now_dt]:
            self.store.advisor_context.pop(uid, None)
        for tk in [k for k, v in self.store.advisor_pending_actions.items() if v["expires_at"] <= now_dt or v["consumed"]]:
            self.store.advisor_pending_actions.pop(tk, None)
        return max(0, before - len(self.store.advisor_session_messages))


# ------------------------------------------------------------------
# Lightweight Fake Telegram Harness for Handler & Broadcast Testing
# ------------------------------------------------------------------
@dataclass
class FakeBot:
    sent_messages: list[dict[str, Any]] = field(default_factory=list)
    sent_documents: list[dict[str, Any]] = field(default_factory=list)
    deleted_messages: list[tuple[int, int]] = field(default_factory=list)
    edited_messages: list[dict[str, Any]] = field(default_factory=list)
    blocked_user_ids: set[int] = field(default_factory=set)
    retry_once_user_ids: set[int] = field(default_factory=set)
    chats_by_username: dict[str, Any] = field(default_factory=dict)
    channel_member_counts: dict[str, int | Exception] = field(default_factory=dict)
    channel_chat_types: dict[str, str] = field(default_factory=dict)
    missing_delete_ids: set[int] = field(default_factory=set)
    undeletable_ids: set[int] = field(default_factory=set)
    uneditable_ids: set[int] = field(default_factory=set)
    not_modified_ids: set[int] = field(default_factory=set)
    sent_chat_actions: list[tuple[int, str]] = field(default_factory=list)

    async def send_chat_action(self, chat_id: int, action: str, **kwargs: Any) -> bool:
        _ = kwargs
        self.sent_chat_actions.append((int(chat_id), str(action)))
        return True

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> dict[str, Any]:
        if chat_id in self.blocked_user_ids:
            raise Forbidden("Forbidden: bot was blocked by the user")
        if chat_id in self.retry_once_user_ids:
            self.retry_once_user_ids.remove(chat_id)
            raise RetryAfter(0.01)
        mid = _alloc_fake_msg_id()
        msg = {"chat_id": chat_id, "message_id": mid, "text": text, **kwargs}
        self.sent_messages.append(msg)
        return msg

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        mid = int(message_id)
        if mid in self.missing_delete_ids:
            raise BadRequest("Message to delete not found")
        if mid in self.undeletable_ids:
            raise BadRequest("Message can't be deleted for everyone")
        self.deleted_messages.append((int(chat_id), mid))
        return True

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, **kwargs: Any
    ) -> FakeSentMessage:
        mid = int(message_id)
        if mid in self.uneditable_ids:
            raise BadRequest("Message to edit not found")
        if mid in self.not_modified_ids:
            raise BadRequest("Message is not modified")
        rec = {"chat_id": int(chat_id), "message_id": mid, "text": text, **kwargs}
        self.edited_messages.append(rec)
        return FakeSentMessage(rec)

    async def send_document(
        self, chat_id: int, document: Any, filename: str | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        if chat_id in self.blocked_user_ids:
            raise Forbidden("Forbidden: bot was blocked by the user")
        raw_bytes = document.getvalue() if hasattr(document, "getvalue") else bytes(document)
        rec = {
            "chat_id": chat_id,
            "filename": filename or getattr(document, "name", "file.txt"),
            "content": raw_bytes,
            "text": raw_bytes.decode("utf-8", errors="replace"),
            **kwargs,
        }
        self.sent_documents.append(rec)
        return rec

    async def get_chat(self, chat_id: str | int) -> Any:
        key = str(chat_id).lstrip("@").lower()
        if key in self.chats_by_username:
            return self.chats_by_username[key]
        if key in self.channel_member_counts:
            val = self.channel_member_counts[key]
            if isinstance(val, Exception):
                raise val
            ctype = self.channel_chat_types.get(key, "channel")
            return FakeChat(id=abs(hash(key)) % 10_000_000, type=ctype)
        raise BadRequest("Chat not found")

    async def get_chat_member_count(self, chat_id: str | int) -> int:
        key = str(chat_id).lstrip("@").lower()
        if key in self.channel_member_counts:
            val = self.channel_member_counts[key]
            if isinstance(val, Exception):
                raise val
            return int(val)
        raise BadRequest("Chat not found")


@dataclass
class FakeUser:
    id: int
    username: str | None = None


@dataclass
class FakeChat:
    id: int
    type: str = "private"


class FakeSentMessage:
    def __init__(self, record: dict[str, Any]) -> None:
        self.record = record
        self.message_id: int = int(record.get("message_id") or _alloc_fake_msg_id())
        self.record["message_id"] = self.message_id
        self.chat_id: int | None = record.get("chat_id")
        self.edits: list[str] = []

    async def edit_text(self, text: str, **kwargs: Any) -> None:
        self.edits.append(text)
        self.record["text"] = text


class FakeMessage:
    def __init__(
        self,
        text: str = "",
        chat_id: int | None = None,
        date: datetime | None = None,
    ) -> None:
        self.text = text
        self.chat_id = chat_id
        self.date = date or datetime.now(timezone.utc)
        self.message_id: int = _alloc_fake_msg_id()
        self.replies: list[dict[str, Any]] = []

    async def reply_text(self, text: str, **kwargs: Any) -> FakeSentMessage:
        mid = _alloc_fake_msg_id()
        rec = {"chat_id": self.chat_id, "message_id": mid, "text": text, **kwargs}
        self.replies.append(rec)
        return FakeSentMessage(rec)

    async def reply_photo(self, photo: Any, caption: str = "", **kwargs: Any) -> FakeSentMessage:
        mid = _alloc_fake_msg_id()
        raw_bytes = photo.getvalue() if hasattr(photo, "getvalue") else bytes(photo)
        rec = {
            "chat_id": self.chat_id,
            "message_id": mid,
            "photo": raw_bytes,
            "caption": caption,
            "text": caption,
            **kwargs,
        }
        self.replies.append(rec)
        return FakeSentMessage(rec)


class FakeCallbackQuery:
    def __init__(self, data: str) -> None:
        self.data = data
        self.answered: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False) -> None:
        self.answered.append({"text": text, "show_alert": show_alert})

    async def edit_message_text(self, text: str, **kwargs: Any) -> None:
        self.edits.append({"text": text, **kwargs})


class FakeUpdate:
    def __init__(
        self,
        user_id: int,
        username: str | None = None,
        text: str | None = None,
        callback_data: str | None = None,
        chat_type: str = "private",
        message_date: datetime | None = None,
    ) -> None:
        self.effective_user = FakeUser(id=user_id, username=username)
        self.effective_chat = FakeChat(id=user_id, type=chat_type)
        self.effective_message = (
            FakeMessage(text or "", chat_id=user_id, date=message_date)
            if text is not None
            else FakeMessage("", chat_id=user_id, date=message_date)
        )
        self.callback_query = FakeCallbackQuery(callback_data) if callback_data else None


class FakeContext:
    def __init__(self, bot: FakeBot, bot_data: dict[str, Any]) -> None:
        self.bot = bot
        self.bot_data = bot_data
        self.user_data: dict[str, Any] = {}


def extract_button_texts(reply_markup: Any) -> list[str]:
    if not reply_markup:
        return []
    if hasattr(reply_markup, "keyboard"):
        out: list[str] = []
        for row in reply_markup.keyboard:
            for btn in row:
                out.append(btn.text if hasattr(btn, "text") else str(btn))
        return out
    if hasattr(reply_markup, "inline_keyboard"):
        return [btn.text for row in reply_markup.inline_keyboard for btn in row]
    return []


def extract_button_callbacks(reply_markup: Any) -> list[str | None]:
    if not reply_markup or not hasattr(reply_markup, "inline_keyboard"):
        return []
    return [btn.callback_data for row in reply_markup.inline_keyboard for btn in row]


async def tap_button(
    user_id: int,
    label: str,
    ctx: FakeContext,
    username: str | None = None,
) -> dict[str, Any]:
    """Simulate a user tapping a Reply Keyboard button (sends its exact label as text)."""
    from bot.handlers import start as start_handlers

    edits_before = len(getattr(ctx.bot, "edited_messages", []))
    upd = FakeUpdate(user_id=user_id, username=username, text=label)
    await start_handlers.dispatch_text_message(upd, ctx)
    # Yield a few ready-queue ticks so 0ms FakeBot cleanup tasks settle without blocking real delays
    for _ in range(4):
        await asyncio.sleep(0)
    if upd.effective_message.replies:
        return upd.effective_message.replies[-1]
    edits_after = getattr(ctx.bot, "edited_messages", [])
    if len(edits_after) > edits_before:
        return edits_after[-1]
    raise AssertionError(f"No reply or in-place edit produced for tap '{label}'")
