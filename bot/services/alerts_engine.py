"""BME Background Alerts Engine: Price, Whale, Spike & 24h Unlock Reminders (v2.1.0).

Design guarantees:
- Shared snapshots: 1,000 users / 5,000 alerts use ONE Alpha token-list fetch per cycle (zero CoinGecko calls)
- Restart-safe: crossing prices, seen trade IDs, cooldowns & dedup keys live in Postgres
- Protected notifications: every alert message is registered with mark_protected_notification_message
- Strict gating: Alerts kill switch -> user master switch -> alert enabled -> token online -> Premium feature gate
- Telegram pacing: 429 retry_after handling, 403 blocked-user marking, never spin-retries
"""

from __future__ import annotations

import asyncio
import logging
import statistics
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError

from bot.formatting import ensure_utc, escape
from bot.i18n import normalize_lang
from bot.perf import GLOBAL_PERF, record_job_deliveries, record_job_items
from bot.services.market_data import (
    MarketDataService,
    format_compact_number,
    format_compact_usd,
    format_dhaka_date_human,
    format_dhaka_timestamp_line,
    format_token_price,
    to_decimal,
)
from bot.services.registry import (
    VENUE_DISPLAY_LABELS,
    format_token_listing_block,
)
from bot.ui import mark_protected_notification_message

logger = logging.getLogger(__name__)

PRICE_REPEAT_HYSTERESIS_RATIO = Decimal("0.005")  # 0.5% re-arm band for repeat price alerts
WHALE_COOLDOWN_SECONDS = 300  # 5-minute per-user+token summary cooldown
SPIKE_COOLDOWN_SECONDS = 3600  # 60-minute per-user+token cooldown
WHALE_LIQUIDITY_SANITY_MULTIPLIER = Decimal("20")
SPIKE_MIN_MEDIAN_DUST_USD = Decimal("50")
WHALE_CYCLE_BUDGET_SECONDS = 20.0
WHALE_PER_TOKEN_TIMEOUT_SECONDS = 3.5
SPIKE_CYCLE_BUDGET_SECONDS = 25.0


def _venue_label(venue: str | None) -> str:
    v = str(venue or "").strip()
    return VENUE_DISPLAY_LABELS.get(v, v) if v else ""


# ------------------------------------------------------------------
# Exact Notification Templates (BN & EN + Binance Listing Marks + Source)
# ------------------------------------------------------------------
def render_price_alert_fired(
    *,
    symbol: str,
    reached_price: Decimal,
    target_price: Decimal,
    direction: str,
    one_shot: bool,
    lang: str,
    detected_at: datetime,
    token: dict[str, Any] | None = None,
    snapshot: Any | None = None,
    venue: str | None = None,
) -> str:
    norm = normalize_lang(lang)
    p_str = format_token_price(reached_price)
    t_str = format_token_price(target_price)
    ts_str = format_dhaka_timestamp_line(detected_at, norm)
    sym = escape(str(symbol).upper())
    is_below = str(direction).lower() == "below"
    listing_block = format_token_listing_block(token, norm, snapshot=snapshot) if token is not None else ""
    src_lbl = _venue_label(venue)

    if norm == "bn":
        if is_below:
            line1 = f"🔔 <b>Price Alert:</b> {sym} এখন <b>{p_str}</b> — তোমার target {t_str}-এর নিচে নেমেছে"
        else:
            line1 = f"🔔 <b>Price Alert:</b> {sym} এখন <b>{p_str}</b> — তোমার target {t_str} পৌঁছেছে"
        lines = [line1]
        if listing_block:
            lines.append(listing_block)
        if one_shot:
            lines.append("এই alert-টি এখন বন্ধ হয়ে গেছে")
        if src_lbl:
            lines.append(f"উৎস: {escape(src_lbl)}")
        lines.append(f"🕐 {ts_str}")
        return "\n".join(lines)

    if is_below:
        line1 = f"🔔 <b>Price Alert:</b> {sym} is now <b>{p_str}</b> — fell below your target {t_str}"
    else:
        line1 = f"🔔 <b>Price Alert:</b> {sym} is now <b>{p_str}</b> — your target {t_str} reached"
    lines = [line1]
    if listing_block:
        lines.append(listing_block)
    if one_shot:
        lines.append("This alert is now turned off")
    if src_lbl:
        lines.append(f"Source: {escape(src_lbl)}")
    lines.append(f"🕐 {ts_str}")
    return "\n".join(lines)


def render_whale_alert_fired(
    *,
    symbol: str,
    side: str,
    amount_usd: Decimal,
    quantity: Decimal,
    price: Decimal,
    extra_count: int,
    lang: str,
    detected_at: datetime,
    token: dict[str, Any] | None = None,
    snapshot: Any | None = None,
    venue: str | None = None,
) -> str:
    norm = normalize_lang(lang)
    sym = escape(str(symbol).upper())
    amt_str = format_compact_usd(amount_usd)
    qty_str = format_compact_number(quantity)
    p_str = format_token_price(price)
    ts_str = format_dhaka_timestamp_line(detected_at, norm)
    is_sell = str(side).lower() == "sell"
    listing_block = format_token_listing_block(token, norm, snapshot=snapshot) if token is not None else ""
    src_lbl = _venue_label(venue)

    if norm == "bn":
        side_bn = "বেচা (sell)" if is_sell else "কেনা (buy)"
        lines = [
            f"🐋 <b>Whale Alert:</b> {sym}-এ বড় <b>{amt_str}</b> {side_bn} হয়েছে",
            f"পরিমাণ: {qty_str} {sym} · দাম {p_str}",
        ]
        if listing_block:
            lines.append(listing_block)
        if extra_count > 0:
            lines.append(f"এর মধ্যে আরও {extra_count}টি বড় trade হয়েছে")
        if src_lbl:
            lines.append(f"উৎস: {escape(src_lbl)}")
        lines.append(f"🕐 {ts_str}")
        return "\n".join(lines)

    side_en = "sell" if is_sell else "buy"
    lines = [
        f"🐋 <b>Whale Alert:</b> big <b>{amt_str}</b> {side_en} in {sym}",
        f"Quantity: {qty_str} {sym} · Price {p_str}",
    ]
    if listing_block:
        lines.append(listing_block)
    if extra_count > 0:
        lines.append(f"Plus {extra_count} more big trades in this period")
    if src_lbl:
        lines.append(f"Source: {escape(src_lbl)}")
    lines.append(f"🕐 {ts_str}")
    return "\n".join(lines)


