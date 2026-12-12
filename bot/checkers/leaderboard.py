"""Spot Tournament leaderboard engine with growth-paas pagination, After-Top-1,000 Decimal math & SHA256 alerts (§6)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlparse

from bot.checkers.http_client import FetchError, OfficialBinanceClient
from bot.services.events import parse_money_amount_and_token

logger = logging.getLogger(__name__)

# Official Binance Spot Trading Tournament leaderboard endpoints (live-verified via network capture + plain HTTP)
GROWTH_PAAS_SUMMARY_URL = (
    "https://www.binance.com/bapi/growth/v1/friendly/growth-paas/resource/summary/list"
)
GROWTH_PAAS_PARTICIPANT_URL = (
    "https://www.binance.com/bapi/growth/v1/friendly/growth-paas/resource/summary/participant/list"
)
# Verified max pageSize accepted by Binance growth-paas (200/500 return HTTP 400 "illegal parameter")
GROWTH_PAAS_MAX_PAGE_SIZE = 100
LEADERBOARD_PAGE_CONCURRENCY = 2
LEADERBOARD_PAGE_DELAY_RANGE = (0.15, 0.35)
LEADERBOARD_MAX_PAGES = 100
MANUAL_UPDATE_COOLDOWN_SECONDS = 60.0
LANDING_HTML_ATTEMPT_COOLDOWN_SECONDS = 3600.0
TIER_CUTOFF_RANKS = (20, 50, 200, 1000)

_CAP_RE = re.compile(
    r"capped\s+at\s+\$?([0-9][0-9,]*(?:\.[0-9]+)?)\s*([A-Za-z][A-Za-z0-9]{1,12})?",
    re.IGNORECASE,
)
_VOLUME_CLEAN_RE = re.compile(r"[^0-9.]")
_RESOURCE_ID_RE = re.compile(r"\b(\d{6,15})\b")

# Bounded cache keyed by (snapshot_hash, proportional_pool, token, cap, detail_source, detail_updated)
_AFTER_1000_COMPUTE_CACHE: dict[tuple[str, ...], dict[str, Any] | None] = {}
# Bounded cache of raw after-1000 aggregates keyed by snapshot_hash
_AFTER_1000_RAW_BY_HASH: dict[str, dict[str, Any]] = {}
_MAX_AFTER_1000_CACHE = 512


@dataclass
class LeaderboardFetchResult:
    """Complete verified leaderboard fetch result (never partial)."""

    top_10: list[dict[str, Any]]
    total_participants: int | None
    total_volume: Decimal | None
    ranked_total: int | None = None
    after_1000_count: int | None = None
    after_1000_total_volume: Decimal | None = None
    tier_cutoffs: dict[str, str] = field(default_factory=dict)
    binance_updated_at: datetime | None = None
    resource_id: int | None = None
    source: str = "binance_api"
    pages_fetched: int = 1
    duration_seconds: float = 0.0


def _fmt_plain_decimal(value: Decimal) -> str:
    """Format Decimal as fixed-point string with zero scientific notation (never '4E+4')."""
    s = format(value.normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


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


def _parse_iso_dt(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, (int, float)) and raw > 0:
        # Epoch ms vs seconds
        ts = float(raw) / 1000.0 if raw > 1e11 else float(raw)
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def build_growth_paas_url(resource_id: int) -> str:
    """Canonical official Binance growth-paas URL tagged with Main resourceId."""
    return f"{GROWTH_PAAS_SUMMARY_URL}?resourceId={int(resource_id)}"


def extract_resource_id_from_event(
    event: dict[str, Any], detail: dict[str, Any] | None = None
) -> int | None:
    """Extract numeric Main leaderboard resourceId from event detail or leaderboard_url."""
    if detail:
        extra = detail.get("extra_json") or {}
        raw_rid = extra.get("leaderboard_resource_id")
        if raw_rid is not None and not isinstance(raw_rid, bool):
            try:
                rid = int(str(raw_rid).strip())
                if rid > 0:
                    return rid
            except ValueError:
                pass

    for url_key in ("leaderboard_url",):
        url = (event.get(url_key) or "").strip()
        if not url:
            continue
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        for qk in ("resourceId", "resource_id"):
            vals = qs.get(qk)
            if vals:
                try:
                    rid = int(str(vals[0]).strip())
                    if rid > 0:
                        return rid
                except ValueError:
                    pass
    return None


def try_extract_main_resource_id_from_html(html: str) -> int | None:
    """Extract Main leaderboard resourceId from an unchallenged HTTP 200 landing page HTML.

    Strictly ignores Sprint Round resourceIds so sprint rounds can never pollute Main math.
    """
    if not html:
        return None

    def _walk_for_main(node: Any) -> int | None:
        if isinstance(node, dict):
            # Look for explicit Main leaderboard activity module / resource descriptor
            raw_rid = node.get("resourceId")
            if raw_rid is not None and str(raw_rid).isdigit():
                label_blob = " ".join(
                    str(node.get(k) or "")
                    for k in ("name", "title", "resourceName", "moduleName", "tabName", "type", "bizType", "code")
                ).lower()
                is_sprint = any(s in label_blob for s in ("sprint", "round 1", "round 2", "round1", "round2"))
                is_main = any(
                    m in label_blob
                    for m in ("main-reward", "main reward", "main_reward", "advanced_leaderboard", "main leaderboard")
                )
                if is_main and not is_sprint:
                    return int(str(raw_rid))
            for val in node.values():
                found = _walk_for_main(val)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = _walk_for_main(item)
                if found is not None:
                    return found
        return None

    for pattern in (
        r'<script[^>]+id="__APP_DATA"[^>]*>(.*?)</script>',
        r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>',
    ):
        m = re.search(pattern, html, re.DOTALL)
        if m:
            try:
                blob = json.loads(m.group(1))
                found = _walk_for_main(blob)
                if found is not None:
                    return found
            except ValueError:
                continue

    # Secondary structured regex scan on SSR JSON payload for Main-Reward resourceId
    m_main = re.search(
        r'"(?:Main-Reward|Main Reward|ADVANCED_LEADERBOARD)"[^\{\}]{0,300}"resourceId"\s*:\s*"?(\d{6,15})"?',
        html,
        re.IGNORECASE,
    )
    if m_main:
        return int(m_main.group(1))
    m_rev = re.search(
        r'"resourceId"\s*:\s*"?(\d{6,15})"?[^\{\}]{0,300}"(?:Main-Reward|Main Reward|ADVANCED_LEADERBOARD)"',
        html,
        re.IGNORECASE,
    )
    if m_rev:
        return int(m_rev.group(1))
    return None


def deduplicate_ranked_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize and deduplicate ranked leaderboard rows while preserving tied-rank users.

    Dedup priority:
      1. `optInId` (present on every Binance growth-paas row; preserves distinct tied-rank users!)
      2. `(rank, user_masked)` when user_masked is present (handles synthetic/legacy rows)
      3. `rank` when neither optInId nor user_masked is present
    """
    seen: set[tuple[Any, ...]] = set()
    normalized: list[dict[str, Any]] = []

    for item in rows:
        if not isinstance(item, dict):
            continue
        raw_rank = (
            item.get("rank")
            if item.get("rank") is not None
            else item.get("sequence")
        )
        try:
            rank = int(raw_rank)
        except (TypeError, ValueError):
            continue
        if rank <= 0:
            continue

        raw_vol = (
            item.get("volume_dec")
            if item.get("volume_dec") is not None
            else item.get("tradingVolume")
            if item.get("tradingVolume") is not None
            else item.get("volume")
            if item.get("volume") is not None
            else item.get("tradeVolume")
            if item.get("tradeVolume") is not None
            else item.get("volume_str")
            if item.get("volume_str") is not None
            else item.get("score")
        )
        vol_dec = _parse_volume_decimal(raw_vol)
        if vol_dec is None:
            continue

        raw_opt = (
            item.get("optInId")
            if item.get("optInId") is not None
            else item.get("opt_in_id")
        )
        opt_in_id = str(raw_opt).strip() if raw_opt is not None else ""
        user_masked_raw = (
            item.get("user_masked")
            or item.get("nickName")
            or item.get("userId")
            or item.get("userMasked")
            or item.get("uidMasked")
            or item.get("userName")
            or item.get("account")
            or ""
        )
        user_masked = str(user_masked_raw).strip()
        reward_raw = item.get("reward") if item.get("reward") is not None else item.get("estimatedReward")
        if reward_raw is None and item.get("rewardCount") not in (None, "", 0, "0"):
            reward_raw = item.get("rewardCount")
        reward_str = str(reward_raw).strip() if reward_raw not in (None, "") else ""

        if opt_in_id:
            dedup_key: tuple[Any, ...] = ("opt", opt_in_id)
        elif user_masked:
            dedup_key = ("rank_user", rank, user_masked)
        else:
            dedup_key = ("rank", rank)

        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        normalized.append(
            {
                "rank": rank,
                "user_masked": user_masked or "***",
                "volume_dec": vol_dec,
                "volume_str": _fmt_plain_decimal(vol_dec),
                "reward": reward_str,
                "opt_in_id": opt_in_id or None,
            }
        )

    normalized.sort(
        key=lambda r: (r["rank"], -r["volume_dec"], r["opt_in_id"] or r["user_masked"])
    )
    return normalized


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


