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
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError

from bot.formatting import ensure_utc, escape
from bot.i18n import normalize_lang
from bot.services.market_data import (
    MarketDataService,
    format_compact_number,
    format_compact_usd,
    format_dhaka_date_human,
    format_dhaka_timestamp_line,
    format_token_price,
    to_decimal,
)
from bot.ui import mark_protected_notification_message

logger = logging.getLogger(__name__)

PRICE_REPEAT_HYSTERESIS_RATIO = Decimal("0.005")  # 0.5% re-arm band for repeat price alerts
WHALE_COOLDOWN_SECONDS = 300  # 5-minute per-user+token summary cooldown
SPIKE_COOLDOWN_SECONDS = 3600  # 60-minute per-user+token cooldown
WHALE_LIQUIDITY_SANITY_MULTIPLIER = Decimal("20")


# ------------------------------------------------------------------
# Exact Section 9 Notification Templates (BN & EN)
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
) -> str:
    norm = normalize_lang(lang)
    p_str = format_token_price(reached_price)
    t_str = format_token_price(target_price)
    ts_str = format_dhaka_timestamp_line(detected_at, norm)
    sym = escape(str(symbol).upper())
    is_below = str(direction).lower() == "below"

    if norm == "bn":
        if is_below:
            line1 = f"🔔 <b>Price Alert:</b> {sym} এখন <b>{p_str}</b> — তোমার target {t_str}-এর নিচে নেমেছে"
        else:
            line1 = f"🔔 <b>Price Alert:</b> {sym} এখন <b>{p_str}</b> — তোমার target {t_str} পৌঁছেছে"
        lines = [line1]
        if one_shot:
            lines.append("এই alert-টি এখন বন্ধ হয়ে গেছে")
        lines.append(f"🕐 {ts_str}")
        return "\n".join(lines)

    if is_below:
        line1 = f"🔔 <b>Price Alert:</b> {sym} is now <b>{p_str}</b> — fell below your target {t_str}"
    else:
        line1 = f"🔔 <b>Price Alert:</b> {sym} is now <b>{p_str}</b> — your target {t_str} reached"
    lines = [line1]
    if one_shot:
        lines.append("This alert is now turned off")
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
) -> str:
    norm = normalize_lang(lang)
    sym = escape(str(symbol).upper())
    amt_str = format_compact_usd(amount_usd)
    qty_str = format_compact_number(quantity)
    p_str = format_token_price(price)
    ts_str = format_dhaka_timestamp_line(detected_at, norm)
    is_sell = str(side).lower() == "sell"

    if norm == "bn":
        side_bn = "বেচা (sell)" if is_sell else "কেনা (buy)"
        lines = [
            f"🐋 <b>Whale Alert:</b> {sym}-এ বড় <b>{amt_str}</b> {side_bn} হয়েছে",
            f"পরিমাণ: {qty_str} {sym} · দাম {p_str}",
        ]
        if extra_count > 0:
            lines.append(f"এর মধ্যে আরও {extra_count}টি বড় trade হয়েছে")
        lines.append(f"🕐 {ts_str}")
        return "\n".join(lines)

    side_en = "sell" if is_sell else "buy"
    lines = [
        f"🐋 <b>Whale Alert:</b> big <b>{amt_str}</b> {side_en} in {sym}",
        f"Quantity: {qty_str} {sym} · Price {p_str}",
    ]
    if extra_count > 0:
        lines.append(f"Plus {extra_count} more big trades in this period")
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
) -> str:
    norm = normalize_lang(lang)
    sym = escape(str(symbol).upper())
    p_str = format_token_price(price)
    abs_pct = abs(pct_change).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    mult_q = vol_multiple.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    ts_str = format_dhaka_timestamp_line(detected_at, norm)
    is_up = pct_change >= 0

    if norm == "bn":
        win_bn = "১৫ মিনিট" if int(window_minutes) == 15 else "১ ঘণ্টা"
        verb = "বেড়েছে" if is_up else "কমেছে"
        return (
            f"⚡ <b>Spike Alert:</b> {sym} {win_bn}-এ <b>{abs_pct}%</b> {verb}, "
            f"volume স্বাভাবিকের <b>{mult_q}</b> গুণ\n"
            f"এখন দাম: {p_str}\n"
            f"🕐 {ts_str}"
        )

    win_en = "15m" if int(window_minutes) == 15 else "1h"
    sign = "+" if is_up else "-"
    return (
        f"⚡ <b>Spike Alert:</b> {sym} moved <b>{sign}{abs_pct}%</b> in {win_en}, "
        f"volume <b>{mult_q}x</b> normal\n"
        f"Price now: {p_str}\n"
        f"🕐 {ts_str}"
    )