def render_spike_alert_fired(
    *,
    symbol: str,
    window_minutes: int,
    pct_change: Decimal,
    vol_multiple: Decimal,
    price: Decimal,
    lang: str,
    detected_at: datetime,
    token: dict[str, Any] | None = None,
    snapshot: Any | None = None,
    venue: str | None = None,
) -> str:
    norm = normalize_lang(lang)
    sym = escape(str(symbol).upper())
    p_str = format_token_price(price)
    abs_pct = abs(pct_change).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    mult_q = vol_multiple.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    ts_str = format_dhaka_timestamp_line(detected_at, norm)
    is_up = pct_change >= 0
    listing_block = format_token_listing_block(token, norm, snapshot=snapshot) if token is not None else ""
    src_lbl = _venue_label(venue)

    if norm == "bn":
        win_bn = "১৫ মিনিট" if int(window_minutes) == 15 else "১ ঘণ্টা"
        verb = "বেড়েছে" if is_up else "কমেছে"
        lines = [
            f"⚡ <b>Spike Alert:</b> {sym} {win_bn}-এ <b>{abs_pct}%</b> {verb}, volume স্বাভাবিকের <b>{mult_q}</b> গুণ",
            f"এখন দাম: {p_str}",
        ]
        if listing_block:
            lines.append(listing_block)
        if src_lbl:
            lines.append(f"উৎস: {escape(src_lbl)}")
        lines.append(f"🕐 {ts_str}")
        return "\n".join(lines)

    win_en = "15m" if int(window_minutes) == 15 else "1h"
    sign = "+" if is_up else "-"
    lines = [
        f"⚡ <b>Spike Alert:</b> {sym} moved <b>{sign}{abs_pct}%</b> in {win_en}, volume <b>{mult_q}x</b> normal",
        f"Price now: {p_str}",
    ]
    if listing_block:
        lines.append(listing_block)
    if src_lbl:
        lines.append(f"Source: {escape(src_lbl)}")
    lines.append(f"🕐 {ts_str}")
    return "\n".join(lines)


def render_unlock_reminder_fired(
    *,
    symbol: str,
    unlock_at: datetime,
    lang: str,
    detected_at: datetime,
    token: dict[str, Any] | None = None,
    snapshot: Any | None = None,
) -> str:
    norm = normalize_lang(lang)
    sym = escape(str(symbol).upper())
    d_str = format_dhaka_date_human(unlock_at, norm)
    ts_str = format_dhaka_timestamp_line(detected_at, norm)
    listing_block = format_token_listing_block(token, norm, snapshot=snapshot) if token is not None else ""
    if norm == "bn":
        lines = [f"🔓 <b>Unlock রিমাইন্ডার:</b> {sym}-এর পরবর্তী unlock আগামী ২৪ ঘণ্টার মধ্যে ({d_str})"]
    else:
        lines = [f"🔓 <b>Unlock Reminder:</b> {sym} next unlock is within 24 hours ({d_str})"]
    if listing_block:
        lines.append(listing_block)
    lines.append(f"🕐 {ts_str}")
    return "\n".join(lines)


# ------------------------------------------------------------------
# Pure Trade & Spike Math Helpers (Directly Testable)
# ------------------------------------------------------------------
def classify_agg_trade(raw_trade: dict[str, Any]) -> dict[str, Any] | None:
    """Parse Binance Alpha agg-trade row; m=True => taker SELL, m=False => taker BUY (Section 3.6)."""
    try:
        agg_id = int(raw_trade["a"])
    except (KeyError, TypeError, ValueError):
        return None
    price = to_decimal(raw_trade.get("p"))
    qty = to_decimal(raw_trade.get("q"))
    if price is None or qty is None or price <= 0 or qty <= 0:
        return None
    buyer_is_maker = bool(raw_trade.get("m", False))
    side = "sell" if buyer_is_maker else "buy"
    value_usd = price * qty
    ts_ms = raw_trade.get("T")
    if ts_ms is not None:
        try:
            trade_dt = datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=timezone.utc)
        except (TypeError, ValueError):
            trade_dt = datetime.now(timezone.utc)
    else:
        trade_dt = datetime.now(timezone.utc)
    return {
        "agg_id": agg_id,
        "price": price,
        "quantity": qty,
        "value_usd": value_usd,
        "side": side,
        "trade_dt": trade_dt,
    }


def evaluate_spike_from_klines(
    klines: list[dict[str, Any]],
) -> dict[str, Decimal] | None:
    """Compute window % move & volume multiple against median of previous comparable windows."""
    if len(klines) < 6:
        return None
    ordered = sorted(klines, key=lambda k: int(k["open_time_ms"]))
    latest = ordered[-1]
    prev = ordered[-2]
    prev_close = to_decimal(prev.get("close"))
    last_close = to_decimal(latest.get("close"))
    if prev_close is None or prev_close <= 0 or last_close is None or last_close <= 0:
        return None
    pct_change = ((last_close - prev_close) / prev_close) * Decimal("100")

    prev_vols = [
        to_decimal(k.get("quote_volume")) or Decimal("0")
        for k in ordered[:-1]
        if (to_decimal(k.get("quote_volume")) or Decimal("0")) > 0
    ]
    if len(prev_vols) < 4:
        return None
    med_vol = Decimal(str(statistics.median(prev_vols)))
    last_vol = to_decimal(latest.get("quote_volume")) or Decimal("0")
    vol_mult = (last_vol / med_vol) if med_vol > 0 else Decimal("0")
    return {
        "pct_change": pct_change,
        "vol_multiple": vol_mult,
        "last_price": last_close,
        "last_volume": last_vol,
        "median_volume": med_vol,
    }