def compute_leaderboard_aggregates(
    ranked_entries: list[dict[str, Any]],
    proportional_pool: Decimal | str | None = None,
    token: str | None = None,
    cap_per_user: Decimal | str | None = None,
) -> dict[str, Any]:
    """Compute exact Decimal ranked_total, After-Top-1,000 sum, per-1,000 reward, and tier cutoffs."""
    deduped = deduplicate_ranked_rows(ranked_entries)
    ranked_total = len(deduped)

    after_rows = [r for r in deduped if r["rank"] > 1000]
    after_count = len(after_rows)
    after_vol = sum((r["volume_dec"] for r in after_rows), Decimal("0"))

    tier_cutoffs: dict[str, str] = {}
    for cutoff_rank in TIER_CUTOFF_RANKS:
        if ranked_total >= cutoff_rank:
            tier_cutoffs[str(cutoff_rank)] = _fmt_plain_decimal(
                deduped[cutoff_rank - 1]["volume_dec"]
            )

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
    if after_count > 0 and after_vol > 0 and pool_dec is not None and pool_dec > 0:
        reward_per_1000 = (pool_dec / after_vol) * Decimal("1000")

    if ranked_total == 0:
        status = "empty"
    elif after_count == 0:
        status = "under_1000"
    elif after_vol <= 0:
        status = "zero_volume"
    else:
        status = "ok"

    return {
        "status": status,
        "ranked_total": ranked_total,
        "after_1000_count": after_count,
        "after_1000_total_volume": after_vol,
        "reward_per_1000": reward_per_1000,
        "token": (token or "").strip().upper() or None,
        "cap_per_user": cap_dec,
        "tier_cutoffs": tier_cutoffs,
    }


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
    agg = compute_leaderboard_aggregates(
        ranked_entries,
        proportional_pool=proportional_pool,
        token=token,
        cap_per_user=cap_per_user,
    )
    if agg["status"] != "ok":
        return None
    return {
        "status": "ok",
        "ranked_total": agg["ranked_total"],
        "after_1000_count": agg["after_1000_count"],
        "after_1000_total_volume": agg["after_1000_total_volume"],
        "reward_per_1000": agg["reward_per_1000"],
        "token": agg["token"],
        "cap_per_user": agg["cap_per_user"],
        "tier_cutoffs": agg["tier_cutoffs"],
    }


