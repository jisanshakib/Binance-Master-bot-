"""BME Premium Subscription Service, Feature Gating & On-Chain USDT (BSC) Payment Verifier (v2.0.0)."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Awaitable, Callable

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.constants import ParseMode

from bot.formatting import ensure_utc, escape, format_dhaka_event_datetime
from bot.i18n import normalize_lang
from bot.ui import mark_protected_notification_message

logger = logging.getLogger(__name__)

# Official Binance-Peg BSC-USD (USDT BEP-20) contract address — strictly enforced!
BSC_USDT_CONTRACT = "0x55d398326f99059ff775485246999027b3197955"
BSC_USDT_DECIMALS = 18
ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
DEFAULT_BSC_PUBLIC_RPC = "https://bsc-dataseed.binance.org"
DEFAULT_BSC_PUBLIC_RPCS: tuple[str, ...] = (
    "https://bsc-dataseed.binance.org",
    "https://bsc-dataseed1.binance.org",
    "https://bsc-dataseed2.binance.org",
    "https://bsc-dataseed1.defibit.io",
    "https://bsc-dataseed1.ninicoin.io",
    "https://bsc-rpc.publicnode.com",
)

MIN_SUB_MONTHS = 1
MAX_SUB_MONTHS = 12
MIN_SUB_DAYS = 30
MAX_SUB_DAYS = 365
DAYS_PER_MONTH = 30
MIN_CHANNEL_ADMIN_SUBS = 5000

# Exact Decimal amount tolerance (up to 0.02 USDT short is accepted; no tx age limit)
PAYMENT_AMOUNT_TOLERANCE_USDT = Decimal("0.02")
DEFAULT_RECEIPT_RETRY_ATTEMPTS = 3
DEFAULT_RECEIPT_RETRY_DELAYS: tuple[float, ...] = (1.5, 2.0)
VERIFY_RATE_LIMIT_MAX = 5
VERIFY_RATE_LIMIT_WINDOW_SECONDS = 60.0
CACHE_TTL_SECONDS = 25.0

ETH_ADDR_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
TX_HASH_RE = re.compile(r"^0x[a-fA-F0-9]{64}$")
TELEGRAM_CHANNEL_LINK_RE = re.compile(
    r"^(?:https?://)?(?:t\.me|telegram\.me)/[A-Za-z0-9_+/=-]{3,120}$",
    re.IGNORECASE,
)
USERNAME_RE = re.compile(r"^@?[A-Za-z][A-Za-z0-9_]{2,31}$")

ALL_FEATURE_KEYS: tuple[str, ...] = (
    "binance_internal",
    "binance_web3",
    "binance_alpha",
    "calculators",
    "notifications",
    "live_data",
    "equal_share_priority",
)


def normalize_evm_address(raw: str) -> str | None:
    s = (raw or "").strip()
    if not ETH_ADDR_RE.match(s):
        return None
    return s.lower()


def normalize_tx_hash(raw: str) -> str | None:
    s = (raw or "").strip()
    if not TX_HASH_RE.match(s):
        return None
    return s.lower()


def normalize_support_usernames(raw: Any) -> list[str]:
    """Normalize one or many Telegram @usernames into clean lowercase-deduped list."""
    items: list[str] = []
    if isinstance(raw, str):
        parts = re.split(r"[\s,;]+", raw.strip())
    elif isinstance(raw, list):
        parts = [str(x).strip() for x in raw]
    else:
        parts = []
    seen: set[str] = set()
    for p in parts:
        cleaned = p.lstrip("@").strip()
        if not cleaned:
            continue
        if not USERNAME_RE.match(cleaned):
            continue
        low = cleaned.lower()
        if low not in seen:
            seen.add(low)
            items.append(cleaned)
    return items


def format_usdt_decimal(val: Decimal) -> str:
    q = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if q == q.to_integral_value():
        return str(int(q))
    return format(q.normalize(), "f")


def format_usdt_precise(val: Decimal) -> str:
    """Format exact USDT amount up to 6 decimals without losing sub-cent differences like 0.021."""
    q = val.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    if q == q.to_integral_value():
        return str(int(q))
    return format(q.normalize(), "f")


def compute_days_left(sub: dict[str, Any] | None, *, now_utc: datetime | None = None) -> int | None:
    """Return integer remaining days (ceil), None if unlimited, or 0 if expired/inactive."""
    if not sub or sub.get("status") != "active":
        return 0
    if sub.get("unlimited"):
        return None
    exp = sub.get("expires_at")
    if not isinstance(exp, datetime):
        return 0
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    exp_utc = ensure_utc(exp)
    delta_s = (exp_utc - now_dt).total_seconds()
    if delta_s <= 0:
        return 0
    return max(1, int(math.ceil(delta_s / 86400.0)))


def build_webapp_inline_markup(label: str, webapp_url: str) -> InlineKeyboardMarkup | None:
    """Sole approved inline button: opens the BME Telegram Web App cleanly."""
    url = (webapp_url or "").strip()
    if not url:
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(text=label, web_app=WebAppInfo(url=url))]]
    )


@dataclass
class PaymentVerifyOutcome:
    ok: bool
    code: str
    message_en: str
    message_bn: str
    required_amount: Decimal | None = None
    received_amount: Decimal | None = None
    short_by: Decimal | None = None
    overpaid_by: Decimal | None = None
    days_granted: int = 0
    expires_at: datetime | None = None
    tx_hash: str | None = None
    payment: dict[str, Any] | None = None
    subscription: dict[str, Any] | None = None


class SubscriptionService:
    """Manages BME subscriptions, owner feature flags, early-renewal math, channel admins & reminders."""

    def __init__(
        self,
        db: Any,
        *,
        premium_enabled: bool = False,
        webapp_url: str = "",
        bot: Any | None = None,
        owner_telegram_id: int | None = None,
        cache_ttl_seconds: float = CACHE_TTL_SECONDS,
    ) -> None:
        self.db = db
        self.premium_enabled = bool(premium_enabled)
        self.webapp_url = (webapp_url or "").strip()
        self.bot = bot
        self.owner_telegram_id = int(owner_telegram_id) if owner_telegram_id else None
        self._cache_ttl = max(1.0, float(cache_ttl_seconds))
        self._sub_cache: dict[int, tuple[float, dict[str, Any] | None]] = {}
        self._flags_cache: tuple[float, dict[str, bool]] | None = None
        self._settings_cache: tuple[float, dict[str, Any]] | None = None

    def invalidate_user(self, user_id: int) -> None:
        self._sub_cache.pop(int(user_id), None)

    def invalidate_flags(self) -> None:
        self._flags_cache = None

    def invalidate_settings(self) -> None:
        self._settings_cache = None

    def invalidate_all(self) -> None:
        self._sub_cache.clear()
        self._flags_cache = None
        self._settings_cache = None

    async def get_settings(self, *, bypass_cache: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not bypass_cache and self._settings_cache is not None:
            ts, data = self._settings_cache
            if now - ts < self._cache_ttl:
                return dict(data)
        raw = await self.db.get_all_premium_settings() if hasattr(self.db, "get_all_premium_settings") else {}
        fee_raw = raw.get("monthly_fee_usdt", "")
        fee_dec: Decimal | None = None
        if str(fee_raw or "").strip():
            try:
                parsed_fee = Decimal(str(fee_raw).strip())
                if parsed_fee > 0:
                    fee_dec = parsed_fee
            except (InvalidOperation, TypeError, ValueError):
                fee_dec = None
        out = {
            "monthly_fee_usdt": format_usdt_decimal(fee_dec) if fee_dec is not None else "",
            "monthly_fee_decimal": fee_dec,
            "payment_wallet": str(raw.get("payment_wallet") or "").strip(),
            "support_usernames": normalize_support_usernames(raw.get("support_usernames") or []),
            "min_months": int(raw.get("min_months") or MIN_SUB_MONTHS),
            "max_months": int(raw.get("max_months") or MAX_SUB_MONTHS),
            "min_channel_subs": int(raw.get("min_channel_subs") or MIN_CHANNEL_ADMIN_SUBS),
        }
        self._settings_cache = (now, out)
        return dict(out)

    async def get_feature_flags(self, *, bypass_cache: bool = False) -> dict[str, bool]:
        now = time.monotonic()
        if not bypass_cache and self._flags_cache is not None:
            ts, data = self._flags_cache
            if now - ts < self._cache_ttl:
                return dict(data)
        raw = await self.db.get_all_feature_flags() if hasattr(self.db, "get_all_feature_flags") else {}
        merged = {k: bool(raw.get(k, False)) for k in ALL_FEATURE_KEYS}
        self._flags_cache = (now, merged)
        return dict(merged)

    async def get_subscription(
        self, user_id: int, *, bypass_cache: bool = False
    ) -> dict[str, Any] | None:
        uid = int(user_id)
        now = time.monotonic()
        if not bypass_cache and uid in self._sub_cache:
            ts, cached = self._sub_cache[uid]
            if now - ts < self._cache_ttl:
                return dict(cached) if cached is not None else None
        row = await self.db.get_subscription(uid) if hasattr(self.db, "get_subscription") else None
        self._sub_cache[uid] = (now, dict(row) if row is not None else None)
        return dict(row) if row is not None else None

    async def is_user_premium(
        self, user_id: int, *, now_utc: datetime | None = None, bypass_cache: bool = False
    ) -> bool:
        sub = await self.get_subscription(user_id, bypass_cache=bypass_cache)
        if not sub or sub.get("status") != "active":
            return False
        if sub.get("unlimited"):
            return True
        exp = sub.get("expires_at")
        if not isinstance(exp, datetime):
            return False
        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        return ensure_utc(exp) > now_dt

    async def has_feature_access(
        self,
        user_id: int,
        feature_key: str,
        *,
        role: str | None = None,
        now_utc: datetime | None = None,
    ) -> bool:
        """Strict server-side access check for every premium action & notification."""
        if not self.premium_enabled:
            return True
        if role in ("owner", "admin"):
            return True
        if self.owner_telegram_id and int(user_id) == self.owner_telegram_id:
            return True
        if role is None and hasattr(self.db, "get_admin"):
            try:
                adm = await self.db.get_admin(int(user_id))
                if isinstance(adm, dict) and adm.get("role") in ("owner", "admin"):
                    return True
            except Exception:  # noqa: BLE001
                pass
        if await self.is_user_premium(user_id, now_utc=now_utc):
            return True
        flags = await self.get_feature_flags()
        return bool(flags.get(feature_key, False))

    async def has_notification_access(
        self,
        user_id: int,
        category_key: str,
        *,
        role: str | None = None,
        now_utc: datetime | None = None,
    ) -> bool:
        """Strict server-side notification gate: requires premium OR (notifications free AND category free)."""
        if not self.premium_enabled:
            return True
        if role in ("owner", "admin"):
            return True
        if self.owner_telegram_id and int(user_id) == self.owner_telegram_id:
            return True
        if await self.is_user_premium(user_id, now_utc=now_utc):
            return True
        flags = await self.get_feature_flags()
        if not flags.get("notifications", False):
            return False
        if category_key in ALL_FEATURE_KEYS:
            return bool(flags.get(category_key, False))
        return True

    async def quote_subscription(
        self, *, months: int | None = None, days: int | None = None
    ) -> dict[str, Any]:
        """Compute exact required USDT amount (fee x duration, zero hidden charges)."""
        cfg = await self.get_settings()
        monthly_fee: Decimal | None = cfg["monthly_fee_decimal"]
        if monthly_fee is None:
            raise ValueError("fee_not_configured")

        if days is not None:
            d = int(days)
            if d < MIN_SUB_DAYS or d > MAX_SUB_DAYS:
                raise ValueError(f"Duration must be between {MIN_SUB_DAYS} and {MAX_SUB_DAYS} days.")
            eff_days = d
            eff_months = max(1, int(round(d / DAYS_PER_MONTH)))
            if d == 365:
                req = (monthly_fee * Decimal("12")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                plan = "yearly"
            elif d % DAYS_PER_MONTH == 0:
                m_exact = d // DAYS_PER_MONTH
                req = (monthly_fee * Decimal(m_exact)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                plan = {1: "monthly", 3: "quarterly", 6: "biannual", 12: "yearly"}.get(m_exact, "custom")
            else:
                req = ((monthly_fee * Decimal(d)) / Decimal(DAYS_PER_MONTH)).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                plan = "custom"
        else:
            m = int(months if months is not None else 1)
            if m < MIN_SUB_MONTHS or m > MAX_SUB_MONTHS:
                raise ValueError(f"Term must be between {MIN_SUB_MONTHS} and {MAX_SUB_MONTHS} months.")
            eff_months = m
            eff_days = 365 if m == 12 else m * DAYS_PER_MONTH
            req = (monthly_fee * Decimal(m)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            plan = {1: "monthly", 3: "quarterly", 6: "biannual", 12: "yearly"}.get(m, "custom")

        return {
            "plan": plan,
            "months": eff_months,
            "days": eff_days,
            "monthly_fee_usdt": format_usdt_decimal(monthly_fee),
            "required_amount_usdt": format_usdt_decimal(req),
            "required_amount_decimal": req,
        }

    def compute_new_window(
        self,
        existing: dict[str, Any] | None,
        *,
        days: int,
        now_utc: datetime | None = None,
    ) -> tuple[datetime, datetime, int]:
        """Early-renewal math: if active & not expired, adds new days onto remaining time (2 + 30 = 32)."""
        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        add_delta = timedelta(days=int(days))
        if (
            existing
            and existing.get("status") == "active"
            and not existing.get("unlimited")
            and isinstance(existing.get("expires_at"), datetime)
        ):
            cur_exp = ensure_utc(existing["expires_at"])
            if cur_exp > now_dt:
                starts_at = ensure_utc(existing["starts_at"]) if isinstance(existing.get("starts_at"), datetime) else now_dt
                new_exp = cur_exp + add_delta
                total_days_left = max(1, int(math.ceil((new_exp - now_dt).total_seconds() / 86400.0)))
                return starts_at, new_exp, total_days_left
        new_exp = now_dt + add_delta
        return now_dt, new_exp, int(days)

    async def grant_subscription(
        self,
        target_user_id: int,
        *,
        days: int | None = None,
        unlimited: bool = False,
        actor_id: int,
        actor_role: str,
        source: str | None = None,
        plan: str | None = None,
        note: str | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Grant or extend a user's subscription. STRICT: manual unlimited is OWNER-ONLY!"""
        if actor_role not in ("owner", "admin"):
            raise PermissionError("admin_required")
        if unlimited and source != "channel" and actor_role != "owner":
            raise PermissionError("owner_only_unlimited")

        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        uid = int(target_user_id)
        eff_source = source or ("owner" if actor_role == "owner" else "admin")

        if unlimited:
            sub = await self.db.upsert_subscription(
                uid,
                plan=plan or ("channel_admin" if eff_source == "channel" else "unlimited"),
                starts_at=now_dt,
                expires_at=None,
                unlimited=True,
                source=eff_source,
                status="active",
                granted_by=int(actor_id),
                note=note,
                reset_reminders=True,
            )
        else:
            d = int(days or DAYS_PER_MONTH)
            if d < 1 or d > 3650:
                raise ValueError("Days must be between 1 and 3650.")
            existing = await self.get_subscription(uid, bypass_cache=True)
            starts_at, new_exp, _ = self.compute_new_window(existing, days=d, now_utc=now_dt)
            sub = await self.db.upsert_subscription(
                uid,
                plan=plan or ("yearly" if d >= 365 else "monthly" if d == 30 else "custom"),
                starts_at=starts_at,
                expires_at=new_exp,
                unlimited=False,
                source=eff_source,
                status="active",
                granted_by=int(actor_id),
                note=note,
                reset_reminders=True,
            )

        self.invalidate_user(uid)
        if hasattr(self.db, "log_audit"):
            await self.db.log_audit(
                int(actor_id),
                "subscription_grant_unlimited" if unlimited else "subscription_grant",
                None,
                {
                    "target_user_id": uid,
                    "unlimited": bool(unlimited),
                    "days": days,
                    "source": eff_source,
                    "note": note,
                },
            )
        return sub

    async def cancel_subscription(
        self,
        target_user_id: int,
        *,
        actor_id: int,
        actor_role: str,
        reason: str | None = None,
    ) -> dict[str, Any] | None:
        if actor_role not in ("owner", "admin"):
            raise PermissionError("admin_required")
        uid = int(target_user_id)
        updated = await self.db.mark_subscription_status(uid, "cancelled", unlimited=False)
        self.invalidate_user(uid)
        if hasattr(self.db, "log_audit"):
            await self.db.log_audit(
                int(actor_id),
                "subscription_cancel",
                None,
                {"target_user_id": uid, "reason": reason},
            )
        return updated

    async def update_settings(
        self,
        payload: dict[str, Any],
        *,
        actor_id: int,
        actor_role: str,
    ) -> dict[str, Any]:
        """Update premium settings & feature flags with strict Owner vs Admin separation."""
        if actor_role not in ("owner", "admin"):
            raise PermissionError("admin_required")

        owner_only_keys = {"payment_wallet", "support_usernames", "feature_flags"}
        if actor_role != "owner" and any(k in payload for k in owner_only_keys):
            raise PermissionError("owner_only_setting")

        changes: dict[str, Any] = {}

        if "monthly_fee_usdt" in payload:
            try:
                fee = Decimal(str(payload["monthly_fee_usdt"]).strip())
            except (InvalidOperation, ValueError) as exc:
                raise ValueError("Monthly fee must be a positive number.") from exc
            if fee <= 0 or fee > Decimal("10000"):
                raise ValueError("Monthly fee must be between 0.01 and 10,000 USDT.")
            fee_str = format_usdt_decimal(fee)
            await self.db.set_premium_setting("monthly_fee_usdt", fee_str, updated_by=int(actor_id))
            changes["monthly_fee_usdt"] = fee_str

        if "payment_wallet" in payload:
            raw_w = str(payload["payment_wallet"] or "").strip()
            if raw_w:
                norm_w = normalize_evm_address(raw_w)
                if not norm_w:
                    raise ValueError("Invalid BSC wallet address (must start with 0x followed by 40 hex characters).")
                await self.db.set_premium_setting("payment_wallet", raw_w, updated_by=int(actor_id))
                changes["payment_wallet"] = raw_w
            else:
                await self.db.set_premium_setting("payment_wallet", "", updated_by=int(actor_id))
                changes["payment_wallet"] = ""

        if "support_usernames" in payload:
            clean_list = normalize_support_usernames(payload["support_usernames"])
            await self.db.set_premium_setting("support_usernames", clean_list, updated_by=int(actor_id))
            changes["support_usernames"] = clean_list

        if "feature_flags" in payload:
            ff = payload["feature_flags"]
            if not isinstance(ff, dict):
                raise ValueError("feature_flags must be an object.")
            updated_ff: dict[str, bool] = {}
            for fk, fv in ff.items():
                if fk in ALL_FEATURE_KEYS:
                    await self.db.set_feature_flag(fk, bool(fv), updated_by=int(actor_id))
                    updated_ff[fk] = bool(fv)
            changes["feature_flags"] = updated_ff
            self.invalidate_flags()

        self.invalidate_settings()
        if changes and hasattr(self.db, "log_audit"):
            await self.db.log_audit(int(actor_id), "premium_settings_update", None, changes)

        return {
            "settings": await self.get_settings(bypass_cache=True),
            "feature_flags": await self.get_feature_flags(bypass_cache=True),
        }

    async def submit_channel_admin_application(
        self,
        *,
        user_id: int,
        username: str,
        channel_link: str,
        subs: int,
    ) -> dict[str, Any]:
        clean_user = (username or "").strip().lstrip("@")
        if not clean_user or not USERNAME_RE.match(clean_user):
            raise ValueError("invalid_username")
        clean_link = (channel_link or "").strip()
        if not TELEGRAM_CHANNEL_LINK_RE.match(clean_link):
            raise ValueError("invalid_channel_link")
        if not clean_link.lower().startswith("http"):
            clean_link = "https://" + clean_link
        try:
            subs_int = int(subs)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid_subs") from exc
        cfg = await self.get_settings()
        min_subs = int(cfg.get("min_channel_subs") or MIN_CHANNEL_ADMIN_SUBS)
        if subs_int < min_subs:
            raise ValueError(f"min_subs_required:{min_subs}")
        existing = await self.db.get_latest_channel_admin_application_for_user(int(user_id))
        if existing and existing.get("status") == "pending":
            raise ValueError("application_already_pending")
        return await self.db.create_channel_admin_application(
            user_id=int(user_id),
            username=clean_user,
            channel_link=clean_link,
            subs=subs_int,
        )

    async def review_channel_admin_application(
        self,
        app_id: str,
        *,
        approve: bool,
        actor_id: int,
        actor_role: str,
        note: str = "",
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        if actor_role not in ("owner", "admin"):
            raise PermissionError("admin_required")
        app_row = await self.db.get_channel_admin_application(app_id)
        if not app_row:
            raise ValueError("application_not_found")
        new_status = "approved" if approve else "rejected"
        updated = await self.db.update_channel_admin_application_status(
            app_id,
            status=new_status,
            reviewed_by=int(actor_id),
            review_note=(note or "").strip() or None,
        )
        target_uid = int(app_row["user_id"])
        sub_row = None
        if approve:
            sub_row = await self.grant_subscription(
                target_uid,
                unlimited=True,
                actor_id=int(actor_id),
                actor_role=actor_role,
                source="channel",
                plan="channel_admin",
                note=f"Channel admin approved: {app_row['channel_link']}",
                now_utc=now_utc,
            )
        if hasattr(self.db, "log_audit"):
            await self.db.log_audit(
                int(actor_id),
                f"channel_admin_{new_status}",
                None,
                {"application_id": str(app_id), "target_user_id": target_uid, "note": note},
            )
        await self._notify_channel_application_result(target_uid, approve=approve, note=note)
        return {"application": updated, "subscription": sub_row}

    async def _notify_channel_application_result(
        self, user_id: int, *, approve: bool, note: str = ""
    ) -> None:
        if self.bot is None:
            return
        lang = "en"
        try:
            u = await self.db.get_user(int(user_id))
            if u and u.get("language"):
                lang = normalize_lang(u["language"])
        except Exception:  # noqa: BLE001
            pass
        if approve:
            text = (
                "🎉 <b>অভিনন্দন! চ্যানেল অ্যাডমিন আবেদন অনুমোদিত হয়েছে</b>\n\n"
                "আপনার <b>Binance Master Event (BME)</b> ফ্রি আনলিমিটেড প্রিমিয়াম অ্যাক্সেস চালু হয়েছে!"
                if lang == "bn"
                else "🎉 <b>Approved! Channel Admin Free Unlimited Activated</b>\n\n"
                "Your free unlimited <b>Binance Master Event (BME)</b> Premium access is now active!"
            )
        else:
            reason_line = f"\n\n📝 কারণ: {escape(note)}" if (note and lang == "bn") else (f"\n\n📝 Note: {escape(note)}" if note else "")
            text = (
                f"❌ <b>চ্যানেল অ্যাডমিন আবেদন অনুমোদিত হয়নি</b>{reason_line}"
                if lang == "bn"
                else f"❌ <b>Channel Admin Application Rejected</b>{reason_line}"
            )
        try:
            sent = await self.bot.send_message(
                chat_id=int(user_id),
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            mark_protected_notification_message(int(user_id), sent)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Channel application notice failed for user=%s: %s", user_id, exc)

    async def notify_payment_activated(
        self,
        user_id: int,
        *,
        days_granted: int,
        expires_at: datetime,
        overpaid_by: Decimal | None = None,
    ) -> None:
        if self.bot is None:
            return
        lang = "en"
        try:
            u = await self.db.get_user(int(user_id))
            if u and u.get("language"):
                lang = normalize_lang(u["language"])
        except Exception:  # noqa: BLE001
            pass
        exp_str = escape(format_dhaka_event_datetime(expires_at, lang))
        over_note = ""
        if overpaid_by and overpaid_by > 0:
            ov = escape(format_usdt_decimal(overpaid_by))
            over_note = (
                f"\nℹ️ অতিরিক্ত {ov} USDT স্বয়ংক্রিয়ভাবে রিফান্ড হয় না — সাহায্যের জন্য সাপোর্টে যোগাযোগ করুন।"
                if lang == "bn"
                else f"\nℹ️ Extra {ov} USDT is not automatically refunded — contact Support in the Web App if needed."
            )
        text = (
            f"✅ <b>BME প্রিমিয়াম চালু হয়েছে!</b>\n\n"
            f"📅 যোগ হয়েছে: <b>{int(days_granted)} দিন</b>\n"
            f"⏰ মেয়াদ শেষ: <b>{exp_str} Dhaka</b>{over_note}"
            if lang == "bn"
            else f"✅ <b>BME Premium Activated!</b>\n\n"
            f"📅 Added: <b>{int(days_granted)} days</b>\n"
            f"⏰ Expires: <b>{exp_str} Dhaka</b>{over_note}"
        )
        try:
            sent = await self.bot.send_message(
                chat_id=int(user_id),
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            mark_protected_notification_message(int(user_id), sent)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Activation message failed for user=%s: %s", user_id, exc)

    async def process_daily_expiries_and_reminders(
        self, *, now_utc: datetime | None = None
    ) -> dict[str, int]:
        """Restart-safe scheduler job: sends 2-day renew reminders once and deactivates expired subs."""
        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
        reminded = 0
        expired = 0

        # 1. 2-day (48h) renewal reminders — sent ONCE per expires_at
        due_reminders = await self.db.list_subscriptions_needing_reminder(now_dt, horizon_hours=48)
        for row in due_reminders:
            uid = int(row["user_id"])
            exp_dt = row.get("expires_at")
            if not isinstance(exp_dt, datetime):
                continue
            lang = normalize_lang(row.get("language") or "en")
            exp_str = escape(format_dhaka_event_datetime(exp_dt, lang))
            days_rem = compute_days_left(row, now_utc=now_dt) or 1
            markup = build_webapp_inline_markup(
                "⚡ প্রিমিয়াম রিনিউ করুন" if lang == "bn" else "⚡ Renew Premium",
                self.webapp_url,
            )
            text = (
                f"⏳ <b>BME প্রিমিয়াম মেয়াদ শেষ হতে বাকি ~{days_rem} দিন</b>\n\n"
                f"⏰ মেয়াদ শেষ: <b>{exp_str} Dhaka</b>\n"
                f"✨ আগেই রিনিউ করলে বাকি দিন নতুন মেয়াদের সাথে যোগ হবে!"
                if lang == "bn"
                else f"⏳ <b>Your BME Premium expires in ~{days_rem} day(s)</b>\n\n"
                f"⏰ Expires: <b>{exp_str} Dhaka</b>\n"
                f"✨ Renew early and your remaining days will be added on top!"
            )
            if self.bot is not None:
                try:
                    sent = await self.bot.send_message(
                        chat_id=uid,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                        disable_web_page_preview=True,
                    )
                    mark_protected_notification_message(uid, sent)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Renew reminder failed for user=%s: %s", uid, exc)
            await self.db.mark_subscription_status(
                uid, "active", renew_reminder_sent_for=exp_dt
            )
            self.invalidate_user(uid)
            reminded += 1

        # 2. Deactivate expired subscriptions & notify ONCE
        due_expired = await self.db.list_expired_active_subscriptions(now_dt)
        for row in due_expired:
            uid = int(row["user_id"])
            exp_dt = row.get("expires_at")
            already_notified = row.get("expiry_notified_for") == exp_dt
            await self.db.mark_subscription_status(
                uid, "expired", unlimited=False, expiry_notified_for=exp_dt
            )
            self.invalidate_user(uid)
            expired += 1
            if self.bot is not None and not already_notified:
                lang = normalize_lang(row.get("language") or "en")
                markup = build_webapp_inline_markup(
                    "⚡ আবার প্রিমিয়াম চালু করুন" if lang == "bn" else "⚡ Renew BME Premium",
                    self.webapp_url,
                )
                text = (
                    "⚪ <b>আপনার BME প্রিমিয়াম মেয়াদ শেষ হয়েছে</b>\n\n"
                    "প্রিমিয়াম অ্যাক্সেস ও লাইভ নোটিফিকেশন বন্ধ করা হয়েছে। যেকোনো সময় Web App থেকে রিনিউ করুন।"
                    if lang == "bn"
                    else "⚪ <b>Your BME Premium has expired</b>\n\n"
                    "Premium access and notifications have been paused. Renew anytime in the Web App."
                )
                try:
                    sent = await self.bot.send_message(
                        chat_id=uid,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                        disable_web_page_preview=True,
                    )
                    mark_protected_notification_message(uid, sent)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Expiry notice failed for user=%s: %s", uid, exc)

        return {"reminded": reminded, "expired": expired}


class PaymentVerifyService:
    """Read-only on-chain BSC USDT payment verifier (never requests seed/private key)."""

    def __init__(
        self,
        db: Any,
        subscription_service: SubscriptionService,
        *,
        bsc_rpc_url: str = "",
        bsc_rpc_urls: tuple[str, ...] | list[str] | None = None,
        rpc_call: Callable[[str, list[Any]], Awaitable[Any]] | None = None,
        receipt_retry_attempts: int = DEFAULT_RECEIPT_RETRY_ATTEMPTS,
        receipt_retry_delays: tuple[float, ...] | list[float] = DEFAULT_RECEIPT_RETRY_DELAYS,
        rate_limit_max: int = VERIFY_RATE_LIMIT_MAX,
        rate_limit_window_seconds: float = VERIFY_RATE_LIMIT_WINDOW_SECONDS,
    ) -> None:
        self.db = db
        self.subs = subscription_service
        urls: list[str] = []
        primary = (bsc_rpc_url or "").strip()
        if primary:
            urls.append(primary)
        for u in (bsc_rpc_urls if bsc_rpc_urls is not None else DEFAULT_BSC_PUBLIC_RPCS):
            cu = str(u or "").strip()
            if cu and cu not in urls:
                urls.append(cu)
        self.bsc_rpc_urls: tuple[str, ...] = tuple(urls or [DEFAULT_BSC_PUBLIC_RPC])
        self.bsc_rpc_url = self.bsc_rpc_urls[0]
        self._custom_rpc = rpc_call
        self._receipt_retry_attempts = max(1, int(receipt_retry_attempts))
        self._receipt_retry_delays = tuple(max(0.0, float(d)) for d in receipt_retry_delays)
        self._rate_limit_max = max(1, int(rate_limit_max))
        self._rate_limit_window = max(1.0, float(rate_limit_window_seconds))
        self._attempts_by_user: dict[int, deque[float]] = {}
        self._in_flight_txs: set[str] = set()
        self._in_flight_users: set[int] = set()

    def _check_rate_limit(self, user_id: int) -> bool:
        now = time.monotonic()
        dq = self._attempts_by_user.setdefault(int(user_id), deque())
        while dq and (now - dq[0]) >= self._rate_limit_window:
            dq.popleft()
        if len(dq) >= self._rate_limit_max:
            return False
        dq.append(now)
        return True

    async def _rpc_single(self, client: httpx.AsyncClient, url: str, method: str, params: list[Any]) -> Any:
        resp = await client.post(
            url,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(str(data["error"]))
        if not isinstance(data, dict) or "result" not in data:
            raise RuntimeError("malformed_jsonrpc_response")
        return data.get("result")

    async def _rpc(self, method: str, params: list[Any], *, prefer_non_null: bool = False) -> Any:
        """Query BSC JSON-RPC with automatic fallback across healthy public/configured endpoints.

        Distinguishes real RPC failures (all endpoints errored -> raises RuntimeError)
        from a confirmed null response (at least one healthy endpoint returned null -> returns None).
        When prefer_non_null=True, tries remaining fallback RPCs if an earlier node returns null
        (guards against lagging BSC dataseed replicas returning null for freshly mined txs).
        """
        if self._custom_rpc is not None:
            return await self._custom_rpc(method, params)

        last_exc: Exception | None = None
        any_healthy_null = False
        async with httpx.AsyncClient(timeout=10.0) as client:
            for url in self.bsc_rpc_urls:
                try:
                    res = await self._rpc_single(client, url, method, params)
                    if res is not None:
                        return res
                    any_healthy_null = True
                    if not prefer_non_null:
                        return None
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    logger.debug("BSC RPC %s failed for %s: %s", url, method, type(exc).__name__)
                    continue

        if any_healthy_null:
            return None
        raise RuntimeError(f"all_bsc_rpcs_failed: {type(last_exc).__name__ if last_exc else 'unknown'}")

    async def _fetch_receipt_with_retries(self, norm_tx: str) -> tuple[dict[str, Any] | None, bool, str | None]:
        """Fetch tx receipt with retries & fallback RPCs.

        Returns (receipt_dict_or_none, tx_is_pending_onchain, rpc_error_reason_or_none).
        Never confuses an RPC outage with tx_not_found, and retries freshly submitted txs.
        """
        last_err: str | None = None
        for attempt in range(self._receipt_retry_attempts):
            try:
                receipt = await self._rpc("eth_getTransactionReceipt", [norm_tx], prefer_non_null=True)
                if isinstance(receipt, dict):
                    return receipt, False, None
                last_err = None
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)

            if attempt < self._receipt_retry_attempts - 1:
                delay = (
                    self._receipt_retry_delays[attempt]
                    if attempt < len(self._receipt_retry_delays)
                    else (self._receipt_retry_delays[-1] if self._receipt_retry_delays else 0.0)
                )
                if delay > 0:
                    await asyncio.sleep(delay)

        if last_err is not None:
            return None, False, last_err

        # Receipt was null across retries: check eth_getTransactionByHash to distinguish pending vs not found!
        try:
            tx_obj = await self._rpc("eth_getTransactionByHash", [norm_tx], prefer_non_null=True)
            if isinstance(tx_obj, dict):
                return None, True, None
        except Exception as exc:  # noqa: BLE001
            logger.debug("BSC eth_getTransactionByHash check failed for tx=%s: %s", norm_tx[:14], exc)
        return None, False, None

    @staticmethod
    def _decode_topic_address(topic_hex: str) -> str | None:
        t_clean = (topic_hex or "").strip().lower()
        if t_clean.startswith("0x"):
            t_clean = t_clean[2:]
        if len(t_clean) != 64:
            return None
        return "0x" + t_clean[-40:]

    async def verify_and_activate(
        self,
        *,
        user_id: int,
        sender_wallet: str,
        tx_hash: str,
        months: int | None = None,
        days: int | None = None,
        now_utc: datetime | None = None,
    ) -> PaymentVerifyOutcome:
        """Verify USDT (BSC) transfer on-chain (no tx age limit, 0.02 USDT tolerance) and activate atomically."""
        uid = int(user_id)
        norm_tx_pre = normalize_tx_hash(tx_hash)

        # Guard against concurrent double-submit races for the same user or tx_hash
        if uid in self._in_flight_users or (norm_tx_pre and norm_tx_pre in self._in_flight_txs):
            return PaymentVerifyOutcome(
                ok=False,
                code="verification_in_progress",
                message_en="Verification is already in progress. Please wait a moment.",
                message_bn="পেমেন্ট যাচাই ইতিমধ্যেই চলছে। অনুগ্রহ করে একটু অপেক্ষা করুন।",
                tx_hash=norm_tx_pre,
            )

        self._in_flight_users.add(uid)
        if norm_tx_pre:
            self._in_flight_txs.add(norm_tx_pre)
        try:
            return await self._verify_and_activate_inner(
                uid=uid,
                sender_wallet=sender_wallet,
                tx_hash=tx_hash,
                months=months,
                days=days,
                now_utc=now_utc,
            )
        finally:
            self._in_flight_users.discard(uid)
            if norm_tx_pre:
                self._in_flight_txs.discard(norm_tx_pre)

    async def _verify_and_activate_inner(
        self,
        *,
        uid: int,
        sender_wallet: str,
        tx_hash: str,
        months: int | None = None,
        days: int | None = None,
        now_utc: datetime | None = None,
    ) -> PaymentVerifyOutcome:
        if not self._check_rate_limit(uid):
            return PaymentVerifyOutcome(
                ok=False,
                code="rate_limited",
                message_en="Too many verification attempts. Please wait 1 minute and try again.",
                message_bn="অতিরিক্ত যাচাইয়ের চেষ্টা করা হয়েছে। ১ মিনিট অপেক্ষা করে আবার চেষ্টা করুন।",
            )

        norm_sender = normalize_evm_address(sender_wallet)
        if not norm_sender:
            return PaymentVerifyOutcome(
                ok=False,
                code="invalid_sender",
                message_en="Invalid sender wallet address. Enter a valid 0x... BSC wallet address (never enter a private key or seed phrase).",
                message_bn="সঠিক Sender ওয়ালেট অ্যাড্রেস দিন (0x... ফরম্যাট)। কখনোই প্রাইভেট কী বা সিড ফ্রেজ দেবেন না।",
            )

        norm_tx = normalize_tx_hash(tx_hash)
        if not norm_tx:
            return PaymentVerifyOutcome(
                ok=False,
                code="invalid_tx_hash",
                message_en="Invalid transaction hash. Enter a valid 66-character 0x... BSC transaction ID.",
                message_bn="সঠিক BSC Transaction Hash দিন (0x দিয়ে শুরু ৬৬ অক্ষর)।",
            )

        try:
            quote = await self.subs.quote_subscription(months=months, days=days)
        except ValueError as exc:
            if "fee_not_configured" in str(exc):
                return PaymentVerifyOutcome(
                    ok=False,
                    code="fee_not_configured",
                    message_en="Monthly subscription fee has not been set by the owner yet. Please check back shortly.",
                    message_bn="ওনার এখনো মাসিক সাবস্ক্রিপশন ফি সেট করেননি। অনুগ্রহ করে একটু পরে আবার চেষ্টা করুন।",
                )
            return PaymentVerifyOutcome(
                ok=False,
                code="invalid_duration",
                message_en=str(exc),
                message_bn="সাবস্ক্রিপশনের মেয়াদ ১ মাস থেকে ১ বছরের মধ্যে হতে হবে।",
            )

        required_amount: Decimal = quote["required_amount_decimal"]
        cfg = await self.subs.get_settings(bypass_cache=True)
        owner_wallet = normalize_evm_address(cfg.get("payment_wallet") or "")
        if not owner_wallet:
            return PaymentVerifyOutcome(
                ok=False,
                code="wallet_not_configured",
                message_en="Payment receiving wallet is not configured yet. Please contact Support.",
                message_bn="পেমেন্ট রিসিভিং ওয়ালেট এখনো সেট করা হয়নি। অনুগ্রহ করে সাপোর্টে যোগাযোগ করুন।",
            )

        # Check tx uniqueness BEFORE hitting RPC
        if await self.db.get_payment_by_tx_hash(norm_tx) is not None:
            return PaymentVerifyOutcome(
                ok=False,
                code="tx_already_used",
                message_en="This transaction ID has already been used.",
                message_bn="এই Transaction ID আগেই ব্যবহার করা হয়েছে।",
                tx_hash=norm_tx,
            )

        # 1. Fetch receipt read-only from BSC RPC with fallback & pending retries (never burns tx)
        receipt, is_pending, rpc_err = await self._fetch_receipt_with_retries(norm_tx)
        if rpc_err is not None:
            logger.warning("BSC RPC receipt fetch failed for tx=%s: %s", norm_tx[:14], rpc_err)
            return PaymentVerifyOutcome(
                ok=False,
                code="rpc_error",
                message_en="Could not reach BSC network right now. Please wait a few seconds and try again.",
                message_bn="এই মুহূর্তে BSC নেটওয়ার্কে সংযোগ করা যায়নি। কয়েক সেকেন্ড পর আবার চেষ্টা করুন।",
                tx_hash=norm_tx,
            )

        if not isinstance(receipt, dict):
            if is_pending:
                return PaymentVerifyOutcome(
                    ok=False,
                    code="tx_pending",
                    message_en="Transaction is still confirming on BSC. Wait a few seconds and tap Verify again.",
                    message_bn="Transaction-টি এখনো BSC নেটওয়ার্কে কনফার্ম হচ্ছে। কয়েক সেকেন্ড পর আবার যাচাই করুন।",
                    tx_hash=norm_tx,
                )
            return PaymentVerifyOutcome(
                ok=False,
                code="tx_not_found",
                message_en="Transaction not found on BSC yet. Double-check the TxID, wait a few seconds, and try again.",
                message_bn="BSC নেটওয়ার্কে Transaction এখনো পাওয়া যায়নি। TxID যাচাই করে কয়েক সেকেন্ড পর আবার চেষ্টা করুন।",
                tx_hash=norm_tx,
            )

        # 2. Transaction succeeded?
        status_hex = str(receipt.get("status") or "").lower()
        if status_hex not in ("0x1", "1", "true"):
            return PaymentVerifyOutcome(
                ok=False,
                code="tx_failed_onchain",
                message_en="This transaction failed on-chain (reverted).",
                message_bn="এই Transaction-টি BSC ব্লকচেইনে ব্যর্থ (reverted) হয়েছে।",
                tx_hash=norm_tx,
            )

        # 3. Inspect ERC-20 Transfer logs: official USDT contract, recipient = owner wallet, sender match
        logs = receipt.get("logs") or []
        any_transfer_log = False
        usdt_transfer_logs: list[tuple[str, str, Decimal]] = []

        for lg in logs:
            if not isinstance(lg, dict):
                continue
            topics = lg.get("topics") or []
            if len(topics) < 3 or str(topics[0]).lower() != ERC20_TRANSFER_TOPIC:
                continue
            any_transfer_log = True
            contract_addr = str(lg.get("address") or "").strip().lower()
            if contract_addr != BSC_USDT_CONTRACT:
                continue
            frm = self._decode_topic_address(str(topics[1]))
            to = self._decode_topic_address(str(topics[2]))
            raw_data = str(lg.get("data") or "0x0").strip()
            try:
                raw_int = int(raw_data, 16)
            except ValueError:
                continue
            amt_usdt = Decimal(raw_int) / (Decimal(10) ** BSC_USDT_DECIMALS)
            if frm and to:
                usdt_transfer_logs.append((frm, to, amt_usdt))

        if not usdt_transfer_logs:
            if any_transfer_log:
                return PaymentVerifyOutcome(
                    ok=False,
                    code="wrong_contract",
                    message_en="Wrong token contract. Only official USDT (BEP-20 BSC) is accepted.",
                    message_bn="ভুল টোকেন কন্ট্রাক্ট। শুধুমাত্র অফিসিয়াল USDT (BEP-20 BSC) গ্রহণযোগ্য।",
                    tx_hash=norm_tx,
                )
            return PaymentVerifyOutcome(
                ok=False,
                code="no_usdt_transfer",
                message_en="No USDT (BSC) transfer found in this transaction.",
                message_bn="এই Transaction-এ কোনো USDT (BSC) ট্রান্সফার পাওয়া যায়নি।",
                tx_hash=norm_tx,
            )

        to_owner_logs = [(f, t_addr, amt) for (f, t_addr, amt) in usdt_transfer_logs if t_addr == owner_wallet]
        if not to_owner_logs:
            return PaymentVerifyOutcome(
                ok=False,
                code="wrong_recipient",
                message_en="USDT was not sent to the official BME receiving wallet address.",
                message_bn="USDT অফিসিয়াল BME রিসিভিং ওয়ালেট অ্যাড্রেসে পাঠানো হয়নি।",
                tx_hash=norm_tx,
            )

        matching_logs = [(f, t_addr, amt) for (f, t_addr, amt) in to_owner_logs if f == norm_sender]
        if not matching_logs:
            return PaymentVerifyOutcome(
                ok=False,
                code="wrong_sender",
                message_en="Sender wallet address does not match the on-chain USDT transfer sender.",
                message_bn="আপনার দেওয়া Sender ওয়ালেট অ্যাড্রেস ব্লকচেইনের ট্রান্সফারের সাথে মেলেনি।",
                tx_hash=norm_tx,
            )

        received_amount = sum((amt for _, _, amt in matching_logs), Decimal("0"))

        # 4. Exact Decimal amount check with 0.02 USDT tolerance (received >= required - 0.02)
        min_acceptable = required_amount - PAYMENT_AMOUNT_TOLERANCE_USDT
        if received_amount < min_acceptable:
            short_by = (required_amount - received_amount).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
            req_s = format_usdt_precise(required_amount)
            rec_s = format_usdt_precise(received_amount)
            sh_s = format_usdt_precise(short_by)
            return PaymentVerifyOutcome(
                ok=False,
                code="underpaid",
                message_en=f"Amount too low: received {rec_s} USDT, required {req_s} USDT (short by {sh_s} USDT).",
                message_bn=f"টাকার পরিমাণ কম হয়েছে: পেয়েছি {rec_s} USDT, প্রয়োজন {req_s} USDT (কম আছে {sh_s} USDT)।",
                required_amount=required_amount,
                received_amount=received_amount,
                short_by=short_by,
                tx_hash=norm_tx,
            )

        # 5. Best-effort block number & timestamp metadata (NO age limit — any unused valid tx is approved!)
        block_num_hex = receipt.get("blockNumber")
        block_num: int | None = None
        tx_timestamp: datetime | None = None
        if block_num_hex:
            try:
                block_num = int(str(block_num_hex), 16)
            except ValueError:
                block_num = None
            try:
                block = await self._rpc("eth_getBlockByNumber", [str(block_num_hex), False])
                if isinstance(block, dict) and block.get("timestamp"):
                    ts_int = int(str(block["timestamp"]), 16)
                    tx_timestamp = datetime.fromtimestamp(ts_int, tz=timezone.utc)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Optional BSC block timestamp metadata unavailable for tx=%s: %s", norm_tx[:14], exc)

        now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)

        # 6. Atomic DB insert (unique tx_hash) + subscription activation/renewal
        overpaid_by = (
            (received_amount - required_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if received_amount > required_amount
            else Decimal("0")
        )
        pay_status = "overpaid" if overpaid_by > 0 else "verified"
        existing_sub = await self.subs.get_subscription(uid, bypass_cache=True)
        starts_at, expires_at, _ = self.subs.compute_new_window(
            existing_sub, days=quote["days"], now_utc=now_dt
        )

        try:
            pay_row, sub_row = await self.db.record_payment_and_activate_subscription(
                tx_hash=norm_tx,
                user_id=uid,
                plan=quote["plan"],
                plan_months=quote["months"],
                days_granted=quote["days"],
                required_amount=required_amount,
                amount=received_amount.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP),
                sender=norm_sender,
                recipient=owner_wallet,
                token_contract=BSC_USDT_CONTRACT,
                block_number=block_num,
                tx_timestamp=tx_timestamp,
                payment_status=pay_status,
                starts_at=starts_at,
                expires_at=expires_at,
            )
        except ValueError as exc:
            if "tx_already_used" in str(exc):
                return PaymentVerifyOutcome(
                    ok=False,
                    code="tx_already_used",
                    message_en="This transaction ID has already been used.",
                    message_bn="এই Transaction ID আগেই ব্যবহার করা হয়েছে।",
                    tx_hash=norm_tx,
                )
            raise

        self.subs.invalidate_user(uid)
        await self.subs.notify_payment_activated(
            uid,
            days_granted=quote["days"],
            expires_at=expires_at,
            overpaid_by=overpaid_by if overpaid_by > 0 else None,
        )

        exp_en = format_dhaka_event_datetime(expires_at, "en")
        exp_bn = format_dhaka_event_datetime(expires_at, "bn")
        over_en = (
            f" Note: extra {format_usdt_decimal(overpaid_by)} USDT is not automatically refunded (contact Support)."
            if overpaid_by > 0
            else ""
        )
        over_bn = (
            f" নোট: অতিরিক্ত {format_usdt_decimal(overpaid_by)} USDT স্বয়ংক্রিয়ভাবে রিফান্ড হয় না (সাপোর্টে যোগাযোগ করুন)।"
            if overpaid_by > 0
            else ""
        )
        return PaymentVerifyOutcome(
            ok=True,
            code="activated",
            message_en=f"Payment verified! Premium active for {quote['days']} days (expires {exp_en} Dhaka).{over_en}",
            message_bn=f"পেমেন্ট সফলভাবে যাচাই হয়েছে! {quote['days']} দিনের প্রিমিয়াম চালু হয়েছে (মেয়াদ {exp_bn} Dhaka)।{over_bn}",
            required_amount=required_amount,
            received_amount=received_amount,
            overpaid_by=overpaid_by if overpaid_by > 0 else None,
            days_granted=quote["days"],
            expires_at=expires_at,
            tx_hash=norm_tx,
            payment=pay_row,
            subscription=sub_row,
        )
