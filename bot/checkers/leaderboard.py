"""Spot Tournament leaderboard engine with SHA256 change detection & instant alerts (§6)."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.checkers.http_client import OfficialBinanceClient
from bot.services.events import parse_money_amount_and_token

logger = logging.getLogger(__name__)

_CAP_RE = re.compile(
    r"capped\s+at\s+\$?([0-9][0-9,]*(?:\.[0-9]+)?)\s*([A-Za-z][A-Za-z0-9]{1,12})?",
    re.IGNORECASE,
)
_VOLUME_CLEAN_RE = re.compile(r"[^0-9.]")

# Bounded cache keyed by (snapshot_hash, proportional_pool, token, cap)
_AFTER_1000_COMPUTE_CACHE: dict[tuple[str, str, str, str], dict[str, Any] | None] = {}
# Bounded cache of raw after-1000 aggregates keyed by snapshot_hash
_AFTER_1000_RAW_BY_HASH: dict[str, dict[str, Any]] = {}
_MAX_AFTER_1000_CACHE = 512


def _parse_volume_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw >= 0 else None
    if isinstance(raw, (int, float)):
        try:
            d = Decimal(str(raw))
            return d if d >= 0 else None
        except InvalidOperation:
            return None
    cleaned = _VOLUME_CLEAN_RE.sub("", str(raw).strip())
    if not cleaned or cleaned.count(".") > 1:
        return None
    try:
        d = Decimal(cleaned)
        return d if d >= 0 else None
    except InvalidOperation:
        return None


def extract_proportional_tier(
    detail: dict[str, Any], event: dict[str, Any]
) -> tuple[Decimal | None, str | None, Decimal | None]:
    """Extract (proportional_pool_amount, token, cap_per_user) from stored Spot event data."""
    extra = detail.get("extra_json") or {}
    default_tok = (event.get("prize_token") or "").strip().upper() or None

    if extra.get("proportional_pool_amount") is not None:
        try:
            pool_amt = Decimal(str(extra["proportional_pool_amount"]))
            tok = str(extra.get("proportional_pool_token") or default_tok or "").strip().upper() or None
            cap_raw = extra.get("proportional_cap_per_user")
            cap = Decimal(str(cap_raw)) if cap_raw is not None else None
            if pool_amt > 0:
                return pool_amt, tok, cap
        except InvalidOperation:
            pass

    for row in detail.get("rank_table_json") or []:
        if not isinstance(row, dict):
            continue
        rng = str(row.get("rank_range") or "").lower()
        note = str(row.get("note") or "")
        reward_str = str(row.get("reward") or "")
        if "remaining" in rng or "proportional" in note.lower() or "after 1,000" in rng or "after 1000" in rng:
            pool_amt: Decimal | None = None
            tok: str | None = None
            if row.get("amount") is not None:
                try:
                    pool_amt = Decimal(str(row["amount"]))
                except InvalidOperation:
                    pool_amt = None
                tok = str(row.get("token") or default_tok or "").strip().upper() or None
            else:
                pool_amt, tok = parse_money_amount_and_token(reward_str)
                tok = tok or default_tok

            cap: Decimal | None = None
            cap_m = _CAP_RE.search(f"{note} {reward_str}")
            if cap_m:
                try:
                    cap = Decimal(cap_m.group(1).replace(",", ""))
                except InvalidOperation:
                    cap = None
            if pool_amt is not None and pool_amt > 0:
                return pool_amt, tok, cap

    return None, default_tok, None


def calculate_after_1000_stats(
    ranked_entries: list[dict[str, Any]],
    proportional_pool: Decimal | str | None,
    token: str | None,
    cap_per_user: Decimal | str | None = None,
) -> dict[str, Any] | None:
    """Compute exact Decimal stats for participants ranked after 1,000th.

    Returns None if no valid ranked entries after 1,000 exist or their combined volume is <= 0
    (never fabricates 0 as real data).
    """
    if not ranked_entries:
        return None
    count = 0
    total_vol = Decimal("0")
    for item in ranked_entries:
        if not isinstance(item, dict):
            continue
        try:
            rank = int(item.get("rank"))
        except (TypeError, ValueError):
            continue
        if rank <= 1000:
            continue
        vol = _parse_volume_decimal(
            item.get("volume")
            if item.get("volume") is not None
            else item.get("tradeVolume")
            if item.get("tradeVolume") is not None
            else item.get("score")
        )
        if vol is None or vol <= 0:
            continue
        count += 1
        total_vol += vol

    if count <= 0 or total_vol <= 0:
        return None

    pool_dec: Decimal | None = None
    if proportional_pool is not None:
        try:
            pool_dec = (
                proportional_pool
                if isinstance(proportional_pool, Decimal)
                else Decimal(str(proportional_pool))
            )
        except InvalidOperation:
            pool_dec = None

    cap_dec: Decimal | None = None
    if cap_per_user is not None:
        try:
            cap_dec = (
                cap_per_user
                if isinstance(cap_per_user, Decimal)
                else Decimal(str(cap_per_user))
            )
        except InvalidOperation:
            cap_dec = None

    reward_per_1000: Decimal | None = None
    if pool_dec is not None and pool_dec > 0:
        reward_per_1000 = (pool_dec / total_vol) * Decimal("1000")

    return {
        "after_1000_count": count,
        "after_1000_total_volume": total_vol,
        "reward_per_1000": reward_per_1000,
        "token": (token or "").strip().upper() or None,
        "cap_per_user": cap_dec,
    }


def _store_after_1000_raw(snapshot_hash: str, raw_agg: dict[str, Any]) -> None:
    if len(_AFTER_1000_RAW_BY_HASH) >= _MAX_AFTER_1000_CACHE:
        _AFTER_1000_RAW_BY_HASH.clear()
    _AFTER_1000_RAW_BY_HASH[snapshot_hash] = raw_agg


def get_cached_after_1000_stats(
    snapshot: dict[str, Any] | None,
    detail: dict[str, Any],
    event: dict[str, Any],
) -> dict[str, Any] | None:
    """Return exact After-Top-1,000 stats cached per snapshot_hash (recomputes only on hash change)."""
    if not snapshot:
        return None

    pool_amt, token, cap = extract_proportional_tier(detail, event)
    snap_hash = str(snapshot.get("snapshot_hash") or "").strip()
    cache_key = (
        snap_hash,
        str(pool_amt) if pool_amt is not None else "",
        token or "",
        str(cap) if cap is not None else "",
    )
    if snap_hash and cache_key in _AFTER_1000_COMPUTE_CACHE:
        cached = _AFTER_1000_COMPUTE_CACHE[cache_key]
        return dict(cached) if cached is not None else None

    result: dict[str, Any] | None = None
    ranked_entries = snapshot.get("ranked_entries") or snapshot.get("after_1000_entries")
    raw_count = snapshot.get("after_1000_count")
    raw_vol = snapshot.get("after_1000_total_volume")
    lb_ts = snapshot.get("binance_updated_at") or snapshot.get("fetched_at")

    if ranked_entries is None and (raw_count is None or raw_vol is None) and snap_hash:
        stored = _AFTER_1000_RAW_BY_HASH.get(snap_hash)
        if stored:
            raw_count = stored.get("after_1000_count")
            raw_vol = stored.get("after_1000_total_volume")
            lb_ts = stored.get("binance_updated_at") or lb_ts

    if isinstance(ranked_entries, list) and ranked_entries:
        result = calculate_after_1000_stats(ranked_entries, pool_amt, token, cap)
    elif raw_count is not None and raw_vol is not None:
        try:
            cnt = int(raw_count)
            vol = _parse_volume_decimal(raw_vol)
            if cnt > 0 and vol is not None and vol > 0:
                reward_per_1000 = (
                    (pool_amt / vol) * Decimal("1000")
                    if pool_amt is not None and pool_amt > 0
                    else None
                )
                result = {
                    "after_1000_count": cnt,
                    "after_1000_total_volume": vol,
                    "reward_per_1000": reward_per_1000,
                    "token": token,
                    "cap_per_user": cap,
                }
        except (TypeError, ValueError):
            result = None

    if result is not None:
        result["leaderboard_updated_at"] = lb_ts

    if snap_hash:
        if len(_AFTER_1000_COMPUTE_CACHE) >= _MAX_AFTER_1000_CACHE:
            _AFTER_1000_COMPUTE_CACHE.clear()
        _AFTER_1000_COMPUTE_CACHE[cache_key] = dict(result) if result is not None else None

    return result


def compute_leaderboard_hash(
    top_10: list[dict[str, Any]],
    total_participants: int | None,
    total_volume: Decimal | None,
    after_1000_count: int | None = None,
    after_1000_total_volume: Decimal | None = None,
) -> str:
    """Canonical SHA256 hash of Top 10 + totals + optional After-Top-1,000 summary (§6.3)."""
    canonical_top = [
        {
            "rank": int(row["rank"]),
            "user_masked": str(row.get("user_masked", "")).strip(),
            "volume": str(row.get("volume", "")).strip(),
            "reward": str(row.get("reward", "")).strip(),
        }
        for row in top_10[:10]
    ]
    payload: dict[str, Any] = {
        "top_10": canonical_top,
        "total_participants": int(total_participants) if total_participants is not None else None,
        "total_volume": str(total_volume) if total_volume is not None else None,
    }
    if after_1000_count is not None or after_1000_total_volume is not None:
        payload["after_1000_count"] = int(after_1000_count) if after_1000_count is not None else None
        payload["after_1000_total_volume"] = (
            str(after_1000_total_volume) if after_1000_total_volume is not None else None
        )
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def parse_leaderboard_json(
    data: dict[str, Any],
) -> tuple[list[dict[str, Any]], int | None, Decimal | None] | None:
    """Parse official Binance campaign/leaderboard JSON response."""
    root = data.get("data") if isinstance(data.get("data"), dict) else data
    raw_list = (
        root.get("topList")
        or root.get("rankList")
        or root.get("leaderboard")
        or root.get("list")
    )
    if not isinstance(raw_list, list) or not raw_list:
        return None

    top_10: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_list[:10], start=1):
        if not isinstance(item, dict):
            continue
        rank = item.get("rank") or idx
        # Preserve Binance's exact masked identifier — never de-anonymize (§6.1)
        user_masked = (
            item.get("nickName")
            or item.get("userMasked")
            or item.get("uidMasked")
            or item.get("userName")
            or item.get("account")
        )
        volume = item.get("volume") or item.get("score") or item.get("tradeVolume")
        reward = item.get("reward") or item.get("estimatedReward") or ""
        if user_masked is None or volume is None:
            return None  # Incomplete parse -> do NOT write partial snapshot (§6.3)
        top_10.append(
            {
                "rank": int(rank),
                "user_masked": str(user_masked),
                "volume": str(volume),
                "reward": str(reward) if reward else "",
            }
        )

    if not top_10:
        return None

    # Only trust explicit participant count fields; never guess from generic pagination 'total' or 0 (§0.1)
    total_p = (
        root.get("totalParticipants")
        if root.get("totalParticipants") is not None
        else root.get("participantCount")
        if root.get("participantCount") is not None
        else root.get("totalUsers")
    )
    total_participants: int | None = None
    if total_p is not None:
        try:
            parsed_tp = int(total_p)
            if parsed_tp > 0:
                total_participants = parsed_tp
        except (TypeError, ValueError):
            total_participants = None

    total_v = root.get("totalVolume")
    total_volume: Decimal | None = None
    if total_v is not None:
        try:
            total_volume = Decimal(str(total_v).replace(",", ""))
        except InvalidOperation:
            total_volume = None

    return top_10, total_participants, total_volume


class LeaderboardChecker:
    """Polls official Spot Tournament leaderboards every 5 minutes and on Refresh (§6)."""

    def __init__(
        self,
        http_client: OfficialBinanceClient,
        db: Any,
        notifier: Any,
        cache: Any | None = None,
        error_log: Any | None = None,
    ) -> None:
        self.http = http_client
        self.db = db
        self.notifier = notifier
        self.cache = cache
        self.error_log = error_log

    async def process_snapshot(
        self,
        event: dict[str, Any],
        top_10: list[dict[str, Any]],
        total_participants: int | None = None,
        total_volume: Decimal | None = None,
        *,
        ranked_entries: list[dict[str, Any]] | None = None,
        after_1000_count: int | None = None,
        after_1000_total_volume: Decimal | None = None,
        binance_updated_at: datetime | None = None,
    ) -> bool:
        """Compare snapshot hash against DB; insert & notify immediately if changed (§6.3).

        Returns True if a new snapshot was written and notification triggered.
        """
        # §6.5: Never run leaderboard engine on Alpha Trading Competitions unless explicitly enabled
        if event.get("event_type") == "alpha_trading":
            return False
        if not top_10:
            return False

        if ranked_entries and (after_1000_count is None or after_1000_total_volume is None):
            computed = calculate_after_1000_stats(ranked_entries, None, None)
            if computed is not None:
                after_1000_count = computed["after_1000_count"]
                after_1000_total_volume = computed["after_1000_total_volume"]

        snap_hash = compute_leaderboard_hash(
            top_10,
            total_participants,
            total_volume,
            after_1000_count=after_1000_count,
            after_1000_total_volume=after_1000_total_volume,
        )
        latest = await self.db.get_latest_leaderboard(event["id"])
        if latest and latest.get("snapshot_hash") == snap_hash:
            return False  # Unchanged -> NO DB write, NO notification (§6.3)

        if after_1000_count is not None and after_1000_total_volume is not None:
            _store_after_1000_raw(
                snap_hash,
                {
                    "after_1000_count": after_1000_count,
                    "after_1000_total_volume": after_1000_total_volume,
                    "binance_updated_at": binance_updated_at,
                },
            )

        await self.db.insert_leaderboard_snapshot(
            event_id=event["id"],
            snapshot_hash=snap_hash,
            top_10=top_10[:10],
            total_participants=total_participants,
            total_volume=total_volume,
        )
        if self.cache is not None:
            self.cache.invalidate_event(str(event["id"]), event.get("subcategory_id"))
        logger.info(
            "Leaderboard changed for event_id=%s (hash=%s); sending alert",
            event["id"],
            snap_hash[:12],
        )
        if self.notifier is not None:
            await self.notifier.notify_leaderboard_update(event, snap_hash, top_10[:10])
        return True

    async def fetch_official_leaderboard(
        self, event: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], int | None, Decimal | None] | None:
        """Fetch official Binance leaderboard endpoint or embedded JSON from campaign page."""
        url = event.get("leaderboard_url") or event.get("official_url")
        if not url:
            return None

        # 1. If leaderboard_url points directly to a Binance JSON API
        if "/bapi/" in url:
            data = await self.http.get_json(url, raise_on_error=True)
            if data:
                return parse_leaderboard_json(data)
            return None

        # 2. Otherwise inspect embedded JSON state on the official Binance campaign page
        page_html = await self.http.get_text(url, raise_on_error=True)
        if not page_html:
            return None
        for pattern in (
            r'<script[^>]+id="__APP_DATA"[^>]*>(.*?)</script>',
            r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>',
        ):
            m = re.search(pattern, page_html, re.DOTALL)
            if m:
                try:
                    blob = json.loads(m.group(1))
                    parsed = self._search_embedded_blob(blob)
                    if parsed:
                        return parsed
                except ValueError:
                    continue
        return None

    def _search_embedded_blob(
        self, node: Any
    ) -> tuple[list[dict[str, Any]], int | None, Decimal | None] | None:
        if isinstance(node, dict):
            if any(k in node for k in ("topList", "rankList", "leaderboard")):
                parsed = parse_leaderboard_json(node)
                if parsed:
                    return parsed
            for val in node.values():
                found = self._search_embedded_blob(val)
                if found:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = self._search_embedded_blob(item)
                if found:
                    return found
        return None

    async def check_event(self, event: dict[str, Any], *, raise_on_error: bool = False) -> bool:
        if event.get("event_type") != "spot_tournament":
            return False
        if event.get("status") != "running" or event.get("is_hidden") or event.get("needs_review"):
            return False
        try:
            fetched = await self.fetch_official_leaderboard(event)
            if not fetched:
                return False
            top_10, total_p, total_v = fetched
            return await self.process_snapshot(event, top_10, total_p, total_v)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Leaderboard poll failed for event_id=%s: %s", event.get("id"), exc
            )
            if self.error_log is not None:
                await self.error_log.log(
                    severity="ERROR",
                    component="leaderboard",
                    error_type=type(exc).__name__,
                    message=str(exc),
                    exc=exc,
                    event_id=str(event.get("id")) if event.get("id") else None,
                    bot_action="kept last good snapshot",
                )
            if raise_on_error:
                raise
            return False

    async def run_once(self) -> int:
        updated = 0
        attempted = 0
        failed = 0
        last_err: str | None = None
        try:
            events = await self.db.list_active_events_by_type("spot_tournament")
            for ev in events:
                if ev.get("status") == "running":
                    attempted += 1
                    try:
                        if await self.check_event(ev, raise_on_error=True):
                            updated += 1
                    except Exception as ev_exc:  # noqa: BLE001
                        failed += 1
                        last_err = str(ev_exc)
            if attempted > 0 and failed == attempted:
                await self.db.record_checker_run(
                    "leaderboard", False, last_err or "all leaderboard checks failed"
                )
            else:
                await self.db.record_checker_run("leaderboard", True)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Leaderboard checker run failed: %s", exc)
            await self.db.record_checker_run("leaderboard", False, str(exc))
            if self.error_log is not None:
                await self.error_log.log(
                    severity="ERROR",
                    component="leaderboard",
                    error_type=type(exc).__name__,
                    message=str(exc),
                    exc=exc,
                    bot_action="kept last good snapshots",
                )
        return updated