def _store_after_1000_raw(snapshot_hash: str, raw_agg: dict[str, Any]) -> None:
    if len(_AFTER_1000_RAW_BY_HASH) >= _MAX_AFTER_1000_CACHE:
        _AFTER_1000_RAW_BY_HASH.clear()
    _AFTER_1000_RAW_BY_HASH[snapshot_hash] = raw_agg


def clear_after_1000_cache() -> None:
    _AFTER_1000_COMPUTE_CACHE.clear()


def get_cached_after_1000_stats(
    snapshot: dict[str, Any] | None,
    detail: dict[str, Any],
    event: dict[str, Any],
) -> dict[str, Any] | None:
    """Return exact After-Top-1,000 stats from snapshot, cache, or durable DB extra_json.

    Supports:
    - Live Binance growth-paas snapshots (persisted durably in extra_json["leaderboard_after_1000"])
    - <=1,000 ranked participants edge case (status='under_1000', never divides by 0 or shows $0)
    - Admin manual fallback entries (source='admin_manual', even when no API snapshot exists)
    """
    extra = detail.get("extra_json") or {}
    persisted = extra.get("leaderboard_after_1000")
    if not isinstance(persisted, dict):
        persisted = None

    if not snapshot and not persisted:
        return None

    pool_amt, token, cap = extract_proportional_tier(detail, event)
    snap_hash = str((snapshot or {}).get("snapshot_hash") or "").strip()

    # Check if admin_manual entry is newer than snapshot (or snapshot doesn't exist)
    use_persisted_override = False
    if persisted and persisted.get("source") == "admin_manual":
        if not snapshot:
            use_persisted_override = True
        else:
            p_dt = _parse_iso_dt(persisted.get("binance_updated_at"))
            s_dt = _parse_iso_dt(
                snapshot.get("binance_updated_at") or snapshot.get("fetched_at")
            )
            if p_dt is not None and (s_dt is None or p_dt >= s_dt):
                use_persisted_override = True

    if use_persisted_override and persisted:
        cache_id = (
            f"manual:{persisted.get('binance_updated_at', '')}:"
            f"{persisted.get('after_1000_count', '')}:{persisted.get('after_1000_total_volume', '')}"
        )
    else:
        cache_id = snap_hash

    cache_key = (
        cache_id,
        str(pool_amt) if pool_amt is not None else "",
        token or "",
        str(cap) if cap is not None else "",
    )
    if cache_id and cache_key in _AFTER_1000_COMPUTE_CACHE:
        cached = _AFTER_1000_COMPUTE_CACHE[cache_key]
        return dict(cached) if cached is not None else None

    result: dict[str, Any] | None = None
    ranked_entries = (
        None
        if use_persisted_override
        else (snapshot or {}).get("ranked_entries")
        or (snapshot or {}).get("after_1000_entries")
    )
    raw_count = None if use_persisted_override else (snapshot or {}).get("after_1000_count")
    raw_vol = None if use_persisted_override else (snapshot or {}).get("after_1000_total_volume")
    ranked_total = None if use_persisted_override else (snapshot or {}).get("ranked_total")
    if (
        not use_persisted_override
        and ranked_total is None
        and snapshot
        and snapshot.get("total_participants") is not None
    ):
        ranked_total = snapshot.get("total_participants")
    tier_cutoffs = {} if use_persisted_override else ((snapshot or {}).get("tier_cutoffs") or {})
    lb_ts = (
        None
        if use_persisted_override
        else ((snapshot or {}).get("binance_updated_at") or (snapshot or {}).get("fetched_at"))
    )
    source = str((snapshot or {}).get("source") or "binance_api")

    if not use_persisted_override and ranked_entries is None and (raw_count is None or raw_vol is None) and snap_hash:
        stored = _AFTER_1000_RAW_BY_HASH.get(snap_hash)
        if stored:
            raw_count = stored.get("after_1000_count")
            raw_vol = stored.get("after_1000_total_volume")
            ranked_total = stored.get("ranked_total", ranked_total)
            tier_cutoffs = stored.get("tier_cutoffs") or tier_cutoffs
            lb_ts = stored.get("binance_updated_at") or lb_ts
            source = str(stored.get("source") or source)

    # Durable DB fallback (survives worker restarts & serves admin_manual entries!)
    if ranked_entries is None and (raw_count is None or raw_vol is None) and persisted:
        p_hash = str(persisted.get("snapshot_hash") or "").strip()
        p_source = str(persisted.get("source") or "binance_api")
        if use_persisted_override or p_source == "admin_manual" or not snap_hash or not p_hash or p_hash == snap_hash:
            raw_count = persisted.get("after_1000_count")
            raw_vol = persisted.get("after_1000_total_volume")
            ranked_total = persisted.get("ranked_total", ranked_total)
            tier_cutoffs = persisted.get("tier_cutoffs") or tier_cutoffs
            lb_ts = _parse_iso_dt(persisted.get("binance_updated_at")) or lb_ts
            source = p_source

    if isinstance(ranked_entries, list) and ranked_entries:
        agg = compute_leaderboard_aggregates(ranked_entries, pool_amt, token, cap)
        if agg["status"] == "ok":
            result = {
                "status": "ok",
                "ranked_total": agg["ranked_total"],
                "after_1000_count": agg["after_1000_count"],
                "after_1000_total_volume": agg["after_1000_total_volume"],
                "reward_per_1000": agg["reward_per_1000"],
                "token": agg["token"],
                "cap_per_user": agg["cap_per_user"],
                "tier_cutoffs": agg["tier_cutoffs"],
                "source": source,
            }
        elif agg["status"] == "under_1000":
            result = {
                "status": "under_1000",
                "ranked_total": agg["ranked_total"],
                "after_1000_count": 0,
                "after_1000_total_volume": Decimal("0"),
                "reward_per_1000": None,
                "token": agg["token"],
                "cap_per_user": agg["cap_per_user"],
                "tier_cutoffs": agg["tier_cutoffs"],
                "source": source,
            }
    elif raw_count is not None and raw_vol is not None:
        try:
            cnt = int(raw_count)
            vol = _parse_volume_decimal(raw_vol)
            rt = int(ranked_total) if ranked_total is not None else None
            if cnt > 0 and vol is not None and vol > 0:
                reward_per_1000 = (
                    (pool_amt / vol) * Decimal("1000")
                    if pool_amt is not None and pool_amt > 0
                    else None
                )
                result = {
                    "status": "ok",
                    "ranked_total": rt,
                    "after_1000_count": cnt,
                    "after_1000_total_volume": vol,
                    "reward_per_1000": reward_per_1000,
                    "token": token,
                    "cap_per_user": cap,
                    "tier_cutoffs": dict(tier_cutoffs) if isinstance(tier_cutoffs, dict) else {},
                    "source": source,
                }
            elif cnt == 0 and rt is not None and 0 < rt <= 1000:
                result = {
                    "status": "under_1000",
                    "ranked_total": rt,
                    "after_1000_count": 0,
                    "after_1000_total_volume": Decimal("0"),
                    "reward_per_1000": None,
                    "token": token,
                    "cap_per_user": cap,
                    "tier_cutoffs": dict(tier_cutoffs) if isinstance(tier_cutoffs, dict) else {},
                    "source": source,
                }
        except (TypeError, ValueError):
            result = None

    if result is not None:
        result["leaderboard_updated_at"] = _parse_iso_dt(lb_ts)

    if cache_id:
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
            _fmt_plain_decimal(after_1000_total_volume)
            if isinstance(after_1000_total_volume, Decimal)
            else str(after_1000_total_volume)
            if after_1000_total_volume is not None
            else None
        )
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def parse_leaderboard_json(
    data: dict[str, Any],
) -> tuple[list[dict[str, Any]], int | None, Decimal | None] | None:
    """Parse official Binance campaign/leaderboard JSON response (legacy & growth-paas page 1)."""
    root = data.get("data") if isinstance(data.get("data"), dict) else data
    rsl = root.get("resourceSummaryList")
    if isinstance(rsl, dict) and isinstance(rsl.get("data"), list):
        raw_list = rsl["data"]
    else:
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
        rank = (
            item.get("rank")
            if item.get("rank") is not None
            else item.get("sequence")
            if item.get("sequence") is not None
            else idx
        )
        # Preserve Binance's exact masked identifier — never de-anonymize (§6.1)
        user_masked = (
            item.get("nickName")
            or item.get("userId")
            or item.get("userMasked")
            or item.get("uidMasked")
            or item.get("userName")
            or item.get("account")
        )
        volume = (
            item.get("tradingVolume")
            if item.get("tradingVolume") is not None
            else item.get("volume")
            if item.get("volume") is not None
            else item.get("score")
            if item.get("score") is not None
            else item.get("tradeVolume")
        )
        reward = (
            item.get("reward")
            or item.get("estimatedReward")
            or (item.get("rewardCount") if item.get("rewardCount") not in (None, 0, "0", "") else "")
            or ""
        )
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
        root.get("eligibleUserCount")
        if root.get("eligibleUserCount") is not None
        else root.get("totalParticipants")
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

    total_v = (
        root.get("eligibleTradingVolume")
        if root.get("eligibleTradingVolume") is not None
        else root.get("totalVolume")
    )
    total_volume: Decimal | None = None
    if total_v is not None:
        try:
            total_volume = Decimal(str(total_v).replace(",", ""))
        except InvalidOperation:
            total_volume = None

    return top_10, total_participants, total_volume