# ------------------------------------------------------------------
# AlertsEngine (Price + Whale + Spike + Unlock Reminders)
# ------------------------------------------------------------------
class AlertsEngine:
    """Runs scheduled restart-safe alert checks using shared market snapshots."""

    def __init__(
        self,
        *,
        db: Any,
        bot: Any | None,
        market_data: MarketDataService,
        subscription_service: Any | None = None,
        cache: Any | None = None,
    ) -> None:
        self.db = db
        self.bot = bot
        self.market = market_data
        self.subs = subscription_service
        self.cache = cache

        self.last_price_run_at: datetime | None = None
        self.last_whale_run_at: datetime | None = None
        self.last_whale_success_at: datetime | None = None
        self.last_whale_error: str | None = None
        self.last_whale_stage: str = "idle"
        self.whale_consecutive_failures: int = 0
        self.last_spike_run_at: datetime | None = None
        self.watched_whale_tokens_count: int = 0
        self._last_agg_id_by_token: dict[str, int] = {}

    async def _is_alerts_killed(self) -> bool:
        if self.subs is not None and hasattr(self.subs, "is_section_killed"):
            return await self.subs.is_section_killed("alerts")
        return False

    async def _user_can_receive_alert(
        self,
        user_id: int,
        feature_key: str,
        user_row: dict[str, Any] | None,
        *,
        now_utc: datetime,
    ) -> bool:
        if user_row and user_row.get("is_blocked", False):
            return False
        if self.subs is not None and hasattr(self.subs, "has_feature_access"):
            return await self.subs.has_feature_access(int(user_id), feature_key, now_utc=now_utc)
        return True

    async def _batch_access_map(
        self,
        user_ids: set[int],
        feature_key: str,
        *,
        now_utc: datetime,
    ) -> tuple[dict[int, dict[str, Any]], dict[int, bool]]:
        """Batch-resolve user rows and feature entitlement in O(1) queries."""
        uids = sorted({int(x) for x in user_ids})
        if not uids:
            return {}, {}

        if hasattr(self.db, "get_users_map"):
            user_map = await self.db.get_users_map(uids)
        else:
            user_map = {}
            for uid in uids:
                user_map[uid] = await self.db.get_user(uid) or {}

        non_blocked = [uid for uid in uids if not (user_map.get(uid) or {}).get("is_blocked", False)]
        access_map: dict[int, bool] = {uid: False for uid in uids}
        if not non_blocked:
            return user_map, access_map

        if self.subs is None or not getattr(self.subs, "premium_enabled", True):
            for uid in non_blocked:
                access_map[uid] = True
            return user_map, access_map

        if hasattr(self.subs, "get_settings") and hasattr(self.subs, "get_feature_flags"):
            from bot.services.subscription import is_feature_free_in_flags

            cfg = await self.subs.get_settings()
            if cfg.get("free_for_everyone"):
                for uid in non_blocked:
                    access_map[uid] = True
                return user_map, access_map
            flags = await self.subs.get_feature_flags()
            if is_feature_free_in_flags(flags, feature_key):
                for uid in non_blocked:
                    access_map[uid] = True
                return user_map, access_map

            owner_id = int(getattr(self.subs, "owner_telegram_id", 0) or 0)
            admin_ids: set[int] = {owner_id} if owner_id else set()
            cached_adm_ids: list[int] | None = None
            adm_cache_key = ("admin_ids_set", int(getattr(self.db, "_admin_cache_epoch", 0) or 0))
            if self.cache is not None and hasattr(self.cache, "admins"):
                hit_a, val_a = self.cache.admins.get(adm_cache_key)
                if hit_a and isinstance(val_a, (list, set, tuple)):
                    cached_adm_ids = [int(x) for x in val_a]
            if cached_adm_ids is not None:
                admin_ids.update(cached_adm_ids)
            elif hasattr(self.db, "list_admins"):
                try:
                    fetched_ids: list[int] = []
                    for adm in await self.db.list_admins():
                        if adm.get("role") in ("owner", "admin"):
                            uid_a = int(adm["user_id"])
                            admin_ids.add(uid_a)
                            fetched_ids.append(uid_a)
                    if self.cache is not None and hasattr(self.cache, "admins"):
                        self.cache.admins.set(adm_cache_key, fetched_ids)
                except Exception:  # noqa: BLE001
                    pass

            if hasattr(self.db, "get_active_subscriptions_map"):
                subs_map = await self.db.get_active_subscriptions_map(non_blocked, now_utc=now_utc)
                for uid in non_blocked:
                    access_map[uid] = (uid in admin_ids) or (uid in subs_map)
                return user_map, access_map

        for uid in non_blocked:
            access_map[uid] = await self._user_can_receive_alert(
                uid, feature_key, user_map.get(uid), now_utc=now_utc
            )
        return user_map, access_map

    async def _deliver_protected_alert(
        self,
        *,
        user_id: int,
        alert_type: str,
        dedup_key: str,
        text: str,
        payload_summary: str,
    ) -> str:
        """Send one protected alert message with atomic DB pre-claim, 429 retry_after, and 403 handling."""
        if self.bot is None:
            if await self.db.has_alert_delivery(dedup_key):
                return "deduped"
            return "skipped"

        has_claim = hasattr(self.db, "claim_alert_delivery")
        if has_claim:
            claimed = await self.db.claim_alert_delivery(
                user_id=int(user_id),
                alert_type=alert_type,
                dedup_key=dedup_key,
                payload_summary=payload_summary,
            )
            if not claimed:
                return "deduped"
        elif await self.db.has_alert_delivery(dedup_key):
            return "deduped"

        status = "sent"
        err_cls: str | None = None
        try:
            sent = await self.bot.send_message(
                chat_id=int(user_id),
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            mark_protected_notification_message(int(user_id), sent)
        except RetryAfter as exc:
            raw_delay = getattr(exc, "retry_after", 0.5)
            delay = raw_delay.total_seconds() if isinstance(raw_delay, timedelta) else float(raw_delay)
            await asyncio.sleep(min(max(0.01, delay), 10.0))
            try:
                sent = await self.bot.send_message(
                    chat_id=int(user_id),
                    text=text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                mark_protected_notification_message(int(user_id), sent)
            except Forbidden:
                status = "blocked"
                err_cls = "Forbidden"
                if hasattr(self.db, "mark_user_blocked"):
                    await self.db.mark_user_blocked(int(user_id))
                if self.cache is not None and hasattr(self.cache, "invalidate_user"):
                    self.cache.invalidate_user(int(user_id))
            except (TelegramError, Exception) as retry_err:  # noqa: BLE001
                status = "failed"
                err_cls = type(retry_err).__name__
        except Forbidden:
            status = "blocked"
            err_cls = "Forbidden"
            if hasattr(self.db, "mark_user_blocked"):
                await self.db.mark_user_blocked(int(user_id))
            if self.cache is not None and hasattr(self.cache, "invalidate_user"):
                self.cache.invalidate_user(int(user_id))
        except (TelegramError, Exception) as exc:  # noqa: BLE001
            status = "failed"
            err_cls = type(exc).__name__

        if has_claim and hasattr(self.db, "finalize_alert_delivery"):
            await self.db.finalize_alert_delivery(
                dedup_key, delivery_status=status, error_class=err_cls
            )
        else:
            await self.db.record_alert_delivery(
                user_id=int(user_id),
                alert_type=alert_type,
                dedup_key=dedup_key,
                payload_summary=payload_summary,
                delivery_status=status,
                error_class=err_cls,
            )
        return status

    # --- 1. Price Alerts Check (60s cadence, 1 shared snapshot, batched DB I/O) ---
    async def check_price_alerts(self, *, now_utc: datetime | None = None) -> dict[str, int]:
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        self.last_price_run_at = now_dt
        if await self._is_alerts_killed():
            return {"checked": 0, "fired": 0, "skipped_killed": 1}

        alerts = await self.db.list_price_alerts(enabled_only=True)
        if not alerts:
            return {"checked": 0, "fired": 0}

        list_res = await self.market.get_alpha_token_list(now_utc=now_dt)
        reg_snap = await self.market.ensure_registry(now_utc=now_dt)
        tokens_by_id = {str(tk["token_id"]): tk for tk in (list_res.data or [])}

        # Group enabled alerts by distinct token so 1,000 users watching BTC/PEPE = 1 quote fetch per cycle
        resolved_by_alert: list[tuple[dict[str, Any], dict[str, Any]]] = []
        tokens_needing_quote: dict[str, dict[str, Any]] = {}
        for al in alerts:
            ident = str(al.get("registry_id") or al.get("token_id") or al.get("symbol") or "").strip()
            tk = reg_snap.lookup(ident) or tokens_by_id.get(str(al.get("token_id") or ""))
            if tk is not None:
                live_alpha = tokens_by_id.get(str(tk.get("token_id") or al.get("token_id") or ""))
                if live_alpha is not None:
                    tk = {**tk, **{k: live_alpha[k] for k in ("price", "percent_change_24h", "volume_24h", "liquidity", "offline", "offsell", "price_high_24h", "price_low_24h") if k in live_alpha}}
            if not tk or tk.get("offline") or tk.get("offsell"):
                continue
            resolved_by_alert.append((al, tk))
            rid_k = str(tk.get("registry_id") or tk.get("token_id") or al.get("token_id") or "")
            p_raw = to_decimal(tk.get("price"))
            if (p_raw is None or p_raw <= 0) and rid_k not in tokens_needing_quote:
                tokens_needing_quote[rid_k] = tk

        quote_by_rid: dict[str, tuple[Decimal, str | None]] = {}
        if tokens_needing_quote:
            q_sem = asyncio.Semaphore(6)

            async def _fetch_q(rk: str, tk_item: dict[str, Any]) -> tuple[str, Decimal | None, str | None]:
                async with q_sem:
                    try:
                        uq = await asyncio.wait_for(
                            self.market.get_universal_quote(tk_item, now_utc=now_dt),
                            timeout=2.0,
                        )
                        return rk, to_decimal(uq.get("price")), (str(uq.get("source")) if uq.get("source") else None)
                    except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                        return rk, None, None

            q_res = await asyncio.gather(*(_fetch_q(rk, tk_item) for rk, tk_item in tokens_needing_quote.items()))
            for rk, q_p, q_src in q_res:
                if q_p is not None and q_p > 0:
                    quote_by_rid[rk] = (q_p, q_src)

        live_alerts: list[tuple[dict[str, Any], dict[str, Any], Decimal, str | None]] = []
        candidate_uids: set[int] = set()
        for al, tk in resolved_by_alert:
            rid_k = str(tk.get("registry_id") or tk.get("token_id") or al.get("token_id") or "")
            cur_price = to_decimal(tk.get("price"))
            q_src: str | None = "binance_alpha" if (tk.get("alpha_id") and cur_price is not None and cur_price > 0) else tk.get("source")
            if cur_price is None or cur_price <= 0:
                q_hit = quote_by_rid.get(rid_k)
                if q_hit is not None:
                    cur_price, q_src = q_hit
            if cur_price is None or cur_price <= 0:
                continue
            uid = int(al["user_id"])
            live_alerts.append((al, tk, cur_price, q_src))
            candidate_uids.add(uid)

        checked = len(live_alerts)
        if not live_alerts:
            return {"checked": 0, "fired": 0}

        if hasattr(self.db, "get_user_alert_settings_map"):
            settings_map = await self.db.get_user_alert_settings_map(candidate_uids)
        else:
            settings_map = {uid: await self.db.get_user_alert_settings(uid) for uid in candidate_uids}

        bulk_checked_updates: list[tuple[str, Decimal]] = []
        enabled_alerts: list[tuple[dict[str, Any], dict[str, Any], Decimal, str | None]] = []
        eligible_uids: set[int] = set()
        for al, tk, cur_price, q_src in live_alerts:
            uid = int(al["user_id"])
            if settings_map.get(uid, {}).get("price_alert_enabled", False):
                enabled_alerts.append((al, tk, cur_price, q_src))
                eligible_uids.add(uid)
            else:
                bulk_checked_updates.append((str(al["id"]), cur_price))

        if not enabled_alerts:
            if bulk_checked_updates:
                if hasattr(self.db, "bulk_update_price_alert_checked"):
                    await self.db.bulk_update_price_alert_checked(bulk_checked_updates)
                else:
                    for aid, cp in bulk_checked_updates:
                        await self.db.update_price_alert(aid, last_checked_price=cp)
            return {"checked": checked, "fired": 0}

        user_cache, access_cache = await self._batch_access_map(eligible_uids, "alerts_price", now_utc=now_dt)

        rearm_updates: list[tuple[str, Decimal]] = []
        pending_triggers: list[tuple[dict[str, Any], dict[str, Any], Decimal, Decimal, str, bool, str | None]] = []

        for idx, (al, tk, cur_price, q_src) in enumerate(enabled_alerts):
            if idx > 0 and idx % 500 == 0:
                await asyncio.sleep(0)
            uid = int(al["user_id"])
            if not access_cache.get(uid, False):
                bulk_checked_updates.append((str(al["id"]), cur_price))
                continue

            target = to_decimal(al.get("target_price"))
            if target is None or target <= 0:
                continue
            direction = str(al.get("direction") or "above").lower()
            prev = to_decimal(al.get("last_checked_price"))
            repeat_mode = bool(al.get("repeat_mode", False))
            armed = bool(al.get("armed", True))

            if repeat_mode and not armed:
                rearm_up = direction == "above" and cur_price <= target * (Decimal("1") - PRICE_REPEAT_HYSTERESIS_RATIO)
                rearm_dn = direction == "below" and cur_price >= target * (Decimal("1") + PRICE_REPEAT_HYSTERESIS_RATIO)
                if rearm_up or rearm_dn:
                    rearm_updates.append((str(al["id"]), cur_price))
                else:
                    bulk_checked_updates.append((str(al["id"]), cur_price))
                continue

            triggered = False
            if direction == "above":
                if prev is None:
                    triggered = cur_price >= target
                else:
                    triggered = (prev < target and cur_price >= target) or (repeat_mode and armed and cur_price >= target)
            else:
                if prev is None:
                    triggered = cur_price <= target
                else:
                    triggered = (prev > target and cur_price <= target) or (repeat_mode and armed and cur_price <= target)

            if not triggered:
                bulk_checked_updates.append((str(al["id"]), cur_price))
                continue

            pending_triggers.append((al, tk, cur_price, target, direction, repeat_mode, q_src))

        if bulk_checked_updates:
            if hasattr(self.db, "bulk_update_price_alert_checked"):
                await self.db.bulk_update_price_alert_checked(bulk_checked_updates)
            else:
                for aid, cp in bulk_checked_updates:
                    await self.db.update_price_alert(aid, last_checked_price=cp)

        for aid, cp in rearm_updates:
            await self.db.update_price_alert(aid, armed=True, last_checked_price=cp)

        fired = 0
        if pending_triggers:
            sem = asyncio.Semaphore(10)

            async def _send_one(item: tuple[dict[str, Any], dict[str, Any], Decimal, Decimal, str, bool, str | None]) -> int:
                al, tk, cur_price, target, direction, repeat_mode, q_src = item
                uid = int(al["user_id"])
                if not repeat_mode:
                    dkey = f"price:{al['id']}:oneshot"
                else:
                    prev_trig_ts = int(ensure_utc(al["triggered_at"]).timestamp()) if isinstance(al.get("triggered_at"), datetime) else 0
                    dkey = f"price:{al['id']}:rep:{prev_trig_ts}"

                u_lang = normalize_lang((user_cache.get(uid) or {}).get("language") or "en")
                msg_text = render_price_alert_fired(
                    symbol=str(al.get("symbol") or tk.get("symbol") or ""),
                    reached_price=cur_price,
                    target_price=target,
                    direction=direction,
                    one_shot=not repeat_mode,
                    lang=u_lang,
                    detected_at=now_dt,
                    token=tk,
                    snapshot=reg_snap,
                    venue=q_src,
                )
                async with sem:
                    delivery = await self._deliver_protected_alert(
                        user_id=uid,
                        alert_type="price",
                        dedup_key=dkey,
                        text=msg_text,
                        payload_summary=f"price {al.get('symbol')} {direction} {target} @ {cur_price}",
                    )
                if delivery in ("sent", "deduped", "blocked"):
                    if repeat_mode:
                        await self.db.update_price_alert(
                            al["id"],
                            armed=False,
                            triggered_at=now_dt,
                            last_checked_price=cur_price,
                            dedup_key=dkey,
                        )
                    else:
                        await self.db.update_price_alert(
                            al["id"],
                            enabled=False,
                            armed=False,
                            triggered_at=now_dt,
                            last_checked_price=cur_price,
                            dedup_key=dkey,
                        )
                    if self.cache is not None and hasattr(self.cache, "invalidate_user_alerts"):
                        self.cache.invalidate_user_alerts(uid)
                return 1 if delivery == "sent" else 0

            results = await asyncio.gather(*(_send_one(x) for x in pending_triggers), return_exceptions=True)
            for r in results:
                if isinstance(r, int):
                    fired += r
        record_job_items(checked)
        if fired > 0:
            record_job_deliveries(fired)

        return {"checked": checked, "fired": fired}

    # --- 2. Whale Alerts Check (bounded 20s cycle + per-batch incremental DB dedupe commits) ---
    async def check_whale_alerts(
        self,
        *,
        now_utc: datetime | None = None,
        cycle_budget_seconds: float = WHALE_CYCLE_BUDGET_SECONDS,
        per_token_timeout_seconds: float = WHALE_PER_TOKEN_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        started_m = time.monotonic()
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        self.last_whale_run_at = now_dt
        self.last_whale_stage = "check_kill"
        GLOBAL_PERF.set_job_stage("alerts_whale", "check_kill")
        stage_ms: dict[str, float] = {}
        try:
            if await self._is_alerts_killed():
                self.watched_whale_tokens_count = 0
                self.last_whale_success_at = now_dt
                self.last_whale_error = None
                self.whale_consecutive_failures = 0
                return {"tokens_polled": 0, "fired": 0, "skipped_killed": 1, "yielded_budget": 0, "outcome": "ok"}

            self.last_whale_stage = "load_alerts"
            GLOBAL_PERF.set_job_stage("alerts_whale", "load_alerts")
            t_st = time.monotonic()
            all_alerts = await self.db.list_whale_alerts(enabled_only=True)
            stage_ms["load_alerts"] = round((time.monotonic() - t_st) * 1000.0, 1)
            if not all_alerts:
                self.watched_whale_tokens_count = 0
                self.last_whale_success_at = now_dt
                self.last_whale_error = None
                self.whale_consecutive_failures = 0
                return {"tokens_polled": 0, "fired": 0, "yielded_budget": 0, "outcome": "ok", "stage_timings": stage_ms}

            all_uids = {int(al["user_id"]) for al in all_alerts}
            if hasattr(self.db, "get_user_alert_settings_map"):
                user_settings = await self.db.get_user_alert_settings_map(all_uids)
            else:
                user_settings = {uid: await self.db.get_user_alert_settings(uid) for uid in all_uids}

            self.last_whale_stage = "resolve_tokens"
            GLOBAL_PERF.set_job_stage("alerts_whale", "resolve_tokens")
            t_rt = time.monotonic()
            list_res = await self.market.get_alpha_token_list(now_utc=now_dt)
            reg_snap = await self.market.ensure_registry(now_utc=now_dt)
            stage_ms["resolve_tokens"] = round((time.monotonic() - t_rt) * 1000.0, 1)
            tokens_by_id = {
                str(tk.get("token_id") or tk.get("tokenId") or ""): tk
                for tk in (list_res.data or [])
                if (tk.get("token_id") or tk.get("tokenId"))
            }

            # Expand multi-token watchlists (AUDIT-08) & route distinct tokens once
            active_by_token: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
            active_uids: set[int] = set()
            for al in all_alerts:
                uid = int(al["user_id"])
                if not user_settings.get(uid, {}).get("whale_alert_enabled", False):
                    continue
                watch_items = list(al.get("tokens_json") or [])
                if not watch_items:
                    watch_items = [{
                        "token_id": al.get("token_id"),
                        "registry_id": al.get("registry_id") or al.get("token_id"),
                        "symbol": al.get("symbol"),
                    }]
                seen_for_al: set[str] = set()
                for item in watch_items:
                    ident = str(item.get("registry_id") or item.get("token_id") or item.get("symbol") or "").strip()
                    if not ident:
                        continue
                    tk = reg_snap.lookup(ident) or tokens_by_id.get(str(item.get("token_id") or ""))
                    if not tk or tk.get("offline") or tk.get("offsell"):
                        continue
                    dedup_tid = str(tk.get("registry_id") or tk.get("token_id") or ident)
                    if dedup_tid in seen_for_al:
                        continue
                    seen_for_al.add(dedup_tid)
                    if dedup_tid not in active_by_token:
                        active_by_token[dedup_tid] = (tk, [al])
                    else:
                        active_by_token[dedup_tid][1].append(al)
                    active_uids.add(uid)

            self.watched_whale_tokens_count = len(active_by_token)
            if not active_by_token:
                self.last_whale_success_at = now_dt
                self.last_whale_error = None
                self.whale_consecutive_failures = 0
                return {"tokens_polled": 0, "fired": 0, "yielded_budget": 0, "outcome": "ok"}

            if cycle_budget_seconds > 0 and (time.monotonic() - started_m) >= float(cycle_budget_seconds):
                return {"tokens_polled": 0, "fired": 0, "yielded_budget": 1, "outcome": "yielded_budget", "stage_timings": stage_ms}

            self.last_whale_stage = "resolve_access"
            GLOBAL_PERF.set_job_stage("alerts_whale", "resolve_access")
            t_ra = time.monotonic()
            user_rows, access_map = await self._batch_access_map(active_uids, "alerts_whale", now_utc=now_dt)
            stage_ms["resolve_access"] = round((time.monotonic() - t_ra) * 1000.0, 1)
            eligible_token_items: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []
            for tid, (tk, t_alerts) in active_by_token.items():
                allowed_alerts = [al for al in t_alerts if access_map.get(int(al["user_id"]), False)]
                if allowed_alerts:
                    eligible_token_items.append((tid, tk, allowed_alerts))

            if not eligible_token_items:
                self.last_whale_success_at = now_dt
                self.last_whale_error = None
                self.whale_consecutive_failures = 0
                return {"tokens_polled": 0, "fired": 0, "yielded_budget": 0, "outcome": "ok"}

            async def _poll_one(tid: str, tk: dict[str, Any]) -> tuple[str, dict[str, Any], list[dict[str, Any]], str]:
                from_id = self._last_agg_id_by_token.get(tid)
                rem_budget = float(cycle_budget_seconds) - (time.monotonic() - started_m)
                eff_to = max(0.3, min(float(per_token_timeout_seconds), max(0.3, rem_budget)))
                try:
                    trades, win_venue, _ = await asyncio.wait_for(
                        self.market.get_routed_trades(tk, from_id=from_id, limit=50, now_utc=now_dt),
                        timeout=eff_to,
                    )
                except asyncio.TimeoutError:
                    return tid, tk, [], "none"
                return tid, tk, trades, win_venue

            polled = 0
            fired = 0
            yielded_budget = False
            batch_size = 4
            total_tokens = len(eligible_token_items)

            for batch_start in range(0, total_tokens, batch_size):
                from bot.perf import GLOBAL_BG_GATE, PRIORITY_P2

                if batch_start > 0:
                    should_y, _ = await GLOBAL_BG_GATE.yield_unit_if_pressure("alerts_whale", priority=PRIORITY_P2)
                    if should_y:
                        yielded_budget = True
                        break
                if cycle_budget_seconds > 0 and (time.monotonic() - started_m) >= float(cycle_budget_seconds):
                    yielded_budget = True
                    logger.info(
                        "Whale poll cycle reached %.1fs budget after %d/%d tokens; yielding cleanly (fired=%d)",
                        cycle_budget_seconds,
                        batch_start,
                        total_tokens,
                        fired,
                    )
                    break

                chunk = eligible_token_items[batch_start : batch_start + batch_size]
                self.last_whale_stage = f"poll_trades:{batch_start}/{total_tokens}"
                GLOBAL_PERF.set_job_stage("alerts_whale", self.last_whale_stage)
                poll_results = await asyncio.gather(*(_poll_one(tid, tk) for tid, tk, _ in chunk))

                self.last_whale_stage = f"dedupe_deliver:{batch_start}/{total_tokens}"
                GLOBAL_PERF.set_job_stage("alerts_whale", self.last_whale_stage)
                for tid, tk, parsed_trades, win_venue in poll_results:
                    if not parsed_trades:
                        continue
                    polled += 1
                    record_job_items(1)
                    liq = to_decimal(tk.get("liquidity"))
                    _, _, token_alerts = next(x for x in chunk if x[0] == tid)
                    parsed_trades.sort(key=lambda t: (int(t.get("ts_ms") or 0), str(t.get("trade_key") or "")))

                    legacy_ids: list[int] = []
                    for tr in parsed_trades:
                        lid = tr.get("legacy_agg_id")
                        if lid is not None:
                            legacy_ids.append(int(lid))
                            self._last_agg_id_by_token[tid] = max(self._last_agg_id_by_token.get(tid, 0), int(lid) + 1)

                    legacy_tk_id = str(tk.get("token_id") or tid)
                    new_keys: set[str] = set()
                    if legacy_ids and hasattr(self.db, "mark_whale_trades_seen_batch"):
                        new_agg_set = await self.db.mark_whale_trades_seen_batch(legacy_tk_id, legacy_ids)
                        for tr in parsed_trades:
                            lid = tr.get("legacy_agg_id")
                            if lid is not None and int(lid) in new_agg_set:
                                new_keys.add(str(tr["trade_key"]))
                    if hasattr(self.db, "mark_whale_trade_keys_seen_batch"):
                        string_only_keys = [str(tr["trade_key"]) for tr in parsed_trades if tr.get("legacy_agg_id") is None]
                        if string_only_keys:
                            new_keys.update(await self.db.mark_whale_trade_keys_seen_batch(tid, string_only_keys))
                        elif not legacy_ids:
                            new_keys.update(await self.db.mark_whale_trade_keys_seen_batch(tid, [str(tr["trade_key"]) for tr in parsed_trades]))
                    if not new_keys and hasattr(self.db, "mark_whale_trade_seen") and legacy_ids:
                        for tr in parsed_trades:
                            if tr.get("legacy_agg_id") is not None and await self.db.mark_whale_trade_seen(legacy_tk_id, int(tr["legacy_agg_id"])):
                                new_keys.add(str(tr["trade_key"]))

                    for tr in parsed_trades:
                        tkey = str(tr["trade_key"])
                        if tkey not in new_keys:
                            continue

                        if liq is not None and liq > 0 and tr["value_usd"] > liq * WHALE_LIQUIDITY_SANITY_MULTIPLIER:
                            self.market.unit_discrepancy_count += 1
                            logger.warning(
                                "Skipped anomalous whale trade on %s (val=%s vs liq=%s)",
                                tk.get("symbol"),
                                tr["value_usd"],
                                liq,
                            )
                            continue

                        for al in token_alerts:
                            min_amt = to_decimal(al.get("min_amount_usdt")) or Decimal("0")
                            if tr["value_usd"] < min_amt:
                                continue
                            want_side = str(al.get("side") or "both").lower()
                            if want_side != "both" and want_side != tr["side"]:
                                continue
                            uid = int(al["user_id"])

                            last_f = al.get("last_fired_at")
                            if isinstance(last_f, datetime) and (now_dt - ensure_utc(last_f)).total_seconds() < WHALE_COOLDOWN_SECONDS:
                                new_pend = int(al.get("pending_count") or 0) + 1
                                al["pending_count"] = new_pend
                                await self.db.update_whale_alert(al["id"], pending_count=new_pend)
                                continue

                            extra_n = int(al.get("pending_count") or 0)
                            u_lang = normalize_lang((user_rows.get(uid) or {}).get("language") or "en")
                            msg_text = render_whale_alert_fired(
                                symbol=str(tk.get("symbol") or al.get("symbol") or ""),
                                side=tr["side"],
                                amount_usd=tr["value_usd"],
                                quantity=tr["quantity"],
                                price=tr["price"],
                                extra_count=extra_n,
                                lang=u_lang,
                                detected_at=now_dt,
                                token=tk,
                                snapshot=reg_snap,
                                venue=win_venue,
                            )
                            dkey_id = tr["legacy_agg_id"] if tr.get("legacy_agg_id") is not None else tkey
                            dkey = f"whale:{al['id']}:{dkey_id}"
                            delivery = await self._deliver_protected_alert(
                                user_id=uid,
                                alert_type="whale",
                                dedup_key=dkey,
                                text=msg_text,
                                payload_summary=f"whale {tk.get('symbol') or al.get('symbol')} {tr['side']} {tr['value_usd']} ({win_venue})",
                            )
                            if delivery == "sent":
                                fired += 1
                                record_job_deliveries(1)
                            if delivery in ("sent", "deduped", "blocked"):
                                al["last_fired_at"] = now_dt
                                al["pending_count"] = 0
                                await self.db.update_whale_alert(al["id"], last_fired_at=now_dt, pending_count=0)
                                if self.cache is not None and hasattr(self.cache, "invalidate_user_alerts"):
                                    self.cache.invalidate_user_alerts(uid)

            self.last_whale_success_at = now_dt
            self.last_whale_error = None
            self.whale_consecutive_failures = 0
            self.last_whale_stage = "idle"
            return {
                "tokens_polled": polled,
                "fired": fired,
                "yielded_budget": 1 if yielded_budget else 0,
                "outcome": "yielded_budget" if yielded_budget else "ok",
            }
        except Exception as exc:  # noqa: BLE001
            self.whale_consecutive_failures += 1
            self.last_whale_error = f"{type(exc).__name__}: {str(exc)[:180]} (stage={self.last_whale_stage})"
            raise

    # --- 3. Spike Alerts Check (bounded concurrent kline fetch + batched DB) ---
    async def check_spike_alerts(
        self,
        *,
        now_utc: datetime | None = None,
        cycle_budget_seconds: float = 20.0,
    ) -> dict[str, Any]:
        started_m = time.monotonic()
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        self.last_spike_run_at = now_dt
        if await self._is_alerts_killed():
            return {"checked": 0, "fired": 0, "skipped_killed": 1}

        all_alerts = await self.db.list_spike_alerts(enabled_only=True)
        if not all_alerts:
            return {"checked": 0, "fired": 0}

        all_uids = {int(al["user_id"]) for al in all_alerts}
        if hasattr(self.db, "get_user_alert_settings_map"):
            user_settings = await self.db.get_user_alert_settings_map(all_uids)
        else:
            user_settings = {uid: await self.db.get_user_alert_settings(uid) for uid in all_uids}

        list_res = await self.market.get_alpha_token_list(now_utc=now_dt)
        reg_snap = await self.market.ensure_registry(now_utc=now_dt)
        tokens_by_id = {str(tk["token_id"]): tk for tk in (list_res.data or [])}

        candidate_alerts: list[tuple[dict[str, Any], dict[str, Any], int, tuple[str, int]]] = []
        unique_keys: dict[tuple[str, int], dict[str, Any]] = {}
        for al in all_alerts:
            uid = int(al["user_id"])
            if not user_settings.get(uid, {}).get("spike_alert_enabled", False):
                continue
            ident = str(al.get("registry_id") or al.get("token_id") or al.get("symbol") or "").strip()
            tk = reg_snap.lookup(ident) or tokens_by_id.get(str(al.get("token_id") or ""))
            if not tk or tk.get("offline") or tk.get("offsell"):
                continue
            last_f = al.get("last_fired_at")
            if isinstance(last_f, datetime) and (now_dt - ensure_utc(last_f)).total_seconds() < SPIKE_COOLDOWN_SECONDS:
                continue
            win = 15 if int(al.get("window_minutes") or 60) == 15 else 60
            rk_id = str(tk.get("registry_id") or tk.get("token_id") or ident)
            ek = (rk_id, win)
            unique_keys[ek] = tk
            candidate_alerts.append((al, tk, win, ek))

        if not candidate_alerts:
            return {"checked": 0, "fired": 0}

        kline_sem = asyncio.Semaphore(4)
        eval_cache: dict[tuple[str, int], tuple[dict[str, Decimal] | None, str | None]] = {}

        async def _eval_one(ek: tuple[str, int], tk: dict[str, Any]) -> tuple[tuple[str, int], dict[str, Decimal] | None, str | None]:
            iv = "15m" if ek[1] == 15 else "1h"
            async with kline_sem:
                try:
                    kl_res = await asyncio.wait_for(
                        self.market.get_routed_klines(tk, iv, limit=24, now_utc=now_dt),
                        timeout=4.0,
                    )
                except asyncio.TimeoutError:
                    return ek, None, None
            src_v = str(kl_res.source or "") or None
            if kl_res.data and kl_res.data[0].get("venue"):
                src_v = str(kl_res.data[0]["venue"])
            return ek, evaluate_spike_from_klines(kl_res.data or []), src_v

        eval_results = await asyncio.gather(*(_eval_one(ek, tk) for ek, tk in unique_keys.items()))
        for ek, met, src_v in eval_results:
            eval_cache[ek] = (met, src_v)

        checked = 0
        triggered_alerts: list[tuple[dict[str, Any], dict[str, Any], int, dict[str, Decimal], str | None]] = []
        triggered_uids: set[int] = set()
        for idx, (al, tk, win, ek) in enumerate(candidate_alerts):
            if idx > 0 and idx % 500 == 0:
                await asyncio.sleep(0)
            metrics, src_v = eval_cache.get(ek, (None, None))
            if metrics is None:
                continue
            checked += 1

            min_pct = to_decimal(al.get("min_percent")) or Decimal("0")
            min_mult = to_decimal(al.get("min_volume_multiple")) or Decimal("1")
            want_dir = str(al.get("direction") or "both").lower()

            pct = metrics["pct_change"]
            vol_mult = metrics["vol_multiple"]
            if (
                min_mult > Decimal("1")
                and metrics["median_volume"] < SPIKE_MIN_MEDIAN_DUST_USD
                and metrics["last_volume"] < Decimal("200")
            ):
                continue

            dir_ok = (
                (want_dir == "up" and pct > 0)
                or (want_dir == "down" and pct < 0)
                or (want_dir == "both")
            )
            pct_ok = abs(pct) >= min_pct
            vol_ok = True if min_mult <= Decimal("1") else (vol_mult >= min_mult)
            if not (dir_ok and pct_ok and vol_ok):
                continue

            triggered_alerts.append((al, tk, win, metrics, src_v))
            triggered_uids.add(int(al["user_id"]))

        if not triggered_alerts:
            return {"checked": checked, "fired": 0}

        user_rows, access_map = await self._batch_access_map(triggered_uids, "alerts_spike", now_utc=now_dt)

        fired = 0
        yielded_budget = False
        for al, tk, win, metrics, src_v in triggered_alerts:
            if cycle_budget_seconds > 0 and (time.monotonic() - started_m) >= cycle_budget_seconds:
                yielded_budget = True
                break
            uid = int(al["user_id"])
            if not access_map.get(uid, False):
                continue

            pct = metrics["pct_change"]
            vol_mult = metrics["vol_multiple"]
            u_lang = normalize_lang((user_rows.get(uid) or {}).get("language") or "en")
            msg_text = render_spike_alert_fired(
                symbol=str(al.get("symbol") or tk.get("symbol") or ""),
                window_minutes=win,
                pct_change=pct,
                vol_multiple=vol_mult,
                price=metrics["last_price"],
                lang=u_lang,
                detected_at=now_dt,
                token=tk,
                snapshot=reg_snap,
                venue=src_v,
            )
            bucket = int(now_dt.timestamp()) // SPIKE_COOLDOWN_SECONDS
            dkey = f"spike:{al['id']}:{bucket}"
            delivery = await self._deliver_protected_alert(
                user_id=uid,
                alert_type="spike",
                dedup_key=dkey,
                text=msg_text,
                payload_summary=f"spike {al.get('symbol')} {pct:.2f}% {vol_mult:.1f}x",
            )
            if delivery == "sent":
                fired += 1
            if delivery in ("sent", "deduped", "blocked"):
                await self.db.update_spike_alert(al["id"], last_fired_at=now_dt)
                if self.cache is not None and hasattr(self.cache, "invalidate_user_alerts"):
                    self.cache.invalidate_user_alerts(uid)

        record_job_items(checked)
        if fired > 0:
            record_job_deliveries(fired)
        return {
            "checked": checked,
            "fired": fired,
            "yielded_budget": 1 if yielded_budget else 0,
            "outcome": "yielded_budget" if yielded_budget else "ok",
        }

    # --- 4. Unlock 24h Reminders ---
    async def check_unlock_reminders(self, *, now_utc: datetime | None = None) -> dict[str, int]:
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        if await self._is_alerts_killed():
            return {"checked": 0, "fired": 0}
        pending = await self.db.list_pending_unlock_reminders()
        reg_snap = await self.market.ensure_registry(now_utc=now_dt) if pending else None
        fired = 0
        for rem in pending:
            u_at = rem.get("unlock_at")
            if not isinstance(u_at, datetime):
                continue
            rem_sec = (ensure_utc(u_at) - now_dt).total_seconds()
            if rem_sec <= 0 or rem_sec > 86_400:
                continue
            uid = int(rem["user_id"])
            u_row = await self.db.get_user(uid)
            if not await self._user_can_receive_alert(uid, "details_unlocks", u_row, now_utc=now_dt):
                continue
            u_lang = normalize_lang((u_row or {}).get("language") or "en")
            sym_s = str(rem["symbol"]).strip()
            tk_u = (
                reg_snap.lookup(f"spot:{sym_s.upper()}")
                or next(iter(reg_snap.by_symbol_exact.get(sym_s.lower(), ())), None)
            ) if reg_snap is not None else None
            msg = render_unlock_reminder_fired(
                symbol=sym_s,
                unlock_at=u_at,
                lang=u_lang,
                detected_at=now_dt,
                token=tk_u,
                snapshot=reg_snap,
            )
            dkey = str(rem.get("dedup_key") or f"unlock:{rem['id']}")
            delivery = await self._deliver_protected_alert(
                user_id=uid,
                alert_type="unlock",
                dedup_key=dkey,
                text=msg,
                payload_summary=f"unlock {rem['symbol']} @ {u_at.isoformat()}",
            )
            if delivery == "sent":
                fired += 1
            if delivery in ("sent", "deduped", "blocked"):
                await self.db.mark_unlock_reminder_fired(rem["id"], fired_at=now_dt)
        return {"checked": len(pending), "fired": fired}

    async def run_all_checks(self, *, now_utc: datetime | None = None) -> dict[str, Any]:
        p = await self.check_price_alerts(now_utc=now_utc)
        w = await self.check_whale_alerts(now_utc=now_utc)
        s = await self.check_spike_alerts(now_utc=now_utc)
        u = await self.check_unlock_reminders(now_utc=now_utc)
        return {"price": p, "whale": w, "spike": s, "unlock": u}