def render_unlock_reminder_fired(
    *,
    symbol: str,
    unlock_at: datetime,
    lang: str,
    detected_at: datetime,
) -> str:
    norm = normalize_lang(lang)
    sym = escape(str(symbol).upper())
    d_str = format_dhaka_date_human(unlock_at, norm)
    ts_str = format_dhaka_timestamp_line(detected_at, norm)
    if norm == "bn":
        return (
            f"🔓 <b>Unlock রিমাইন্ডার:</b> {sym}-এর পরবর্তী unlock আগামী ২৪ ঘণ্টার মধ্যে ({d_str})\n"
            f"🕐 {ts_str}"
        )
    return (
        f"🔓 <b>Unlock Reminder:</b> {sym} next unlock is within 24 hours ({d_str})\n"
        f"🕐 {ts_str}"
    )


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

    async def _deliver_protected_alert(
        self,
        *,
        user_id: int,
        alert_type: str,
        dedup_key: str,
        text: str,
        payload_summary: str,
    ) -> str:
        """Send one protected alert message with DB dedup, 429 retry_after, and 403 block handling."""
        if await self.db.has_alert_delivery(dedup_key):
            return "deduped"
        if self.bot is None:
            return "skipped"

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

        await self.db.record_alert_delivery(
            user_id=int(user_id),
            alert_type=alert_type,
            dedup_key=dedup_key,
            payload_summary=payload_summary,
            delivery_status=status,
            error_class=err_cls,
        )
        return status

    # --- 1. Price Alerts Check (60s cadence, 1 shared snapshot) ---
    async def check_price_alerts(self, *, now_utc: datetime | None = None) -> dict[str, int]:
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        self.last_price_run_at = now_dt
        if await self._is_alerts_killed():
            return {"checked": 0, "fired": 0, "skipped_killed": 1}

        alerts = await self.db.list_price_alerts(enabled_only=True)
        if not alerts:
            return {"checked": 0, "fired": 0}

        list_res = await self.market.get_alpha_token_list(now_utc=now_dt)
        if not list_res.data:
            return {"checked": 0, "fired": 0}

        tokens_by_id = {str(tk["token_id"]): tk for tk in list_res.data}
        settings_cache: dict[int, dict[str, Any]] = {}
        user_cache: dict[int, dict[str, Any] | None] = {}
        access_cache: dict[int, bool] = {}

        checked = 0
        fired = 0
        for al in alerts:
            uid = int(al["user_id"])
            tid = str(al["token_id"])
            tk = tokens_by_id.get(tid)
            if not tk or tk.get("offline") or tk.get("offsell"):
                continue
            cur_price = to_decimal(tk.get("price"))
            if cur_price is None or cur_price <= 0:
                continue
            checked += 1

            if uid not in settings_cache:
                settings_cache[uid] = await self.db.get_user_alert_settings(uid)
            if not settings_cache[uid].get("price_alert_enabled", False):
                continue

            if uid not in user_cache:
                user_cache[uid] = await self.db.get_user(uid)
            if uid not in access_cache:
                access_cache[uid] = await self._user_can_receive_alert(
                    uid, "alerts_price", user_cache[uid], now_utc=now_dt
                )
            if not access_cache[uid]:
                continue

            target = to_decimal(al.get("target_price"))
            if target is None or target <= 0:
                continue
            direction = str(al.get("direction") or "above").lower()
            prev = to_decimal(al.get("last_checked_price"))
            repeat_mode = bool(al.get("repeat_mode", False))
            armed = bool(al.get("armed", True))

            # Repeat hysteresis re-arm check
            if repeat_mode and not armed:
                rearm_up = direction == "above" and cur_price <= target * (Decimal("1") - PRICE_REPEAT_HYSTERESIS_RATIO)
                rearm_dn = direction == "below" and cur_price >= target * (Decimal("1") + PRICE_REPEAT_HYSTERESIS_RATIO)
                if rearm_up or rearm_dn:
                    armed = True
                    await self.db.update_price_alert(al["id"], armed=True, last_checked_price=cur_price)
                else:
                    await self.db.update_price_alert(al["id"], last_checked_price=cur_price)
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
                await self.db.update_price_alert(al["id"], last_checked_price=cur_price)
                continue

            # Deterministic restart-safe dedup key (one-shot uses alert id alone; repeat uses armed episode bucket)
            if not repeat_mode:
                dkey = f"price:{al['id']}:oneshot"
            else:
                prev_trig_ts = int(ensure_utc(al["triggered_at"]).timestamp()) if isinstance(al.get("triggered_at"), datetime) else 0
                dkey = f"price:{al['id']}:rep:{prev_trig_ts}"

            u_lang = normalize_lang((user_cache[uid] or {}).get("language") or "en")
            msg_text = render_price_alert_fired(
                symbol=str(al.get("symbol") or tk.get("symbol") or ""),
                reached_price=cur_price,
                target_price=target,
                direction=direction,
                one_shot=not repeat_mode,
                lang=u_lang,
                detected_at=now_dt,
            )
            delivery = await self._deliver_protected_alert(
                user_id=uid,
                alert_type="price",
                dedup_key=dkey,
                text=msg_text,
                payload_summary=f"price {al.get('symbol')} {direction} {target} @ {cur_price}",
            )
            if delivery == "sent":
                fired += 1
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

        return {"checked": checked, "fired": fired}

    # --- 2. Whale Alerts Check (polled ONLY for watched tokens!) ---
    async def check_whale_alerts(self, *, now_utc: datetime | None = None) -> dict[str, int]:
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        self.last_whale_run_at = now_dt
        if await self._is_alerts_killed():
            self.watched_whale_tokens_count = 0
            return {"tokens_polled": 0, "fired": 0, "skipped_killed": 1}

        all_alerts = await self.db.list_whale_alerts(enabled_only=True)
        if not all_alerts:
            self.watched_whale_tokens_count = 0
            return {"tokens_polled": 0, "fired": 0}

        # Filter to alerts whose user master whale switch is ON
        active_by_token: dict[str, list[dict[str, Any]]] = {}
        user_settings: dict[int, dict[str, Any]] = {}
        user_rows: dict[int, dict[str, Any] | None] = {}
        for al in all_alerts:
            uid = int(al["user_id"])
            if uid not in user_settings:
                user_settings[uid] = await self.db.get_user_alert_settings(uid)
            if not user_settings[uid].get("whale_alert_enabled", False):
                continue
            tid = str(al.get("token_id") or "").strip()
            if not tid:
                continue
            active_by_token.setdefault(tid, []).append(al)

        self.watched_whale_tokens_count = len(active_by_token)
        if not active_by_token:
            return {"tokens_polled": 0, "fired": 0}

        list_res = await self.market.get_alpha_token_list(now_utc=now_dt)
        tokens_by_id = {str(tk["token_id"]): tk for tk in (list_res.data or [])}

        polled = 0
        fired = 0
        for tid, token_alerts in active_by_token.items():
            tk = tokens_by_id.get(tid)
            if not tk or tk.get("offline") or tk.get("offsell"):
                continue
            from_id = self._last_agg_id_by_token.get(tid)
            tr_res = await self.market.get_alpha_agg_trades(tk, from_id=from_id, limit=50)
            if not tr_res.ok or not isinstance(tr_res.data, list):
                continue
            polled += 1
            liq = to_decimal(tk.get("liquidity"))

            parsed_trades = [t for t in (classify_agg_trade(r) for r in tr_res.data if isinstance(r, dict)) if t]
            parsed_trades.sort(key=lambda t: t["agg_id"])
            for tr in parsed_trades:
                agg_id = tr["agg_id"]
                self._last_agg_id_by_token[tid] = max(self._last_agg_id_by_token.get(tid, 0), agg_id + 1)

                # Restart-safe DB dedup per (token_id, aggregate_trade_id)
                is_new = await self.db.mark_whale_trade_seen(tid, agg_id)
                if not is_new:
                    continue

                # Unit / liquidity sanity guard (Section 7.8)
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
                    if uid not in user_rows:
                        user_rows[uid] = await self.db.get_user(uid)
                    if not await self._user_can_receive_alert(uid, "alerts_whale", user_rows[uid], now_utc=now_dt):
                        continue

                    # 5-minute anti-spam cooldown with accurate summary count!
                    last_f = al.get("last_fired_at")
                    if isinstance(last_f, datetime) and (now_dt - ensure_utc(last_f)).total_seconds() < WHALE_COOLDOWN_SECONDS:
                        new_pend = int(al.get("pending_count") or 0) + 1
                        al["pending_count"] = new_pend
                        await self.db.update_whale_alert(al["id"], pending_count=new_pend)
                        continue

                    extra_n = int(al.get("pending_count") or 0)
                    u_lang = normalize_lang((user_rows[uid] or {}).get("language") or "en")
                    msg_text = render_whale_alert_fired(
                        symbol=str(al.get("symbol") or tk.get("symbol") or ""),
                        side=tr["side"],
                        amount_usd=tr["value_usd"],
                        quantity=tr["quantity"],
                        price=tr["price"],
                        extra_count=extra_n,
                        lang=u_lang,
                        detected_at=now_dt,
                    )
                    dkey = f"whale:{al['id']}:{agg_id}"
                    delivery = await self._deliver_protected_alert(
                        user_id=uid,
                        alert_type="whale",
                        dedup_key=dkey,
                        text=msg_text,
                        payload_summary=f"whale {al.get('symbol')} {tr['side']} {tr['value_usd']}",
                    )
                    if delivery == "sent":
                        fired += 1
                    if delivery in ("sent", "deduped", "blocked"):
                        al["last_fired_at"] = now_dt
                        al["pending_count"] = 0
                        await self.db.update_whale_alert(al["id"], last_fired_at=now_dt, pending_count=0)

        return {"tokens_polled": polled, "fired": fired}

    # --- 3. Spike Alerts Check (shared cached klines + 60m cooldown) ---
    async def check_spike_alerts(self, *, now_utc: datetime | None = None) -> dict[str, int]:
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        self.last_spike_run_at = now_dt
        if await self._is_alerts_killed():
            return {"checked": 0, "fired": 0, "skipped_killed": 1}

        all_alerts = await self.db.list_spike_alerts(enabled_only=True)
        if not all_alerts:
            return {"checked": 0, "fired": 0}

        list_res = await self.market.get_alpha_token_list(now_utc=now_dt)
        tokens_by_id = {str(tk["token_id"]): tk for tk in (list_res.data or [])}
        user_settings: dict[int, dict[str, Any]] = {}
        user_rows: dict[int, dict[str, Any] | None] = {}
        eval_cache: dict[tuple[str, int], dict[str, Decimal] | None] = {}

        checked = 0
        fired = 0
        for al in all_alerts:
            uid = int(al["user_id"])
            if uid not in user_settings:
                user_settings[uid] = await self.db.get_user_alert_settings(uid)
            if not user_settings[uid].get("spike_alert_enabled", False):
                continue

            tid = str(al.get("token_id") or "").strip()
            tk = tokens_by_id.get(tid)
            if not tk or tk.get("offline") or tk.get("offsell"):
                continue

            # 60-minute restart-safe cooldown stored in spike_alerts.last_fired_at
            last_f = al.get("last_fired_at")
            if isinstance(last_f, datetime) and (now_dt - ensure_utc(last_f)).total_seconds() < SPIKE_COOLDOWN_SECONDS:
                continue

            win = 15 if int(al.get("window_minutes") or 60) == 15 else 60
            iv = "15m" if win == 15 else "1h"
            ek = (tid, win)
            if ek not in eval_cache:
                kl_res = await self.market.get_alpha_klines(tk, iv, limit=24, now_utc=now_dt)
                eval_cache[ek] = evaluate_spike_from_klines(kl_res.data or [])
            metrics = eval_cache[ek]
            if metrics is None:
                continue
            checked += 1

            min_pct = to_decimal(al.get("min_percent")) or Decimal("0")
            min_mult = to_decimal(al.get("min_volume_multiple")) or Decimal("1")
            want_dir = str(al.get("direction") or "both").lower()

            pct = metrics["pct_change"]
            vol_mult = metrics["vol_multiple"]

            dir_ok = (
                (want_dir == "up" and pct > 0)
                or (want_dir == "down" and pct < 0)
                or (want_dir == "both")
            )
            pct_ok = abs(pct) >= min_pct
            vol_ok = True if min_mult <= Decimal("1") else (vol_mult >= min_mult)
            if not (dir_ok and pct_ok and vol_ok):
                continue

            if uid not in user_rows:
                user_rows[uid] = await self.db.get_user(uid)
            if not await self._user_can_receive_alert(uid, "alerts_spike", user_rows[uid], now_utc=now_dt):
                continue

            u_lang = normalize_lang((user_rows[uid] or {}).get("language") or "en")
            msg_text = render_spike_alert_fired(
                symbol=str(al.get("symbol") or tk.get("symbol") or ""),
                window_minutes=win,
                pct_change=pct,
                vol_multiple=vol_mult,
                price=metrics["last_price"],
                lang=u_lang,
                detected_at=now_dt,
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

        return {"checked": checked, "fired": fired}

    # --- 4. Unlock 24h Reminders ---
    async def check_unlock_reminders(self, *, now_utc: datetime | None = None) -> dict[str, int]:
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        if await self._is_alerts_killed():
            return {"checked": 0, "fired": 0}
        pending = await self.db.list_pending_unlock_reminders()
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
            msg = render_unlock_reminder_fired(
                symbol=str(rem["symbol"]),
                unlock_at=u_at,
                lang=u_lang,
                detected_at=now_dt,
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