async def fetch_growth_paas_leaderboard(
    http_client: OfficialBinanceClient,
    resource_id: int,
    *,
    page_size: int = GROWTH_PAAS_MAX_PAGE_SIZE,
    concurrency: int = LEADERBOARD_PAGE_CONCURRENCY,
    page_delay_range: tuple[float, float] = LEADERBOARD_PAGE_DELAY_RANGE,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    jitter_fn: Callable[[float, float], float] = random.uniform,
    bypass_cache: bool = True,
) -> LeaderboardFetchResult | None:
    """Fetch ALL ranked rows for ONE Main leaderboard resourceId via Binance growth-paas POST pagination.

    Polite & fail-safe guarantees:
    - Enforces pageSize <= 100 (verified Binance max).
    - Bounded concurrency (max 2-3) + small jittered delay between pages so Binance never sees bursts.
    - Verifies every row's resourceId matches the requested Main resourceId (no Sprint pollution).
    - If ANY page fails, returns success != True, or final deduped count < reported total,
      raises FetchError so NO partial After-Top-1,000 sum is ever published!
    """
    rid = int(resource_id)
    eff_page_size = min(max(1, int(page_size)), GROWTH_PAAS_MAX_PAGE_SIZE)
    eff_concurrency = min(max(1, int(concurrency)), 3)
    delay_min, delay_max = page_delay_range
    fetch_started = time.monotonic()

    p1 = await http_client.post_json(
        GROWTH_PAAS_SUMMARY_URL,
        json_body={"resourceId": rid, "pageIndex": 1, "pageSize": eff_page_size},
        bypass_cache=bypass_cache,
        raise_on_error=True,
    )
    if not isinstance(p1, dict) or p1.get("success") is not True:
        msg = (p1 or {}).get("message") if isinstance(p1, dict) else "invalid response"
        raise FetchError(f"growth-paas page 1 failed for resourceId={rid}: {msg}")

    data_obj = p1.get("data")
    if not isinstance(data_obj, dict):
        raise FetchError(f"growth-paas page 1 missing data object for resourceId={rid}")

    rsl = data_obj.get("resourceSummaryList")
    if not isinstance(rsl, dict):
        raise FetchError(f"growth-paas page 1 missing resourceSummaryList for resourceId={rid}")

    api_total = int(rsl.get("total") or 0)
    page1_rows = rsl.get("data") or []
    if api_total == 0 and not page1_rows:
        return None  # Leaderboard not populated yet

    if not isinstance(page1_rows, list) or not page1_rows:
        raise FetchError(
            f"growth-paas page 1 returned empty data despite total={api_total} for resourceId={rid}"
        )

    total_pages = max(1, math.ceil(api_total / eff_page_size)) if api_total > 0 else 1
    if total_pages > LEADERBOARD_MAX_PAGES:
        raise FetchError(
            f"growth-paas total_pages={total_pages} exceeds safety limit {LEADERBOARD_MAX_PAGES} for resourceId={rid}"
        )

    all_raw_rows: list[dict[str, Any]] = list(page1_rows)

    if total_pages > 1:
        sem = asyncio.Semaphore(eff_concurrency)

        async def _fetch_page(page_idx: int) -> list[dict[str, Any]]:
            async with sem:
                if delay_max > 0:
                    await sleep_fn(jitter_fn(max(0.0, delay_min), max(delay_min, delay_max)))
                resp = await http_client.post_json(
                    GROWTH_PAAS_SUMMARY_URL,
                    json_body={"resourceId": rid, "pageIndex": page_idx, "pageSize": eff_page_size},
                    bypass_cache=bypass_cache,
                    raise_on_error=True,
                )
                if not isinstance(resp, dict) or resp.get("success") is not True:
                    raise FetchError(
                        f"growth-paas page {page_idx}/{total_pages} failed for resourceId={rid}"
                    )
                sub_rsl = (resp.get("data") or {}).get("resourceSummaryList")
                if not isinstance(sub_rsl, dict):
                    raise FetchError(
                        f"growth-paas page {page_idx}/{total_pages} missing list for resourceId={rid}"
                    )
                rows = sub_rsl.get("data")
                if not isinstance(rows, list) or not rows:
                    raise FetchError(
                        f"growth-paas page {page_idx}/{total_pages} returned empty rows for resourceId={rid}"
                    )
                return rows

        page_batches = await asyncio.gather(
            *(_fetch_page(p) for p in range(2, total_pages + 1))
        )
        for batch in page_batches:
            all_raw_rows.extend(batch)

    # Guard against Sprint or foreign leaderboard rows polluting Main calculation
    for row in all_raw_rows:
        if isinstance(row, dict) and row.get("resourceId") is not None:
            try:
                row_rid = int(row["resourceId"])
            except (TypeError, ValueError) as exc:
                raise FetchError(
                    f"Invalid row resourceId in growth-paas response for resourceId={rid}"
                ) from exc
            if row_rid != rid:
                raise FetchError(
                    f"Mismatched row resourceId={row_rid} (expected Main resourceId={rid}); aborting snapshot"
                )

    deduped = deduplicate_ranked_rows(all_raw_rows)
    if api_total > 0 and len(deduped) < api_total:
        raise FetchError(
            f"Incomplete leaderboard pagination for resourceId={rid}: "
            f"got {len(deduped)} unique rows out of reported total={api_total}"
        )

    agg = compute_leaderboard_aggregates(deduped)
    ranked_total = int(agg["ranked_total"])
    after_1000_count = int(agg["after_1000_count"])
    after_1000_vol = agg["after_1000_total_volume"]
    # Accuracy gate: counts & volumes must stay mathematically consistent
    max_possible_after = max(ranked_total - 1000, 0)
    if after_1000_count < 0 or after_1000_count > max_possible_after or after_1000_vol < 0:
        raise FetchError(
            f"Inconsistent leaderboard aggregate for resourceId={rid}: "
            f"ranked={ranked_total}, after_1000={after_1000_count}, vol={after_1000_vol}"
        )

    top_10 = [
        {
            "rank": r["rank"],
            "user_masked": r["user_masked"],
            "volume": r["volume_str"],
            "reward": r["reward"],
        }
        for r in deduped[:10]
    ]

    elig_vol_raw = data_obj.get("eligibleTradingVolume")
    total_volume = _parse_volume_decimal(elig_vol_raw)
    if total_volume is None:
        total_volume = sum((r["volume_dec"] for r in deduped), Decimal("0"))

    binance_updated_at = _parse_iso_dt(data_obj.get("updatedTime"))
    duration_s = max(0.0, time.monotonic() - fetch_started)
    logger.info(
        "leaderboard_fetch source=growth_paas resource_id=%d pages=%d rows=%d after_1000=%d duration_ms=%d outcome=ok",
        rid,
        total_pages,
        ranked_total,
        after_1000_count,
        int(duration_s * 1000),
    )

    return LeaderboardFetchResult(
        top_10=top_10,
        total_participants=ranked_total,
        total_volume=total_volume,
        ranked_total=ranked_total,
        after_1000_count=after_1000_count,
        after_1000_total_volume=after_1000_vol,
        tier_cutoffs=agg["tier_cutoffs"],
        binance_updated_at=binance_updated_at,
        resource_id=rid,
        source="binance_api",
        pages_fetched=total_pages,
        duration_seconds=duration_s,
    )


class LeaderboardChecker:
    """Polite Spot Tournament leaderboard checker with global + per-event locks & cooldowns (§6)."""

    def __init__(
        self,
        http_client: OfficialBinanceClient,
        db: Any,
        notifier: Any,
        cache: Any | None = None,
        error_log: Any | None = None,
        *,
        manual_cooldown_seconds: float = MANUAL_UPDATE_COOLDOWN_SECONDS,
        page_concurrency: int = LEADERBOARD_PAGE_CONCURRENCY,
        page_delay_range: tuple[float, float] = LEADERBOARD_PAGE_DELAY_RANGE,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.http = http_client
        self.db = db
        self.notifier = notifier
        self.cache = cache
        self.error_log = error_log
        self.manual_cooldown_seconds = max(0.0, float(manual_cooldown_seconds))
        self.page_concurrency = min(max(1, int(page_concurrency)), 3)
        self.page_delay_range = page_delay_range
        self._sleep = sleep_fn
        self._jitter = jitter_fn
        # Global lock ensures multiple tournaments (e.g. Season 15 + 16) NEVER burst together
        self._global_fetch_lock = asyncio.Lock()
        self._event_locks: dict[str, asyncio.Lock] = {}
        self._last_manual_mono: dict[str, float] = {}
        self._last_landing_attempt_mono: dict[str, float] = {}
        self._fetch_meta: dict[str, dict[str, Any]] = {}
        self._last_fetch_result: dict[str, LeaderboardFetchResult] = {}

    def _get_event_lock(self, event_id: str) -> asyncio.Lock:
        lock = self._event_locks.get(event_id)
        if lock is None:
            lock = asyncio.Lock()
            self._event_locks[event_id] = lock
        return lock

    def get_last_fetch_meta(self, event_id: str) -> dict[str, Any] | None:
        meta = self._fetch_meta.get(str(event_id))
        return dict(meta) if meta else None

    def manual_cooldown_remaining(self, event_id: str) -> int:
        last = self._last_manual_mono.get(str(event_id), 0.0)
        if last <= 0:
            return 0
        rem = self.manual_cooldown_seconds - (time.monotonic() - last)
        return max(0, int(math.ceil(rem))) if rem > 0 else 0

    def _record_fetch_meta(
        self, event_id: str, status: str, message: str = ""
    ) -> dict[str, Any]:
        meta = {
            "last_fetch_at": datetime.now(timezone.utc).isoformat(),
            "status": status,
            "message": message[:240],
        }
        self._fetch_meta[str(event_id)] = meta
        return meta

    async def _persist_after_1000_to_db(
        self,
        event_id: str,
        payload: dict[str, Any],
        *,
        resource_id: int | None = None,
    ) -> None:
        """Persist After-Top-1,000 summary in event_details.extra_json so restarts never lose stats."""
        if not hasattr(self.db, "get_event_detail") or not hasattr(self.db, "upsert_event_detail"):
            return
        for lang in ("en", "bn"):
            det = await self.db.get_event_detail(event_id, lang)
            if not det:
                continue
            updated = dict(det)
            extra = dict(det.get("extra_json") or {})
            extra["leaderboard_after_1000"] = dict(payload)
            if resource_id is not None and not extra.get("leaderboard_resource_id"):
                extra["leaderboard_resource_id"] = int(resource_id)
            updated["extra_json"] = extra
            await self.db.upsert_event_detail(event_id, lang, updated)

    async def _persist_discovered_resource_id(self, event_id: str, resource_id: int) -> None:
        if hasattr(self.db, "get_event_detail") and hasattr(self.db, "upsert_event_detail"):
            for lang in ("en", "bn"):
                det = await self.db.get_event_detail(event_id, lang)
                if not det:
                    continue
                updated = dict(det)
                extra = dict(det.get("extra_json") or {})
                extra["leaderboard_resource_id"] = int(resource_id)
                updated["extra_json"] = extra
                await self.db.upsert_event_detail(event_id, lang, updated)
        if hasattr(self.db, "update_event_fields"):
            await self.db.update_event_fields(
                event_id, {"leaderboard_url": build_growth_paas_url(resource_id)}
            )

    async def process_snapshot(
        self,
        event: dict[str, Any],
        top_10: list[dict[str, Any]],
        total_participants: int | None = None,
        total_volume: Decimal | None = None,
        *,
        ranked_entries: list[dict[str, Any]] | None = None,
        ranked_total: int | None = None,
        after_1000_count: int | None = None,
        after_1000_total_volume: Decimal | None = None,
        tier_cutoffs: dict[str, str] | None = None,
        binance_updated_at: datetime | None = None,
        resource_id: int | None = None,
        source: str = "binance_api",
    ) -> bool:
        """Compare snapshot hash against DB; insert & notify immediately if changed (§6.3).

        Returns True if a new snapshot was written and notification triggered.
        """
        # §6.5: Never run leaderboard engine on Alpha Trading Competitions unless explicitly enabled
        if event.get("event_type") == "alpha_trading":
            return False
        if not top_10:
            return False

        eff_tier_cutoffs = dict(tier_cutoffs or {})
        if ranked_entries and (after_1000_count is None or after_1000_total_volume is None):
            agg = compute_leaderboard_aggregates(ranked_entries)
            if agg["status"] in ("ok", "under_1000"):
                ranked_total = ranked_total if ranked_total is not None else agg["ranked_total"]
                after_1000_count = agg["after_1000_count"]
                after_1000_total_volume = agg["after_1000_total_volume"]
                if not eff_tier_cutoffs:
                    eff_tier_cutoffs = agg["tier_cutoffs"]

        if ranked_total is None and total_participants is not None:
            ranked_total = int(total_participants)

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
            raw_agg = {
                "snapshot_hash": snap_hash,
                "ranked_total": ranked_total,
                "after_1000_count": int(after_1000_count),
                "after_1000_total_volume": _fmt_plain_decimal(after_1000_total_volume)
                if isinstance(after_1000_total_volume, Decimal)
                else str(after_1000_total_volume),
                "tier_cutoffs": eff_tier_cutoffs,
                "binance_updated_at": binance_updated_at.astimezone(timezone.utc).isoformat()
                if isinstance(binance_updated_at, datetime)
                else None,
                "source": source,
                "resource_id": resource_id,
            }
            _store_after_1000_raw(
                snap_hash,
                {
                    **raw_agg,
                    "after_1000_total_volume": after_1000_total_volume,
                    "binance_updated_at": binance_updated_at,
                },
            )
            await self._persist_after_1000_to_db(
                str(event["id"]), raw_agg, resource_id=resource_id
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
            "Leaderboard changed for event_id=%s (hash=%s ranked=%s after_1000=%s); sending alert",
            event["id"],
            snap_hash[:12],
            ranked_total,
            after_1000_count,
        )
        if self.notifier is not None:
            await self.notifier.notify_leaderboard_update(event, snap_hash, top_10[:10])
        return True

    async def fetch_official_leaderboard(
        self,
        event: dict[str, Any],
        detail: dict[str, Any] | None = None,
    ) -> LeaderboardFetchResult | None:
        """Fetch official Binance leaderboard via growth-paas POST pagination or official JSON/HTML."""
        if detail is None and hasattr(self.db, "get_event_detail") and event.get("id"):
            detail = await self.db.get_event_detail(event["id"], "en")

        # 1. Preferred path: official Binance growth-paas POST pagination using Main resourceId
        resource_id = extract_resource_id_from_event(event, detail)
        if resource_id is not None:
            return await fetch_growth_paas_leaderboard(
                self.http,
                resource_id,
                concurrency=self.page_concurrency,
                page_delay_range=self.page_delay_range,
                sleep_fn=self._sleep,
                jitter_fn=self._jitter,
                bypass_cache=True,
            )

        url = event.get("leaderboard_url") or (
            (detail.get("extra_json") or {}).get("landing_url") if detail else None
        ) or event.get("official_url")
        if not url:
            return None

        # 2. If leaderboard_url points directly to another official Binance /bapi/ JSON endpoint
        if "/bapi/" in url:
            data = await self.http.get_json(url, raise_on_error=True)
            if data:
                parsed = parse_leaderboard_json(data)
                if parsed:
                    top_10, total_p, total_v = parsed
                    return LeaderboardFetchResult(
                        top_10=top_10,
                        total_participants=total_p,
                        total_volume=total_v,
                        ranked_total=total_p,
                    )
            return None

        # 3. Official landing page: AT MOST ONE lightweight attempt per cooldown window when resourceId is unknown
        ev_key = str(event.get("id") or url)
        last_try = self._last_landing_attempt_mono.get(ev_key, 0.0)
        if last_try > 0 and (time.monotonic() - last_try) < LANDING_HTML_ATTEMPT_COOLDOWN_SECONDS:
            raise FetchError(
                "Landing page resourceId discovery skipped (polite cooldown); "
                "set Leaderboard Resource ID in Admin Panel",
                status_code=202,
            )
        self._last_landing_attempt_mono[ev_key] = time.monotonic()

        status_res = await self.http.get_text_with_status(url, raise_on_error=True)
        if not status_res:
            return None
        status_code, page_html = status_res

        if status_code == 202:
            raise FetchError(
                f"Landing page returned HTTP 202 challenge ({urlparse(url).path}); "
                "set Leaderboard Resource ID or manual After-1,000 stats in Admin Panel",
                status_code=202,
            )

        # 3a. If unchallenged 200 HTML contains the Main leaderboard resourceId, extract & paginate via growth-paas!
        discovered_rid = try_extract_main_resource_id_from_html(page_html)
        if discovered_rid is not None:
            if event.get("id"):
                await self._persist_discovered_resource_id(str(event["id"]), discovered_rid)
            return await fetch_growth_paas_leaderboard(
                self.http,
                discovered_rid,
                concurrency=self.page_concurrency,
                page_delay_range=self.page_delay_range,
                sleep_fn=self._sleep,
                jitter_fn=self._jitter,
                bypass_cache=True,
            )

        # 3b. Fallback: embedded leaderboard blob in __APP_DATA / __NEXT_DATA__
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
                        top_10, total_p, total_v = parsed
                        return LeaderboardFetchResult(
                            top_10=top_10,
                            total_participants=total_p,
                            total_volume=total_v,
                            ranked_total=total_p,
                        )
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
        ev_id = str(event.get("id") or "")
        ev_lock = self._get_event_lock(ev_id)
        async with ev_lock:
            async with self._global_fetch_lock:
                try:
                    fetched = await self.fetch_official_leaderboard(event)
                    if not fetched:
                        self._record_fetch_meta(ev_id, "not_available", "No leaderboard rows published yet")
                        return False
                    self._last_fetch_result[ev_id] = fetched
                    changed = await self.process_snapshot(
                        event,
                        fetched.top_10,
                        fetched.total_participants,
                        fetched.total_volume,
                        ranked_total=fetched.ranked_total,
                        after_1000_count=fetched.after_1000_count,
                        after_1000_total_volume=fetched.after_1000_total_volume,
                        tier_cutoffs=fetched.tier_cutoffs,
                        binance_updated_at=fetched.binance_updated_at,
                        resource_id=fetched.resource_id,
                        source=fetched.source,
                    )
                    self._record_fetch_meta(
                        ev_id,
                        "updated" if changed else "unchanged",
                        f"ranked={fetched.ranked_total}, after_1000={fetched.after_1000_count}, "
                        f"pages={fetched.pages_fetched}, {fetched.duration_seconds:.2f}s",
                    )
                    return changed
                except Exception as exc:  # noqa: BLE001
                    status_code = getattr(exc, "status_code", None)
                    meta_status = (
                        "blocked_202"
                        if status_code == 202
                        else "rate_limited"
                        if status_code in (403, 429)
                        else "error"
                    )
                    self._record_fetch_meta(ev_id, meta_status, str(exc))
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
                            event_id=ev_id or None,
                            bot_action="kept last good snapshot",
                        )
                    if raise_on_error:
                        raise
                    return False

    async def manual_update_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """Admin/Owner-triggered polite Update Leaderboard with per-event cooldown & global lock."""
        ev_id = str(event.get("id") or "")
        rem = self.manual_cooldown_remaining(ev_id)
        if rem > 0:
            return {
                "status": "cooldown",
                "remaining_seconds": rem,
                "message": f"Please wait {rem}s before updating this leaderboard again.",
            }
        self._last_manual_mono[ev_id] = time.monotonic()
        self._last_fetch_result.pop(ev_id, None)
        started = time.monotonic()
        try:
            changed = await self.check_event(event, raise_on_error=True)
            meta = self.get_last_fetch_meta(ev_id) or {}
            res = self._last_fetch_result.get(ev_id)
            return {
                "status": "updated" if changed else meta.get("status", "unchanged"),
                "changed": changed,
                "message": meta.get("message", ""),
                "ranked_total": res.ranked_total if res else None,
                "after_1000_count": res.after_1000_count if res else None,
                "after_1000_total_volume": res.after_1000_total_volume if res else None,
                "binance_updated_at": res.binance_updated_at if res else None,
                "pages_fetched": res.pages_fetched if res else 0,
                "duration_seconds": (
                    res.duration_seconds if res else max(0.0, time.monotonic() - started)
                ),
                "tier_cutoffs": dict(res.tier_cutoffs) if res else {},
            }
        except Exception as exc:  # noqa: BLE001
            meta = self.get_last_fetch_meta(ev_id) or {}
            return {
                "status": meta.get("status", "error"),
                "changed": False,
                "message": str(exc),
                "duration_seconds": max(0.0, time.monotonic() - started),
            }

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
