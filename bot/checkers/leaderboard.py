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
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from bot.checkers.http_client import FetchError, OfficialBinanceClient
from bot.services.events import parse_money_amount_and_token

logger = logging.getLogger(__name__)
DHAKA_TZ = ZoneInfo("Asia/Dhaka")

# Official Binance Spot Trading Tournament leaderboard endpoints (live-verified via network capture + plain HTTP)
GROWTH_PAAS_SUMMARY_URL = (
    "https://www.binance.com/bapi/growth/v1/friendly/growth-paas/resource/summary/list"
)
GROWTH_PAAS_PARTICIPANT_URL = (
    "https://www.binance.com/bapi/growth/v1/friendly/growth-paas/resource/summary/participant/list"
)
# Verified max pageSize accepted by Binance growth-paas (200/500 return HTTP 400 "illegal parameter")
GROWTH_PAAS_MAX_PAGE_SIZE = 100
# Verified smallest pageSize accepted by Binance growth-paas (pageSize=1 returns HTTP 400; 10 returns HTTP 200)
LIGHT_PROBE_PAGE_SIZE = 10
LIGHT_PROBE_FALLBACK_PAGE_SIZE = 100
PROBE_STAGGER_MAX_SECONDS = 60
PROBE_BLOCK_PAUSE_SECONDS = 900.0  # 15m polite pause on explicit 429/403/418/202 block
MAX_PROBE_PAUSE_SECONDS = 1800.0  # Hard 30m cap even when Retry-After is larger
TRANSIENT_PROBE_BACKOFF_STEPS = (60.0, 180.0, 300.0)  # 1m -> 3m -> 5m cap on transient errors
CLIENT_BACKOFF_MAX_PAUSE_SECONDS = 300.0  # Never turn short client backoff into a long stall
PROBE_REWARN_CONSECUTIVE_INTERVAL = 6  # Re-log persistent failures every 6 failures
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
_MIN_VOLUME_NUM_RE = re.compile(r"\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)")
EVENT_ID_MIN_DIGITS = 6
EVENT_ID_MAX_DIGITS = 15
SPRINT_PROXIMITY_DELTA = 10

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
    rank_1001_volume: Decimal | None = None
    tier_cutoffs: dict[str, str] = field(default_factory=dict)
    binance_updated_at: datetime | None = None
    resource_id: int | None = None
    source: str = "binance_api"
    pages_fetched: int = 1
    duration_seconds: float = 0.0
    eligible_user_count: int | None = None
    list_total: int | None = None


@dataclass
class LightProbeSignal:
    """Tiny 1-request signal returned by growth-paas pageSize=10 probe (stamp, count, total volume)."""

    resource_id: int
    updated_at: datetime | None
    eligible_user_count: int | None
    list_total: int | None
    page_size_used: int = LIGHT_PROBE_PAGE_SIZE
    duration_seconds: float = 0.0
    total_volume: Decimal | None = None

    def canonical_tuple(self) -> tuple[str | None, int | None, int | None, str | None]:
        upd_iso = (
            self.updated_at.astimezone(timezone.utc).isoformat()
            if isinstance(self.updated_at, datetime)
            else None
        )
        vol_str = (
            _fmt_plain_decimal(self.total_volume)
            if isinstance(self.total_volume, Decimal)
            else None
        )
        return (upd_iso, self.eligible_user_count, self.list_total, vol_str)


def compute_event_probe_offset_seconds(
    event_id: str, max_offset: int = PROBE_STAGGER_MAX_SECONDS
) -> int:
    """Deterministic stagger offset in [0, max_offset] from event_id hash."""
    if max_offset <= 0:
        return 0
    digest = hashlib.sha256(str(event_id).encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % (int(max_offset) + 1)


def assign_staggered_probe_offsets(
    event_ids: list[str], max_offset: int = PROBE_STAGGER_MAX_SECONDS
) -> dict[str, int]:
    """Assign deterministic staggered probe offsets (0..max_offset) so no two events hit in the same second."""
    if max_offset <= 0:
        return {str(eid): 0 for eid in event_ids}
    used: set[int] = set()
    offsets: dict[str, int] = {}
    span = int(max_offset) + 1
    for eid in sorted(str(x) for x in event_ids):
        off = compute_event_probe_offset_seconds(eid, max_offset)
        tries = 0
        while off in used and tries < span:
            off = (off + 7) % span
            tries += 1
        used.add(off)
        offsets[eid] = off
    return offsets


def is_verified_event_id(
    event: dict[str, Any], detail: dict[str, Any] | None = None
) -> bool:
    """Return True iff the event has a numeric Main resourceId that is NOT marked unverified."""
    rid = extract_resource_id_from_event(event, detail)
    if rid is None:
        return False
    if detail:
        extra = detail.get("extra_json") or {}
        if extra.get("leaderboard_resource_id_verified") is False:
            return False
    return True


async def fetch_light_probe_signal(
    http_client: OfficialBinanceClient,
    resource_id: int,
    *,
    page_size: int = LIGHT_PROBE_PAGE_SIZE,
) -> LightProbeSignal:
    """Polite 1-request light probe (pageIndex=1, pageSize=10) reading ONLY signal fields.

    If Binance rejects pageSize=10 with HTTP 400 / illegal parameter in the future,
    logs a warning and automatically falls back to pageSize=100.
    """
    rid = int(resource_id)
    eff_size = max(1, min(int(page_size), LIGHT_PROBE_FALLBACK_PAGE_SIZE))
    started = time.monotonic()

    async def _call(psize: int) -> dict[str, Any]:
        resp = await http_client.post_json(
            GROWTH_PAAS_SUMMARY_URL,
            json_body={"resourceId": rid, "pageIndex": 1, "pageSize": psize},
            bypass_cache=True,
            raise_on_error=True,
        )
        if not isinstance(resp, dict):
            raise FetchError(f"Invalid light probe response for resourceId={rid}")
        return resp

    used_size = eff_size
    try:
        resp = await _call(eff_size)
        if resp.get("success") is not True and eff_size != LIGHT_PROBE_FALLBACK_PAGE_SIZE:
            msg = str(resp.get("message") or "").lower()
            if "illegal" in msg or "param" in msg or "size" in msg:
                logger.warning(
                    "growth-paas rejected pageSize=%d for resourceId=%d (%s); falling back to pageSize=%d",
                    eff_size,
                    rid,
                    resp.get("message"),
                    LIGHT_PROBE_FALLBACK_PAGE_SIZE,
                )
                used_size = LIGHT_PROBE_FALLBACK_PAGE_SIZE
                resp = await _call(used_size)
    except FetchError as exc:
        if (
            eff_size != LIGHT_PROBE_FALLBACK_PAGE_SIZE
            and (
                getattr(exc, "status_code", None) == 400
                or "illegal parameter" in str(exc).lower()
            )
        ):
            logger.warning(
                "growth-paas HTTP 400 on pageSize=%d for resourceId=%d; falling back to pageSize=%d",
                eff_size,
                rid,
                LIGHT_PROBE_FALLBACK_PAGE_SIZE,
            )
            used_size = LIGHT_PROBE_FALLBACK_PAGE_SIZE
            resp = await _call(used_size)
        else:
            raise

    if resp.get("success") is not True:
        raise FetchError(
            f"Light probe failed for resourceId={rid}: {resp.get('message') or resp.get('code') or 'success=false'}"
        )

    data_obj = resp.get("data")
    if not isinstance(data_obj, dict):
        raise FetchError(f"Light probe missing data object for resourceId={rid}")

    rsl = data_obj.get("resourceSummaryList")
    list_total: int | None = None
    if isinstance(rsl, dict) and rsl.get("total") is not None:
        try:
            list_total = int(rsl["total"])
        except (TypeError, ValueError):
            list_total = None

    elig_raw = data_obj.get("eligibleUserCount")
    eligible_count: int | None = None
    if elig_raw is not None and not isinstance(elig_raw, bool):
        try:
            eligible_count = int(elig_raw)
        except (TypeError, ValueError):
            eligible_count = None

    updated_at = _parse_iso_dt(data_obj.get("updatedTime"))

    # Extract total volume signal (explicit eligibleTradingVolume / totalVolume OR sum of page-1 sample rows)
    total_vol: Decimal | None = None
    for vkey in (
        "eligibleTradingVolume",
        "totalVolume",
        "totalTradingVolume",
        "totalAmount",
        "tradingVolume",
    ):
        cand_v = _parse_volume_decimal(data_obj.get(vkey))
        if cand_v is not None and cand_v >= 0:
            total_vol = cand_v
            break
    if total_vol is None and isinstance(rsl, dict):
        sample_rows = rsl.get("data") or rsl.get("list")
        if isinstance(sample_rows, list) and sample_rows:
            row_sum = Decimal("0")
            any_row_vol = False
            for r_item in sample_rows:
                if not isinstance(r_item, dict):
                    continue
                rv: Decimal | None = None
                for rk in ("amount", "volume", "tradingVolume", "totalVolume", "score"):
                    parsed_rv = _parse_volume_decimal(r_item.get(rk))
                    if parsed_rv is not None:
                        rv = parsed_rv
                        break
                if rv is not None:
                    row_sum += rv
                    any_row_vol = True
            if any_row_vol:
                total_vol = row_sum

    dur = max(0.0, time.monotonic() - started)
    return LightProbeSignal(
        resource_id=rid,
        updated_at=updated_at,
        eligible_user_count=eligible_count,
        list_total=list_total,
        page_size_used=used_size,
        duration_seconds=dur,
        total_volume=total_vol,
    )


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
        is_malformed = vol_dec is None or vol_dec < 0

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
                "volume_dec": None if is_malformed else vol_dec,
                "volume_str": "" if is_malformed else _fmt_plain_decimal(vol_dec),
                "volume_malformed": is_malformed,
                "reward": reward_str,
                "opt_in_id": opt_in_id or None,
            }
        )

    normalized.sort(
        key=lambda r: (
            r["rank"],
            -(r["volume_dec"] if r["volume_dec"] is not None else Decimal("0")),
            r["opt_in_id"] or r["user_masked"],
        )
    )
    return normalized


async def deduplicate_ranked_rows_async(
    rows: list[dict[str, Any]],
    *,
    yield_every_rows: int = 200,
    yield_every_ms: float = 20.0,
) -> list[dict[str, Any]]:
    """Cooperative-yielding async version of deduplicate_ranked_rows (prevents loop lag spikes)."""
    seen: set[tuple[Any, ...]] = set()
    normalized: list[dict[str, Any]] = []
    last_yield = time.perf_counter()

    for idx, item in enumerate(rows, 1):
        if not isinstance(item, dict):
            continue
        raw_rank = item.get("rank") if item.get("rank") is not None else item.get("sequence")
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
            else item.get("score")
            if item.get("score") is not None
            else item.get("tradeVolume")
        )
        vol_dec = raw_vol if isinstance(raw_vol, Decimal) else _parse_volume_decimal(raw_vol)
        is_malformed = vol_dec is None or vol_dec < 0

        opt_in_id = str(item.get("optInId") or item.get("opt_in_id") or "").strip()
        user_masked_raw = (
            item.get("user_masked")
            or item.get("maskedUserId")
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
                "volume_dec": None if is_malformed else vol_dec,
                "volume_str": "" if is_malformed else _fmt_plain_decimal(vol_dec),
                "volume_malformed": is_malformed,
                "reward": reward_str,
                "opt_in_id": opt_in_id or None,
            }
        )
        if idx % yield_every_rows == 0 or ((time.perf_counter() - last_yield) * 1000.0) >= yield_every_ms:
            await asyncio.sleep(0)
            last_yield = time.perf_counter()

    await asyncio.sleep(0)
    normalized.sort(
        key=lambda r: (
            r["rank"],
            -(r["volume_dec"] if r["volume_dec"] is not None else Decimal("0")),
            r["opt_in_id"] or r["user_masked"],
        )
    )
    return normalized


def extract_proportional_tier(
    detail: dict[str, Any] | None, event: dict[str, Any]
) -> tuple[Decimal | None, str | None, Decimal | None]:
    """Extract (proportional_pool_amount, token, cap_per_user) from stored Spot event data."""
    detail = detail or {}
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
    *,
    already_deduped: bool = False,
) -> dict[str, Any]:
    """Compute exact Decimal ranked_total, After-Top-1,000 sum, per-1,000 reward, and tier cutoffs."""
    deduped = ranked_entries if already_deduped else deduplicate_ranked_rows(ranked_entries)
    ranked_total = len(deduped)

    is_full_list = bool(
        len(deduped) >= 1001
        and deduped[0]["rank"] <= 1
        and deduped[999]["rank"] <= 1000
    )
    if is_full_list:
        after_rows = deduped[1000:] if ranked_total > 1000 else []
        r1001_row = deduped[1000] if ranked_total >= 1001 else None
    else:
        after_rows = [r for r in deduped if r["rank"] > 1000]
        r1001_row = after_rows[0] if (after_rows and after_rows[0]["rank"] == 1001) else None
    after_count = len(after_rows)
    after_vol = sum((r["volume_dec"] for r in after_rows if r.get("volume_dec") is not None), Decimal("0"))
    rank_1001_vol: Decimal | None = None
    if r1001_row is not None:
        if r1001_row.get("volume_malformed") or r1001_row.get("volume_dec") is None:
            logger.warning(
                "leaderboard_rank_1001_malformed_volume ranked_total=%d rank=%s opt_in_id=%s",
                ranked_total,
                r1001_row.get("rank"),
                r1001_row.get("opt_in_id") or "-",
            )
        else:
            rank_1001_vol = r1001_row["volume_dec"]

    tier_cutoffs: dict[str, str] = {}
    for cutoff_rank in TIER_CUTOFF_RANKS:
        if ranked_total >= cutoff_rank and deduped[cutoff_rank - 1].get("volume_dec") is not None:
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
        "rank_1001_volume": rank_1001_vol,
        "reward_per_1000": reward_per_1000,
        "token": (token or "").strip().upper() or None,
        "cap_per_user": cap_dec,
        "tier_cutoffs": tier_cutoffs,
    }


async def compute_leaderboard_aggregates_async(
    ranked_entries: list[dict[str, Any]],
    proportional_pool: Decimal | str | None = None,
    token: str | None = None,
    cap_per_user: Decimal | str | None = None,
    *,
    already_deduped: bool = False,
    yield_every_rows: int = 200,
    yield_every_ms: float = 20.0,
) -> dict[str, Any]:
    """Cooperative-yielding async aggregate computation (bounds event loop stall under load)."""
    deduped = (
        ranked_entries
        if already_deduped
        else await deduplicate_ranked_rows_async(
            ranked_entries, yield_every_rows=yield_every_rows, yield_every_ms=yield_every_ms
        )
    )
    ranked_total = len(deduped)
    is_full_list = bool(
        len(deduped) >= 1001
        and deduped[0]["rank"] <= 1
        and deduped[999]["rank"] <= 1000
    )
    after_count = 0
    after_vol = Decimal("0")
    last_yield = time.perf_counter()
    for idx, r in enumerate(deduped, 1):
        in_after = (idx > 1000) if is_full_list else (r["rank"] > 1000)
        if in_after:
            after_count += 1
            if r.get("volume_dec") is not None:
                after_vol += r["volume_dec"]
        if idx % yield_every_rows == 0 or ((time.perf_counter() - last_yield) * 1000.0) >= yield_every_ms:
            await asyncio.sleep(0)
            last_yield = time.perf_counter()

    r1001_row = (
        (deduped[1000] if ranked_total >= 1001 else None)
        if is_full_list
        else next((r for r in deduped if r["rank"] == 1001), None)
    )
    rank_1001_vol: Decimal | None = None
    if r1001_row is not None:
        if r1001_row.get("volume_malformed") or r1001_row.get("volume_dec") is None:
            logger.warning(
                "leaderboard_rank_1001_malformed_volume ranked_total=%d rank=%s opt_in_id=%s",
                ranked_total,
                r1001_row.get("rank"),
                r1001_row.get("opt_in_id") or "-",
            )
        else:
            rank_1001_vol = r1001_row["volume_dec"]

    tier_cutoffs: dict[str, str] = {}
    for cutoff_rank in TIER_CUTOFF_RANKS:
        if ranked_total >= cutoff_rank and deduped[cutoff_rank - 1].get("volume_dec") is not None:
            tier_cutoffs[str(cutoff_rank)] = _fmt_plain_decimal(deduped[cutoff_rank - 1]["volume_dec"])

    pool_dec: Decimal | None = None
    if proportional_pool is not None:
        try:
            pool_dec = proportional_pool if isinstance(proportional_pool, Decimal) else Decimal(str(proportional_pool))
        except InvalidOperation:
            pool_dec = None

    cap_dec: Decimal | None = None
    if cap_per_user is not None:
        try:
            cap_dec = cap_per_user if isinstance(cap_per_user, Decimal) else Decimal(str(cap_per_user))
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
        "rank_1001_volume": rank_1001_vol,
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
    _AFTER_1000_RAW_BY_HASH.clear()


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
            f"{persisted.get('after_1000_count', '')}:{persisted.get('after_1000_total_volume', '')}:"
            f"{persisted.get('rank_1001_volume', '')}"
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
    raw_r1001 = None if use_persisted_override else (snapshot or {}).get("rank_1001_volume")
    ranked_total = None if use_persisted_override else (snapshot or {}).get("ranked_total")
    if (
        not use_persisted_override
        and ranked_total is None
        and snapshot
        and snapshot.get("total_participants") is not None
    ):
        ranked_total = snapshot.get("total_participants")
    tier_cutoffs = {} if use_persisted_override else ((snapshot or {}).get("tier_cutoffs") or {})
    snap_fetched_ts = None if use_persisted_override else (snapshot or {}).get("fetched_at")
    lb_ts: Any = None if use_persisted_override else (snapshot or {}).get("binance_updated_at")
    recv_ts: Any = None if use_persisted_override else (snapshot or {}).get("received_at")
    source = str((snapshot or {}).get("source") or "binance_api")

    stored = _AFTER_1000_RAW_BY_HASH.get(snap_hash) if (not use_persisted_override and snap_hash) else None
    if stored:
        if lb_ts is None:
            lb_ts = stored.get("binance_updated_at")
        if recv_ts is None:
            recv_ts = stored.get("received_at")
        if ranked_entries is None and (raw_count is None or raw_vol is None):
            raw_count = stored.get("after_1000_count")
            raw_vol = stored.get("after_1000_total_volume")
            raw_r1001 = stored.get("rank_1001_volume")
            ranked_total = stored.get("ranked_total", ranked_total)
            tier_cutoffs = stored.get("tier_cutoffs") or tier_cutoffs
            source = str(stored.get("source") or source)
        elif raw_r1001 is None and "rank_1001_volume" in stored:
            raw_r1001 = stored.get("rank_1001_volume")

    # Durable DB fallback (survives worker restarts & serves admin_manual entries!)
    if persisted:
        p_hash = str(persisted.get("snapshot_hash") or "").strip()
        p_source = str(persisted.get("source") or "binance_api")
        persisted_matches = (
            use_persisted_override
            or p_source == "admin_manual"
            or not snap_hash
            or not p_hash
            or p_hash == snap_hash
        )
        if persisted_matches:
            if lb_ts is None:
                lb_ts = _parse_iso_dt(persisted.get("binance_updated_at"))
            if recv_ts is None:
                recv_ts = _parse_iso_dt(persisted.get("received_at"))
            if ranked_entries is None and (raw_count is None or raw_vol is None):
                raw_count = persisted.get("after_1000_count")
                raw_vol = persisted.get("after_1000_total_volume")
                raw_r1001 = persisted.get("rank_1001_volume")
                ranked_total = persisted.get("ranked_total", ranked_total)
                tier_cutoffs = persisted.get("tier_cutoffs") or tier_cutoffs
                source = p_source
            elif raw_r1001 is None and "rank_1001_volume" in persisted:
                raw_r1001 = persisted.get("rank_1001_volume")

    if recv_ts is None and snap_fetched_ts is not None:
        recv_ts = snap_fetched_ts
    if lb_ts is None and snap_fetched_ts is not None:
        lb_ts = snap_fetched_ts

    if isinstance(ranked_entries, list) and ranked_entries:
        agg = compute_leaderboard_aggregates(ranked_entries, pool_amt, token, cap)
        if agg["status"] == "ok":
            result = {
                "status": "ok",
                "ranked_total": agg["ranked_total"],
                "after_1000_count": agg["after_1000_count"],
                "after_1000_total_volume": agg["after_1000_total_volume"],
                "rank_1001_volume": agg["rank_1001_volume"],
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
                "rank_1001_volume": None,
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
            r1001_dec = _parse_volume_decimal(raw_r1001) if raw_r1001 is not None else None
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
                    "rank_1001_volume": r1001_dec,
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
                    "rank_1001_volume": None,
                    "reward_per_1000": None,
                    "token": token,
                    "cap_per_user": cap,
                    "tier_cutoffs": dict(tier_cutoffs) if isinstance(tier_cutoffs, dict) else {},
                    "source": source,
                }
        except (TypeError, ValueError):
            result = None

    if result is not None:
        parsed_lb = _parse_iso_dt(lb_ts)
        parsed_recv = _parse_iso_dt(recv_ts) or parsed_lb
        result["leaderboard_updated_at"] = parsed_lb
        result["received_at"] = parsed_recv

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
    rank_1001_volume: Decimal | str | None = None,
) -> str:
    """Canonical SHA256 hash of Top 10 + totals + optional After-Top-1,000 summary & rank-1,001 cutoff (§6.3)."""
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
    if rank_1001_volume is not None:
        r1001_dec = rank_1001_volume if isinstance(rank_1001_volume, Decimal) else _parse_volume_decimal(rank_1001_volume)
        if r1001_dec is not None:
            payload["rank_1001_volume"] = _fmt_plain_decimal(r1001_dec)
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
        from bot.perf import GLOBAL_BG_GATE

        sem = asyncio.Semaphore(eff_concurrency)

        async def _fetch_page(page_idx: int) -> list[dict[str, Any]]:
            async with sem:
                if delay_max > 0:
                    await sleep_fn(jitter_fn(max(0.0, delay_min), max(delay_min, delay_max)))
                # Cooperatively pause briefly between pages under interactive pressure WITHOUT restarting from page 1
                for _ in range(4):
                    pressed, _reason = GLOBAL_BG_GATE.is_under_pressure()
                    if not pressed:
                        break
                    await sleep_fn(0.05)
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
                await asyncio.sleep(0)
                return rows

        page_batches = await asyncio.gather(
            *(_fetch_page(p) for p in range(2, total_pages + 1))
        )
        for batch in page_batches:
            all_raw_rows.extend(batch)
            await asyncio.sleep(0)

    # Guard against Sprint or foreign leaderboard rows polluting Main calculation (cooperative yield)
    last_y = time.perf_counter()
    for idx, row in enumerate(all_raw_rows, 1):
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
        if idx % 200 == 0 or ((time.perf_counter() - last_y) * 1000.0) >= 20.0:
            await asyncio.sleep(0)
            last_y = time.perf_counter()

    deduped = await deduplicate_ranked_rows_async(all_raw_rows, yield_every_rows=200, yield_every_ms=20.0)
    if api_total > 0 and len(all_raw_rows) < api_total:
        raise FetchError(
            f"Incomplete leaderboard pagination for resourceId={rid}: "
            f"got {len(all_raw_rows)} raw rows ({len(deduped)} unique) out of reported total={api_total}"
        )

    agg = await compute_leaderboard_aggregates_async(deduped, already_deduped=True, yield_every_rows=200, yield_every_ms=20.0)
    ranked_total = int(agg["ranked_total"])
    after_1000_count = int(agg["after_1000_count"])
    after_1000_vol = agg["after_1000_total_volume"]
    rank_1001_vol = agg.get("rank_1001_volume")
    # Accuracy gate: counts & volumes must stay mathematically consistent (allows sparse rank gaps)
    if after_1000_count < 0 or after_1000_count > ranked_total or after_1000_vol < 0:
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
        total_volume = Decimal("0")
        last_y = time.perf_counter()
        for idx, r in enumerate(deduped, 1):
            total_volume += (r["volume_dec"] or Decimal("0"))
            if idx % 200 == 0 or ((time.perf_counter() - last_y) * 1000.0) >= 20.0:
                await asyncio.sleep(0)
                last_y = time.perf_counter()

    binance_updated_at = _parse_iso_dt(data_obj.get("updatedTime"))
    elig_cnt_raw = data_obj.get("eligibleUserCount")
    elig_cnt: int | None = None
    if elig_cnt_raw is not None and not isinstance(elig_cnt_raw, bool):
        try:
            elig_cnt = int(elig_cnt_raw)
        except (TypeError, ValueError):
            elig_cnt = None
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
        rank_1001_volume=rank_1001_vol,
        tier_cutoffs=agg["tier_cutoffs"],
        binance_updated_at=binance_updated_at,
        resource_id=rid,
        source="binance_api",
        pages_fetched=total_pages,
        duration_seconds=duration_s,
        eligible_user_count=elig_cnt,
        list_total=api_total if api_total > 0 else ranked_total,
    )


@dataclass
class EventIdProbeResult:
    """Result of polite 1-page live validation for a submitted Leaderboard Resource ID."""

    outcome: str  # "valid" | "warning" | "wrong" | "blocked"
    resource_id: int
    reason_code: str = "ok"
    reason_detail: str = ""
    warnings: list[tuple[str, str]] = field(default_factory=list)  # [(code, detail), ...]
    ranked_total: int | None = None
    eligible_user_count: int | None = None
    top_volume: Decimal | None = None
    top_user_masked: str | None = None
    binance_updated_at: datetime | None = None
    http_status: int | None = None
    sample_row_count: int = 0
    duration_seconds: float = 0.0

    @property
    def warning_codes(self) -> list[str]:
        return [code for code, _ in self.warnings]


def validate_event_id_format(raw: str) -> tuple[int | None, str | None]:
    """Validate submitted Event ID format (digits only, reasonable length/range, non-empty)."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None, "empty"
    if not re.fullmatch(r"\d+", cleaned):
        return None, "not_digits"
    if len(cleaned) < EVENT_ID_MIN_DIGITS or len(cleaned) > EVENT_ID_MAX_DIGITS:
        return None, "out_of_range"
    val = int(cleaned)
    if val <= 0:
        return None, "out_of_range"
    return val, None


def _parse_min_volume_usd(detail: dict[str, Any] | None) -> Decimal | None:
    if not detail:
        return None
    extra = detail.get("extra_json") or {}
    raw_min = extra.get("min_volume")
    if raw_min is None:
        return None
    m = _MIN_VOLUME_NUM_RE.search(str(raw_min))
    if not m:
        return None
    try:
        val = Decimal(m.group(1).replace(",", ""))
        return val if val > 0 else None
    except InvalidOperation:
        return None


def _row_has_positive_reward(row: dict[str, Any]) -> bool:
    for key in ("rewardCount", "reward", "estimatedReward"):
        val = row.get(key)
        if val is None:
            continue
        s = str(val).strip()
        if not s:
            continue
        cleaned = _VOLUME_CLEAN_RE.sub("", s)
        if cleaned:
            try:
                if Decimal(cleaned) > 0:
                    return True
            except InvalidOperation:
                pass
    return False


async def probe_leaderboard_resource_id(
    http_client: OfficialBinanceClient,
    resource_id: int,
    event: dict[str, Any],
    detail: dict[str, Any] | None = None,
    *,
    known_main_ids: dict[int, str] | None = None,
    now_utc: datetime | None = None,
    error_log: Any | None = None,
) -> EventIdProbeResult:
    """Validate a candidate Main Leaderboard Resource ID with ONE polite page probe.

    Outcomes:
      - "wrong": HTTP 400/404/422, API success=false / illegal parameter, empty data,
                 or rows present with mismatched resourceId. Never auto-saved.
      - "blocked": HTTP 429/403/202/5xx or network/timeout error. Distinct from wrong ID!
      - "warning": Probe returned data with suspicious signals (zero eligible on running
                   event, missing/stale updatedTime, Sprint-ID heuristic, duplicate ID,
                   cross-check anomaly). Requires explicit retry or unverified override.
      - "valid": Technical checks passed; UI must still show probe summary & ask confirm.
    """
    rid = int(resource_id)
    now_dt = now_utc or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    started = time.monotonic()

    try:
        resp = await http_client.post_json(
            GROWTH_PAAS_SUMMARY_URL,
            json_body={
                "resourceId": rid,
                "pageIndex": 1,
                "pageSize": GROWTH_PAAS_MAX_PAGE_SIZE,
            },
            bypass_cache=True,
            raise_on_error=True,
        )
    except FetchError as exc:
        dur = max(0.0, time.monotonic() - started)
        status = getattr(exc, "status_code", None)
        msg_low = str(exc).lower()
        if status in (400, 404, 422) or any(
            tok in msg_low for tok in ("illegal parameter", "invalid param", "not found")
        ):
            return EventIdProbeResult(
                outcome="wrong",
                resource_id=rid,
                reason_code="http_illegal_param",
                reason_detail=f"HTTP {status}" if status else str(exc)[:160],
                http_status=status,
                duration_seconds=dur,
            )
        if error_log is not None:
            await error_log.log(
                severity="WARNING",
                component="leaderboard",
                error_type=type(exc).__name__,
                message=f"Event ID live probe blocked/unreachable for resourceId={rid}: {exc}",
                exc=exc,
                event_id=str(event.get("id")) if event.get("id") else None,
                bot_action="reported verification blocked (not wrong ID); offered retry or unverified save",
            )
        return EventIdProbeResult(
            outcome="blocked",
            resource_id=rid,
            reason_code="probe_blocked",
            reason_detail=f"HTTP {status}" if status else str(exc)[:160],
            http_status=status,
            duration_seconds=dur,
        )
    except Exception as exc:  # noqa: BLE001
        dur = max(0.0, time.monotonic() - started)
        if error_log is not None:
            await error_log.log(
                severity="WARNING",
                component="leaderboard",
                error_type=type(exc).__name__,
                message=f"Event ID live probe error for resourceId={rid}: {exc}",
                exc=exc,
                event_id=str(event.get("id")) if event.get("id") else None,
                bot_action="reported verification blocked (not wrong ID); offered retry or unverified save",
            )
        return EventIdProbeResult(
            outcome="blocked",
            resource_id=rid,
            reason_code="probe_blocked",
            reason_detail=str(exc)[:160],
            duration_seconds=dur,
        )

    dur = max(0.0, time.monotonic() - started)
    if not isinstance(resp, dict) or resp.get("success") is not True:
        api_msg = ""
        if isinstance(resp, dict):
            api_msg = str(resp.get("message") or resp.get("code") or "success=false")[:160]
        else:
            api_msg = "invalid JSON payload"
        return EventIdProbeResult(
            outcome="wrong",
            resource_id=rid,
            reason_code="api_rejected",
            reason_detail=api_msg,
            duration_seconds=dur,
        )

    data_obj = resp.get("data")
    if not isinstance(data_obj, dict) or not data_obj:
        return EventIdProbeResult(
            outcome="wrong",
            resource_id=rid,
            reason_code="empty_data",
            reason_detail="empty data object",
            duration_seconds=dur,
        )

    rsl = data_obj.get("resourceSummaryList")
    if not isinstance(rsl, dict) or not isinstance(rsl.get("data"), list):
        return EventIdProbeResult(
            outcome="wrong",
            resource_id=rid,
            reason_code="empty_data",
            reason_detail="missing resourceSummaryList",
            duration_seconds=dur,
        )

    rows: list[Any] = rsl.get("data") or []
    try:
        api_total = int(rsl.get("total") or 0)
    except (TypeError, ValueError):
        api_total = 0

    elig_raw = data_obj.get("eligibleUserCount")
    eligible_count: int | None = None
    if elig_raw is not None and not isinstance(elig_raw, bool):
        try:
            eligible_count = int(elig_raw)
        except (TypeError, ValueError):
            eligible_count = None

    updated_raw = data_obj.get("updatedTime")
    updated_at: datetime | None = None
    if updated_raw not in (None, "", 0, "0"):
        updated_at = _parse_iso_dt(updated_raw)

    # Check row resourceId mismatch BEFORE warnings -> hard WRONG ID
    row_rids: list[int] = []
    for item in rows:
        if isinstance(item, dict) and item.get("resourceId") is not None:
            try:
                row_rids.append(int(item["resourceId"]))
            except (TypeError, ValueError):
                return EventIdProbeResult(
                    outcome="wrong",
                    resource_id=rid,
                    reason_code="row_resource_id_mismatch",
                    reason_detail="non-numeric row resourceId",
                    duration_seconds=dur,
                )
    if row_rids and (all(r != rid for r in row_rids) or any(r != rid for r in row_rids)):
        sample_rids = sorted({r for r in row_rids if r != rid})[:3]
        return EventIdProbeResult(
            outcome="wrong",
            resource_id=rid,
            reason_code="row_resource_id_mismatch",
            reason_detail=f"rows belong to resourceId={sample_rids}, expected {rid}",
            duration_seconds=dur,
        )

    # Completely blank response with zero rows, zero total, no eligibleUserCount, no updatedTime -> WRONG
    if (
        not rows
        and api_total == 0
        and eligible_count is None
        and updated_at is None
    ):
        return EventIdProbeResult(
            outcome="wrong",
            resource_id=rid,
            reason_code="empty_data",
            reason_detail="0 rows and no leaderboard metadata returned",
            ranked_total=0,
            duration_seconds=dur,
        )

    deduped = deduplicate_ranked_rows([r for r in rows if isinstance(r, dict)])
    ranked_total = api_total if api_total > 0 else len(deduped)
    top_vol = deduped[0]["volume_dec"] if deduped else None
    top_user = deduped[0]["user_masked"] if deduped else None

    start_at = event.get("start_at")
    if isinstance(start_at, datetime) and start_at.tzinfo is None:
        start_at = start_at.replace(tzinfo=timezone.utc)
    end_at = event.get("end_at")
    if isinstance(end_at, datetime) and end_at.tzinfo is None:
        end_at = end_at.replace(tzinfo=timezone.utc)
    status = str(event.get("status") or "")
    already_started = isinstance(start_at, datetime) and now_dt >= start_at

    warnings: list[tuple[str, str]] = []

    # 1. Zero eligible / total == 0 check
    if (eligible_count == 0 or api_total == 0 or not deduped) and (
        status == "running" and already_started
    ):
        warnings.append(
            (
                "zero_eligible_running",
                f"eligibleUserCount={eligible_count if eligible_count is not None else 0}, total={api_total}",
            )
        )
    elif not deduped and status == "upcoming":
        warnings.append(("upcoming_empty", "total=0 (upcoming event has no ranked rows yet)"))

    # 2. updatedTime missing/zero or far outside event period
    if updated_at is None:
        warnings.append(("updated_time_missing", "updatedTime is missing or 0"))
    else:
        if isinstance(start_at, datetime) and updated_at < (start_at - timedelta(hours=1)):
            warnings.append(
                (
                    "updated_time_before_start",
                    f"updatedTime {updated_at.strftime('%Y-%m-%d %H:%M UTC')} is before event start {start_at.strftime('%Y-%m-%d %H:%M UTC')}",
                )
            )
        elif isinstance(end_at, datetime) and updated_at > (end_at + timedelta(days=30)):
            warnings.append(
                (
                    "updated_time_after_end",
                    f"updatedTime {updated_at.strftime('%Y-%m-%d %H:%M UTC')} is far after event end {end_at.strftime('%Y-%m-%d %H:%M UTC')}",
                )
            )

    # 3. Duplicate ID / Sprint-ID proximity & scale heuristic
    known = known_main_ids or {}
    if rid in known:
        warnings.append(
            ("duplicate_other_event", f"already assigned to: {known[rid]}")
        )
    else:
        for known_rid, known_title in known.items():
            diff = abs(rid - int(known_rid))
            if 1 <= diff <= SPRINT_PROXIMITY_DELTA:
                warnings.append(
                    (
                        "sprint_pattern_proximity",
                        f"ID {rid} is {diff} away from Main ID {known_rid} ({known_title})",
                    )
                )
                break

    # Heuristic sprint signal: explicit "sprint" label in rows OR Top-5-only reward cliff
    has_sprint_label = any(
        isinstance(r, dict)
        and any(
            "sprint" in str(r.get(k) or "").lower()
            for k in ("resourceName", "moduleName", "title", "name", "type")
        )
        for r in rows[:20]
    )
    top5_only_rewards = False
    if len(rows) >= 10:
        first5 = [r for r in rows[:5] if isinstance(r, dict)]
        next5 = [r for r in rows[5:10] if isinstance(r, dict)]
        if (
            len(first5) == 5
            and len(next5) == 5
            and all(_row_has_positive_reward(r) for r in first5)
            and all(not _row_has_positive_reward(r) for r in next5)
        ):
            top5_only_rewards = True
    if has_sprint_label or top5_only_rewards:
        warnings.append(
            (
                "sprint_scale_heuristic",
                "reward/row pattern resembles a Sprint Round (Top-5 only), not Main Reward Pool",
            )
        )

    # 4. Cross-checks: event age vs ranked count, min volume, descending volumes
    if status == "running" and isinstance(start_at, datetime) and already_started:
        age_hours = (now_dt - start_at).total_seconds() / 3600.0
        if age_hours >= 24.0 and 0 < ranked_total <= 25:
            warnings.append(
                (
                    "low_ranked_for_age",
                    f"only {ranked_total} ranked users after {int(age_hours)}h (may be Sprint or wrong event)",
                )
            )

    min_vol = _parse_min_volume_usd(detail)
    if min_vol is not None and top_vol is not None and top_vol < min_vol:
        warnings.append(
            (
                "top_vol_below_min",
                f"Top 1 volume (${top_vol}) is below event minimum volume (${min_vol})",
            )
        )

    if len(deduped) >= 2:
        for prev_r, cur_r in zip(deduped, deduped[1:]):
            if prev_r["rank"] < cur_r["rank"] and cur_r["volume_dec"] > (
                prev_r["volume_dec"] + Decimal("1")
            ):
                warnings.append(
                    (
                        "volumes_not_descending",
                        f"rank #{cur_r['rank']} volume exceeds rank #{prev_r['rank']}",
                    )
                )
                break

    if warnings:
        return EventIdProbeResult(
            outcome="warning",
            resource_id=rid,
            reason_code=warnings[0][0],
            reason_detail=warnings[0][1],
            warnings=warnings,
            ranked_total=ranked_total,
            eligible_user_count=eligible_count,
            top_volume=top_vol,
            top_user_masked=top_user,
            binance_updated_at=updated_at,
            sample_row_count=len(deduped),
            duration_seconds=dur,
        )

    return EventIdProbeResult(
        outcome="valid",
        resource_id=rid,
        reason_code="ok",
        ranked_total=ranked_total,
        eligible_user_count=eligible_count,
        top_volume=top_vol,
        top_user_masked=top_user,
        binance_updated_at=updated_at,
        sample_row_count=len(deduped),
        duration_seconds=dur,
    )


POST_END_PROBE_WINDOW_HOURS = 480  # Full 20-day retention window (20 * 24h)
POST_END_SETTLE_UNCHANGED_PROBES = 0  # Disabled per Section 9: never stop after unchanged probes inside 20d


class LeaderboardChecker:
    """Polite Spot Tournament leaderboard checker with global + per-event locks & cooldowns (§6).

    Post-end final-settlement rule (Section 9 — full 20-day retention window):
      After a Spot Tournament reaches `status='ended'`, the 5-minute light probe continues
      for the ENTIRE 20-day post-end retention window (`POST_END_PROBE_WINDOW_HOURS = 480h`)
      until the event expires past 20 days or is deleted/tombstoned.
      Every distinct changed snapshot hash fires a Final Leaderboard Update notification
      (multiple late corrections inside 20 days each notify once; identical hashes never repeat).
    """

    def __init__(
        self,
        http_client: OfficialBinanceClient,
        db: Any,
        notifier: Any,
        cache: Any | None = None,
        error_log: Any | None = None,
        price_service: Any | None = None,
        *,
        manual_cooldown_seconds: float = MANUAL_UPDATE_COOLDOWN_SECONDS,
        page_concurrency: int = LEADERBOARD_PAGE_CONCURRENCY,
        page_delay_range: tuple[float, float] = LEADERBOARD_PAGE_DELAY_RANGE,
        probe_interval_seconds: int = 300,
        probe_block_pause_seconds: float = PROBE_BLOCK_PAUSE_SECONDS,
        stagger_max_seconds: int = PROBE_STAGGER_MAX_SECONDS,
        post_end_window_hours: int = POST_END_PROBE_WINDOW_HOURS,
        post_end_settle_unchanged_probes: int = POST_END_SETTLE_UNCHANGED_PROBES,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.http = http_client
        self.db = db
        self.notifier = notifier
        self.cache = cache
        self.error_log = error_log
        self.price_service = price_service
        self.manual_cooldown_seconds = max(0.0, float(manual_cooldown_seconds))
        self.page_concurrency = min(max(1, int(page_concurrency)), 3)
        self.page_delay_range = page_delay_range
        self.probe_interval_seconds = max(120, int(probe_interval_seconds))
        self.probe_block_pause_seconds = max(60.0, float(probe_block_pause_seconds))
        self.stagger_max_seconds = max(0, int(stagger_max_seconds))
        self.post_end_window_hours = max(1, int(post_end_window_hours))
        self.post_end_settle_unchanged_probes = max(0, int(post_end_settle_unchanged_probes))
        self._sleep = sleep_fn
        self._jitter = jitter_fn
        # Global lock ensures multiple tournaments (e.g. Season 15 + 16) NEVER burst together
        self._global_fetch_lock = asyncio.Lock()
        self._event_locks: dict[str, asyncio.Lock] = {}
        self._last_manual_mono: dict[str, float] = {}
        self._last_landing_attempt_mono: dict[str, float] = {}
        self._fetch_meta: dict[str, dict[str, Any]] = {}
        self._last_fetch_result: dict[str, LeaderboardFetchResult] = {}
        # Post-end settlement tracker per event_id
        self._post_end_state: dict[str, dict[str, Any]] = {}
        # Light 5-minute probe tracking (completely independent of token price source backoff)
        self._probe_meta: dict[str, dict[str, Any]] = {}
        self._last_probe_signal: dict[str, tuple[str | None, int | None, int | None, str | None]] = {}
        self._probe_paused_until_mono: dict[str, float] = {}
        self._probe_paused_until_utc: dict[str, datetime] = {}
        self._probe_pause_reason: dict[str, str] = {}
        self._probe_incident_logged: dict[str, bool] = {}
        self._probe_consecutive_failures: dict[str, int] = {}
        self._probe_last_error: str | None = None
        self._last_probe_offsets: dict[str, int] = {}
        self._timing_metrics: dict[str, dict[str, Any]] = {}
        self._last_delay_metrics: dict[str, Any] = {}
        self._last_notify_at: dict[str, datetime] = {}
        self._bg_price_tasks: set[asyncio.Task[Any]] = set()
        self._next_cycle_provider: Callable[[], datetime | None] | None = None
        self._last_cycle_started_mono: float = 0.0
        self._last_cycle_started_utc: datetime | None = None
        self._last_cycle_summary: dict[str, Any] = {
            "last_cycle_at": None,
            "last_result": "never",
            "last_error": None,
            "latest_binance_updated_at": None,
            "probed": 0,
            "signals": 0,
            "updated": 0,
            "paused": 0,
            "missing_id_count": 0,
            "errors": 0,
        }

    MAX_TRACKED_EVENTS = 256

    def _prune_event_state(
        self, max_entries: int | None = None, *, active_ids: set[str] | None = None
    ) -> None:
        """Keep all per-event in-memory tracking dicts bounded on long-running workers."""
        cap = self.MAX_TRACKED_EVENTS if max_entries is None else max(16, int(max_entries))
        protected = active_ids or set()
        if len(self._event_locks) >= cap:
            unlocked = [
                k for k, lk in self._event_locks.items() if not lk.locked() and k not in protected
            ]
            drop_n = max(1, len(self._event_locks) - cap + (cap // 4))
            for k in unlocked[:drop_n]:
                self._event_locks.pop(k, None)

        for store in (
            self._last_manual_mono,
            self._last_landing_attempt_mono,
            self._fetch_meta,
            self._last_fetch_result,
            self._post_end_state,
            self._probe_meta,
            self._last_probe_signal,
            self._probe_paused_until_mono,
            self._probe_paused_until_utc,
            self._probe_pause_reason,
            self._probe_incident_logged,
            self._probe_consecutive_failures,
            self._last_probe_offsets,
            self._timing_metrics,
            self._last_notify_at,
        ):
            if len(store) >= cap:
                evictable = [k for k in store.keys() if k not in protected]
                drop_n = max(1, len(store) - cap + (cap // 4))
                for k in evictable[:drop_n]:
                    store.pop(k, None)

    def _get_event_lock(self, event_id: str) -> asyncio.Lock:
        lock = self._event_locks.get(event_id)
        if lock is None:
            if (
                len(self._event_locks) >= self.MAX_TRACKED_EVENTS
                or len(self._probe_meta) >= self.MAX_TRACKED_EVENTS
                or len(self._fetch_meta) >= self.MAX_TRACKED_EVENTS
            ):
                self._prune_event_state()
            lock = asyncio.Lock()
            self._event_locks[event_id] = lock
        return lock

    def get_last_fetch_meta(self, event_id: str) -> dict[str, Any] | None:
        meta = self._fetch_meta.get(str(event_id))
        return dict(meta) if meta else None

    def get_last_cycle_summary(self) -> dict[str, Any]:
        return dict(self._last_cycle_summary)

    def get_probe_telemetry(self, *, now_utc: datetime | None = None) -> dict[str, Any]:
        """In-memory Admin Stats telemetry for last leaderboard probe time, result, and data age."""
        now_dt = now_utc or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        else:
            now_dt = now_dt.astimezone(timezone.utc)
        now_m = time.monotonic()

        summary = self._last_cycle_summary
        last_at_dt = _parse_iso_dt(summary.get("last_cycle_at"))
        latest_meta_dt: datetime | None = None
        latest_meta_status: str | None = None
        latest_meta_err: str | None = None
        latest_binance_dt = _parse_iso_dt(summary.get("latest_binance_updated_at"))
        active_paused = 0
        for ev_id, meta in self._probe_meta.items():
            m_dt = _parse_iso_dt(meta.get("last_probe_at"))
            if m_dt is not None and (latest_meta_dt is None or m_dt > latest_meta_dt):
                latest_meta_dt = m_dt
                latest_meta_status = str(meta.get("status") or "")
                latest_meta_err = meta.get("pause_reason") or meta.get("last_error")
            b_dt = _parse_iso_dt(meta.get("binance_updated_at"))
            if b_dt is not None and (latest_binance_dt is None or b_dt > latest_binance_dt):
                latest_binance_dt = b_dt
            if self._probe_paused_until_mono.get(ev_id, 0.0) > now_m:
                active_paused += 1

        use_meta = latest_meta_dt is not None and (last_at_dt is None or latest_meta_dt > last_at_dt)
        eff_probe_dt = latest_meta_dt if use_meta else last_at_dt
        probed = int(summary.get("probed") or 0)
        updated = int(summary.get("updated") or 0)
        errors = int(summary.get("errors") or 0)
        paused = max(int(summary.get("paused") or 0), active_paused)
        missing_id_count = int(summary.get("missing_id_count") or 0)
        last_result = str(summary.get("last_result") or "never")
        last_error = summary.get("last_error") or self._probe_last_error

        if use_meta and latest_meta_status:
            if latest_meta_status in ("signal_updated", "catchup_notified"):
                last_result = "updated"
                probed = max(probed, 1)
                updated = max(updated, 1)
                last_error = None
            elif latest_meta_status in ("unchanged", "signal_same_hash"):
                last_result = "unchanged"
                probed = max(probed, 1)
                last_error = None
            elif latest_meta_status == "paused_blocked":
                last_result = "error"
                errors = max(errors, 1)
                last_error = latest_meta_err or last_error

        consec_max = max(self._probe_consecutive_failures.values(), default=0)
        data_stale = bool(
            latest_binance_dt is not None and (now_dt - latest_binance_dt) > timedelta(hours=2)
        )
        return {
            "last_probe_at": eff_probe_dt.astimezone(timezone.utc).isoformat() if eff_probe_dt else None,
            "last_result": last_result,
            "probed": probed,
            "updated": updated,
            "errors": errors,
            "paused": paused,
            "missing_id_count": missing_id_count,
            "last_error": str(last_error)[:80] if last_error else None,
            "consecutive_failures": consec_max,
            "latest_binance_updated_at": (
                latest_binance_dt.astimezone(timezone.utc).isoformat() if latest_binance_dt else None
            ),
            "data_stale_over_2h": data_stale,
        }

    def _compute_error_pause(self, ev_id: str, exc: Exception) -> tuple[float, str, bool]:
        """Compute bounded pause duration without silently stalling for hours on transient errors.

        - Explicit blocks (HTTP 429/403/418/202): polite block pause (capped at MAX_PROBE_PAUSE_SECONDS).
        - Internal HTTP client backoff: wait only the remaining backoff (capped at 5 min).
        - Transient errors (timeout, 5xx, network, partial page): short progressive backoff
          (1m -> 3m -> 5m cap <= probe_interval_seconds) so the next cycle always retries.
        """
        reason = self._extract_pause_reason(exc)
        status_code = getattr(exc, "status_code", None)
        retry_after = getattr(exc, "retry_after", None)
        ra = float(retry_after) if isinstance(retry_after, (int, float)) and retry_after > 0 else 0.0
        low = str(exc).lower()

        if "in polite rate-limit backoff" in low:
            pause_s = min(max(ra, 30.0), CLIENT_BACKOFF_MAX_PAUSE_SECONDS)
            return pause_s, reason, False

        if isinstance(status_code, int) and status_code in (202, 403, 418, 429):
            cap = max(self.probe_block_pause_seconds, MAX_PROBE_PAUSE_SECONDS)
            pause_s = min(max(self.probe_block_pause_seconds, ra), cap)
            return pause_s, reason, True

        consec = max(1, int(self._probe_consecutive_failures.get(ev_id, 1)))
        step = TRANSIENT_PROBE_BACKOFF_STEPS[
            min(consec - 1, len(TRANSIENT_PROBE_BACKOFF_STEPS) - 1)
        ]
        pause_s = min(max(step, min(ra, float(self.probe_interval_seconds))), float(self.probe_interval_seconds))
        return pause_s, reason, False

    def get_last_delay_metrics(self, event_id: str | None = None) -> dict[str, Any]:
        """Return recorded probe_time, binance_stamp, detected_time, notify_time & delay_seconds."""
        if event_id is not None:
            return dict(self._timing_metrics.get(str(event_id)) or {})
        return dict(self._last_delay_metrics)

    @staticmethod
    def _format_stamp_utc_dhaka(dt: datetime | None) -> tuple[str, str]:
        if not isinstance(dt, datetime):
            return "none", "none"
        utc_dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        dhaka_dt = utc_dt.astimezone(DHAKA_TZ)
        return (
            utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            dhaka_dt.strftime("%Y-%m-%d %H:%M:%S+06"),
        )

    def set_next_cycle_provider(
        self, provider: Callable[[], datetime | None] | None
    ) -> None:
        """Attach APScheduler's next_run_time callback for accurate next-probe visibility."""
        self._next_cycle_provider = provider

    @staticmethod
    def _extract_pause_reason(exc: Exception) -> str:
        """Concise human-readable reason for a leaderboard probe pause (never leaks secrets)."""
        status_code = getattr(exc, "status_code", None)
        if isinstance(status_code, int) and status_code > 0:
            if status_code == 202:
                return "HTTP 202 WAF"
            return f"HTTP {status_code}"
        msg = str(exc)
        for code in (418, 429, 403, 202, 503, 502, 500):
            if f"HTTP {code}" in msg or f"status={code}" in msg:
                return "HTTP 202 WAF" if code == 202 else f"HTTP {code}"
        low = msg.lower()
        if "timeout" in type(exc).__name__.lower() or "timeout" in low:
            return "timeout"
        if "backoff" in low:
            return "rate-limit backoff"
        return type(exc).__name__

    @staticmethod
    def _extract_stored_snapshot_times(
        detail: dict[str, Any] | None,
        snapshot: dict[str, Any] | None,
    ) -> tuple[datetime | None, datetime | None]:
        """Extract (last_fetch_dt, last_signal_dt) from DB snapshot and/or persisted extra_json."""
        extra = (detail.get("extra_json") or {}) if detail else {}
        persisted = extra.get("leaderboard_after_1000")
        p_dict = persisted if isinstance(persisted, dict) else {}

        fetch_dt: datetime | None = None
        if snapshot and snapshot.get("fetched_at") is not None:
            fetch_dt = _parse_iso_dt(snapshot.get("fetched_at"))
        if fetch_dt is None and p_dict.get("calculated_at") is not None:
            fetch_dt = _parse_iso_dt(p_dict.get("calculated_at"))
        if fetch_dt is None and p_dict.get("binance_updated_at") is not None:
            fetch_dt = _parse_iso_dt(p_dict.get("binance_updated_at"))

        signal_dt: datetime | None = None
        if snapshot and snapshot.get("binance_updated_at") is not None:
            signal_dt = _parse_iso_dt(snapshot.get("binance_updated_at"))
        if signal_dt is None and p_dict.get("binance_updated_at") is not None:
            signal_dt = _parse_iso_dt(p_dict.get("binance_updated_at"))
        if signal_dt is None:
            signal_dt = fetch_dt

        return fetch_dt, signal_dt

    def get_probe_status(
        self,
        event_id: str,
        *,
        event: dict[str, Any] | None = None,
        detail: dict[str, Any] | None = None,
        snapshot: dict[str, Any] | None = None,
        now_mono: float | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Return admin-facing probe visibility: last probe, signal, full fetch (DB-restored), next probe."""
        ev_id = str(event_id)
        now_m = time.monotonic() if now_mono is None else now_mono
        now_dt = now_utc or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        else:
            now_dt = now_dt.astimezone(timezone.utc)

        pmeta = self._probe_meta.get(ev_id) or {}
        fmeta = self._fetch_meta.get(ev_id) or {}
        has_id = is_verified_event_id(event, detail) if event is not None else (ev_id in self._probe_meta)

        # Restore last full fetch & last signal timestamps from DB snapshot after worker restarts
        stored_fetch_dt, stored_signal_dt = self._extract_stored_snapshot_times(detail, snapshot)
        mem_fetch_at = fmeta.get("last_fetch_at")
        mem_signal_at = pmeta.get("last_signal_at")
        last_fetch_at = mem_fetch_at or (
            stored_fetch_dt.astimezone(timezone.utc).isoformat() if stored_fetch_dt else None
        )
        last_fetch_status = fmeta.get("status") or (
            "stored_snapshot" if stored_fetch_dt is not None else None
        )
        last_fetch_restored = bool(not mem_fetch_at and stored_fetch_dt is not None)

        last_signal_at = mem_signal_at or (
            stored_signal_dt.astimezone(timezone.utc).isoformat() if stored_signal_dt else None
        )
        last_signal_restored = bool(
            (not mem_signal_at and stored_signal_dt is not None)
            or pmeta.get("last_signal_restored", False)
        )

        # Latest Binance data stamp + when the bot received that snapshot (for per-event Admin Stats)
        extra = (detail.get("extra_json") or {}) if detail else {}
        persisted = extra.get("leaderboard_after_1000")
        p_dict = persisted if isinstance(persisted, dict) else {}
        binance_data_dt = (
            _parse_iso_dt(pmeta.get("binance_updated_at"))
            or _parse_iso_dt(fmeta.get("binance_updated_at"))
            or _parse_iso_dt(p_dict.get("binance_updated_at"))
            or _parse_iso_dt(snapshot.get("binance_updated_at") if snapshot else None)
        )
        received_dt = (
            _parse_iso_dt(fmeta.get("received_at"))
            or _parse_iso_dt(p_dict.get("received_at"))
            or _parse_iso_dt(snapshot.get("received_at") if snapshot else None)
            or _parse_iso_dt(snapshot.get("fetched_at") if snapshot else None)
            or stored_fetch_dt
        )
        data_stale_over_2h = bool(
            binance_data_dt is not None
            and str((event or {}).get("status") or "").lower() != "ended"
            and (now_dt - binance_data_dt) > timedelta(hours=2)
        )

        paused_until = self._probe_paused_until_mono.get(ev_id, 0.0)
        paused_rem_s = max(0.0, paused_until - now_m) if paused_until > now_m else 0.0
        is_paused = paused_rem_s > 0
        pause_reason = self._probe_pause_reason.get(ev_id) if is_paused else None
        paused_until_at: str | None = None

        next_probe_min: int | None = None
        next_probe_at: str | None = None
        stagger_s = int(self._last_probe_offsets.get(ev_id, 0))

        if not has_id:
            next_probe_min = None
            next_probe_at = None
        elif is_paused:
            resume_dt = self._probe_paused_until_utc.get(ev_id) or (
                now_dt + timedelta(seconds=paused_rem_s)
            )
            if resume_dt.tzinfo is None:
                resume_dt = resume_dt.replace(tzinfo=timezone.utc)
            paused_until_at = resume_dt.astimezone(timezone.utc).isoformat()
            next_probe_at = paused_until_at
            next_probe_min = max(1, int(math.ceil(paused_rem_s / 60.0)))
        else:
            sched_dt: datetime | None = None
            if self._next_cycle_provider is not None:
                try:
                    raw_sched = self._next_cycle_provider()
                    if isinstance(raw_sched, datetime):
                        sched_dt = (
                            raw_sched.replace(tzinfo=timezone.utc)
                            if raw_sched.tzinfo is None
                            else raw_sched.astimezone(timezone.utc)
                        )
                except Exception:  # noqa: BLE001
                    sched_dt = None

            if sched_dt is not None:
                target_dt = sched_dt + timedelta(seconds=stagger_s)
                rem_s = max(0.0, (target_dt - now_dt).total_seconds())
                # Guard against stale/drifted clock > interval + stagger
                max_normal_s = float(self.probe_interval_seconds + self.stagger_max_seconds)
                if rem_s > max_normal_s:
                    rem_s = float(self.probe_interval_seconds + stagger_s)
                    target_dt = now_dt + timedelta(seconds=rem_s)
            else:
                last_probe_mono = pmeta.get("last_probe_mono")
                if isinstance(last_probe_mono, (int, float)) and last_probe_mono > 0:
                    elapsed = max(0.0, now_m - last_probe_mono)
                    if elapsed < self.probe_interval_seconds:
                        rem_s = float(self.probe_interval_seconds) - elapsed
                    else:
                        # Periodic cycle runs every probe_interval_seconds
                        rem_s = float(self.probe_interval_seconds) - (
                            elapsed % float(self.probe_interval_seconds)
                        )
                else:
                    rem_s = float(self.probe_interval_seconds + stagger_s)
                target_dt = now_dt + timedelta(seconds=rem_s)

            next_probe_min = max(1, int(math.ceil(rem_s / 60.0))) if rem_s > 0 else 1
            next_probe_at = target_dt.astimezone(timezone.utc).isoformat()

        return {
            "has_verified_id": has_id,
            "last_probe_at": pmeta.get("last_probe_at"),
            "last_probe_status": pmeta.get("status") or ("missing_event_id" if not has_id else "pending"),
            "last_signal_at": last_signal_at,
            "last_signal_restored": last_signal_restored,
            "last_fetch_at": last_fetch_at,
            "last_fetch_status": last_fetch_status,
            "last_fetch_restored": last_fetch_restored,
            "binance_data_at": (
                binance_data_dt.astimezone(timezone.utc).isoformat() if binance_data_dt else None
            ),
            "received_at": (
                received_dt.astimezone(timezone.utc).isoformat() if received_dt else None
            ),
            "data_stale_over_2h": data_stale_over_2h,
            "consecutive_failures": int(self._probe_consecutive_failures.get(ev_id, 0)),
            "last_error": pmeta.get("pause_reason") or pmeta.get("last_error"),
            "paused": is_paused,
            "pause_reason": pause_reason,
            "paused_until_at": paused_until_at,
            "paused_remaining_minutes": max(1, int(math.ceil(paused_rem_s / 60.0))) if is_paused else 0,
            "next_probe_in_minutes": next_probe_min,
            "next_probe_at": next_probe_at,
            "stagger_offset_seconds": stagger_s,
            "probe_interval_seconds": self.probe_interval_seconds,
            "delay_metrics": dict(self._timing_metrics.get(ev_id) or {}),
            "now_utc": now_dt.isoformat(),
        }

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
        rank_1001_volume: Decimal | None = None,
        tier_cutoffs: dict[str, str] | None = None,
        binance_updated_at: datetime | None = None,
        received_at: datetime | None = None,
        resource_id: int | None = None,
        source: str = "binance_api",
        eligible_user_count: int | None = None,
        list_total: int | None = None,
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
        eff_rank_1001 = rank_1001_volume
        if ranked_entries and (after_1000_count is None or after_1000_total_volume is None):
            agg = compute_leaderboard_aggregates(ranked_entries)
            if agg["status"] in ("ok", "under_1000"):
                ranked_total = ranked_total if ranked_total is not None else agg["ranked_total"]
                after_1000_count = agg["after_1000_count"]
                after_1000_total_volume = agg["after_1000_total_volume"]
                if eff_rank_1001 is None:
                    eff_rank_1001 = agg.get("rank_1001_volume")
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
            rank_1001_volume=eff_rank_1001,
        )
        latest = await self.db.get_latest_leaderboard(event["id"])
        if latest and latest.get("snapshot_hash") == snap_hash:
            return False  # Unchanged -> NO DB write, NO notification (§6.3)

        is_final_update = str(event.get("status") or "").lower() == "ended"
        recv_dt = _parse_iso_dt(received_at) or datetime.now(timezone.utc)
        if after_1000_count is not None and after_1000_total_volume is not None:
            raw_agg = {
                "snapshot_hash": snap_hash,
                "ranked_total": ranked_total,
                "after_1000_count": int(after_1000_count),
                "after_1000_total_volume": _fmt_plain_decimal(after_1000_total_volume)
                if isinstance(after_1000_total_volume, Decimal)
                else str(after_1000_total_volume),
                "rank_1001_volume": (
                    _fmt_plain_decimal(eff_rank_1001)
                    if isinstance(eff_rank_1001, Decimal)
                    else (str(eff_rank_1001) if eff_rank_1001 is not None else None)
                ),
                "tier_cutoffs": eff_tier_cutoffs,
                "binance_updated_at": binance_updated_at.astimezone(timezone.utc).isoformat()
                if isinstance(binance_updated_at, datetime)
                else None,
                "received_at": recv_dt.astimezone(timezone.utc).isoformat(),
                "eligible_user_count": int(eligible_user_count) if eligible_user_count is not None else ranked_total,
                "list_total": int(list_total) if list_total is not None else ranked_total,
                "source": source,
                "resource_id": resource_id,
            }
            if is_final_update:
                raw_agg["is_final"] = True
            _store_after_1000_raw(
                snap_hash,
                {
                    **raw_agg,
                    "after_1000_total_volume": after_1000_total_volume,
                    "rank_1001_volume": eff_rank_1001,
                    "binance_updated_at": binance_updated_at,
                    "received_at": recv_dt,
                },
            )
            await self._persist_after_1000_to_db(
                str(event["id"]), raw_agg, resource_id=resource_id
            )

        try:
            await self.db.insert_leaderboard_snapshot(
                event_id=event["id"],
                snapshot_hash=snap_hash,
                top_10=top_10[:10],
                total_participants=total_participants,
                total_volume=total_volume,
                fetched_at=recv_dt,
            )
        except TypeError:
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
            "Leaderboard changed for event_id=%s (hash=%s ranked=%s after_1000=%s final=%s); sending alert",
            event["id"],
            snap_hash[:12],
            ranked_total,
            after_1000_count,
            is_final_update,
        )
        if self.notifier is not None:
            try:
                try:
                    await self.notifier.notify_leaderboard_update(
                        event,
                        snap_hash,
                        top_10[:10],
                        binance_updated_at=binance_updated_at,
                        received_at=recv_dt,
                        after_1000_count=after_1000_count,
                        after_1000_total_volume=after_1000_total_volume,
                        rank_1001_volume=eff_rank_1001,
                        ranked_total=ranked_total,
                        is_final=is_final_update,
                    )
                except TypeError:
                    try:
                        await self.notifier.notify_leaderboard_update(
                            event,
                            snap_hash,
                            top_10[:10],
                            binance_updated_at=binance_updated_at,
                            after_1000_count=after_1000_count,
                            after_1000_total_volume=after_1000_total_volume,
                            ranked_total=ranked_total,
                            is_final=is_final_update,
                        )
                    except TypeError:
                        await self.notifier.notify_leaderboard_update(event, snap_hash, top_10[:10])
                self._last_notify_at[str(event["id"])] = datetime.now(timezone.utc)
            except Exception as notify_exc:  # noqa: BLE001
                logger.exception(
                    "Leaderboard notification failed for event_id=%s (snapshot saved, probe NOT paused): %s",
                    event["id"],
                    notify_exc,
                )
                if self.error_log is not None:
                    await self.error_log.log(
                        severity="ERROR",
                        component="notify",
                        error_type=type(notify_exc).__name__,
                        message=f"Leaderboard notification failed for event_id={event['id']}: {notify_exc}",
                        exc=notify_exc,
                        event_id=str(event["id"]),
                        bot_action="kept snapshot saved and continued probing without 30m pause",
                    )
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

    async def check_event(
        self,
        event: dict[str, Any],
        *,
        raise_on_error: bool = False,
        detected_at: datetime | None = None,
        persist_probe_state: bool = True,
    ) -> bool:
        if event.get("event_type") != "spot_tournament":
            return False
        if (
            event.get("status") not in ("running", "ended")
            or event.get("is_hidden")
            or event.get("needs_review")
        ):
            return False
        ev_id = str(event.get("id") or "")
        ev_lock = self._get_event_lock(ev_id)
        async with ev_lock:
            try:
                # Hold _global_fetch_lock ONLY around Binance HTTP I/O — release before DB writes & Telegram broadcast!
                async with self._global_fetch_lock:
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
                    rank_1001_volume=fetched.rank_1001_volume,
                    tier_cutoffs=fetched.tier_cutoffs,
                    binance_updated_at=fetched.binance_updated_at,
                    received_at=detected_at,
                    resource_id=fetched.resource_id,
                    source=fetched.source,
                    eligible_user_count=fetched.eligible_user_count,
                    list_total=fetched.list_total,
                )
                if fetched.resource_id is not None:
                    upd_iso = (
                        fetched.binance_updated_at.astimezone(timezone.utc).isoformat()
                        if isinstance(fetched.binance_updated_at, datetime)
                        else None
                    )
                    prev_sig = self._last_probe_signal.get(ev_id)
                    prev_vol = prev_sig[3] if (prev_sig and len(prev_sig) >= 4) else None
                    new_vol = (
                        _fmt_plain_decimal(fetched.total_volume)
                        if isinstance(fetched.total_volume, Decimal)
                        else prev_vol
                    )
                    sig_t = (
                        upd_iso,
                        fetched.eligible_user_count if fetched.eligible_user_count is not None else fetched.ranked_total,
                        fetched.list_total if fetched.list_total is not None else fetched.ranked_total,
                        new_vol,
                    )
                    self._last_probe_signal[ev_id] = sig_t
                    if persist_probe_state:
                        latest_snap = await self.db.get_latest_leaderboard(ev_id) if hasattr(self.db, "get_latest_leaderboard") else None
                        l_hash = str((latest_snap or {}).get("snapshot_hash") or "") or None
                        await self._persist_probe_state(
                            ev_id,
                            sig_t,
                            last_full_hash=l_hash,
                            last_full_fetch_at=_parse_iso_dt(detected_at) or datetime.now(timezone.utc),
                            last_notified_hash=(l_hash if changed else None),
                        )
                self._record_fetch_meta(
                    ev_id,
                    "updated" if changed else "unchanged",
                    f"ranked={fetched.ranked_total}, after_1000={fetched.after_1000_count}, "
                    f"pages={fetched.pages_fetched}, {fetched.duration_seconds:.2f}s",
                )
                if fetched.binance_updated_at is not None:
                    self._fetch_meta[ev_id]["binance_updated_at"] = (
                        fetched.binance_updated_at.astimezone(timezone.utc).isoformat()
                    )
                if changed:
                    eff_recv = _parse_iso_dt(detected_at) or datetime.now(timezone.utc)
                    self._fetch_meta[ev_id]["received_at"] = eff_recv.astimezone(timezone.utc).isoformat()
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

    async def probe_resource_id(
        self,
        resource_id: int,
        event: dict[str, Any],
        detail: dict[str, Any] | None = None,
        *,
        known_main_ids: dict[int, str] | None = None,
        now_utc: datetime | None = None,
    ) -> EventIdProbeResult:
        """Polite 1-page live validation of a submitted Main Leaderboard Resource ID."""
        async with self._global_fetch_lock:
            return await probe_leaderboard_resource_id(
                self.http,
                resource_id,
                event,
                detail,
                known_main_ids=known_main_ids,
                now_utc=now_utc,
                error_log=self.error_log,
            )

    async def manual_update_event(
        self, event: dict[str, Any], *, bypass_cooldown: bool = False
    ) -> dict[str, Any]:
        """Admin/Owner-triggered polite Update Leaderboard with per-event cooldown & global lock."""
        ev_id = str(event.get("id") or "")
        if not bypass_cooldown:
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
        if self.price_service is not None:
            try:
                det_for_tok = (
                    await self.db.get_event_detail(ev_id, "en")
                    if hasattr(self.db, "get_event_detail")
                    else None
                )
                _, tok_sym, _ = extract_proportional_tier(det_for_tok, event)
                tok = tok_sym or event.get("prize_token")
                if tok:
                    await self.price_service.refresh_tokens([tok])
            except Exception as exc:  # noqa: BLE001
                logger.debug("Price refresh during manual_update_event skipped: %s", exc)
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
                "rank_1001_volume": res.rank_1001_volume if res else None,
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

    async def _persist_probe_state(
        self,
        event_id: str,
        signal_tuple: tuple[str | None, int | None, int | None, str | None],
        *,
        last_full_hash: str | None = None,
        last_full_fetch_at: datetime | None = None,
        last_notified_hash: str | None = None,
    ) -> None:
        """Durably persist per-season probe state in extra_json + checker_state so restarts skip full fetch when unchanged."""
        s_upd, s_elig, s_tot, s_vol = signal_tuple
        norm_vol = None
        if s_vol is not None:
            vd = _parse_volume_decimal(s_vol)
            norm_vol = _fmt_plain_decimal(vd) if vd is not None else str(s_vol)
        state_obj: dict[str, Any] = {
            "updated_at_iso": s_upd,
            "eligible_user_count": s_elig,
            "list_total": s_tot,
            "total_volume_str": norm_vol,
            "last_full_hash": last_full_hash,
            "last_full_fetch_at": (
                last_full_fetch_at.astimezone(timezone.utc).isoformat()
                if isinstance(last_full_fetch_at, datetime)
                else None
            ),
            "last_notified_hash": last_notified_hash,
        }
        self._last_probe_signal[event_id] = (s_upd, s_elig, s_tot, norm_vol)

        if hasattr(self.db, "get_event_detail") and hasattr(self.db, "upsert_event_detail"):
            try:
                det_en = await self.db.get_event_detail(event_id, "en")
                if det_en is not None:
                    ex = dict(det_en.get("extra_json") or {})
                    prev_state = dict(ex.get("leaderboard_probe_state") or {})
                    merged_state = {
                        **prev_state,
                        **{k: v for k, v in state_obj.items() if v is not None or k in ("updated_at_iso", "eligible_user_count", "list_total", "total_volume_str")},
                    }
                    ex["leaderboard_probe_state"] = merged_state
                    a_meta = dict(ex.get("leaderboard_after_1000") or {})
                    if a_meta:
                        if s_upd is not None:
                            a_meta["binance_updated_at"] = s_upd
                        if s_elig is not None:
                            a_meta["eligible_user_count"] = s_elig
                        if s_tot is not None:
                            a_meta["list_total"] = s_tot
                        if norm_vol is not None:
                            a_meta["probe_total_volume"] = norm_vol
                        ex["leaderboard_after_1000"] = a_meta
                    await self.db.upsert_event_detail(event_id, "en", {**det_en, "extra_json": ex})
            except Exception as exc:  # noqa: BLE001
                logger.debug("Failed persisting leaderboard_probe_state for %s: %s", event_id, type(exc).__name__)

        if hasattr(self.db, "save_market_snapshot"):
            try:
                await self.db.save_market_snapshot(
                    f"lb_probe:{event_id}",
                    {k: v for k, v in state_obj.items() if v is not None},
                    item_count=1,
                    fetched_at=last_full_fetch_at or datetime.now(timezone.utc),
                )
            except Exception:  # noqa: BLE001
                pass

    async def _get_stored_probe_signal(
        self, event_id: str, detail: dict[str, Any] | None
    ) -> tuple[str | None, int | None, int | None, str | None] | None:
        """Read last known (updated_at_iso, eligible_user_count, list_total, total_vol) from memory or DB."""
        cached = self._last_probe_signal.get(event_id)
        if cached is not None:
            if len(cached) == 3:
                return (cached[0], cached[1], cached[2], None)
            return cached
        extra = (detail.get("extra_json") or {}) if detail else {}

        # 1. Canonical v2.2.1 persisted probe state inside event_details.extra_json
        probe_st = extra.get("leaderboard_probe_state")
        if isinstance(probe_st, dict) and probe_st:
            upd_dt = _parse_iso_dt(probe_st.get("updated_at_iso"))
            upd_iso = upd_dt.astimezone(timezone.utc).isoformat() if upd_dt else None
            elig = probe_st.get("eligible_user_count")
            ltotal = probe_st.get("list_total")
            v_dec = _parse_volume_decimal(probe_st.get("total_volume_str"))
            v_str = _fmt_plain_decimal(v_dec) if v_dec is not None else None
            sig = (
                upd_iso,
                int(elig) if elig is not None else None,
                int(ltotal) if ltotal is not None else None,
                v_str,
            )
            self._last_probe_signal[event_id] = sig
            return sig

        # 2. Fallback to market_snapshot_cache persisted probe JSON if detail lacked it
        if hasattr(self.db, "load_market_snapshot"):
            try:
                snap_row = await self.db.load_market_snapshot(f"lb_probe:{event_id}")
                cs_obj = (snap_row or {}).get("payload_json") if isinstance(snap_row, dict) else None
                if isinstance(cs_obj, dict) and cs_obj:
                    upd_dt = _parse_iso_dt(cs_obj.get("updated_at_iso"))
                    upd_iso = upd_dt.astimezone(timezone.utc).isoformat() if upd_dt else None
                    elig = cs_obj.get("eligible_user_count")
                    ltotal = cs_obj.get("list_total")
                    v_dec = _parse_volume_decimal(cs_obj.get("total_volume_str"))
                    v_str = _fmt_plain_decimal(v_dec) if v_dec is not None else None
                    sig = (
                        upd_iso,
                        int(elig) if elig is not None else None,
                        int(ltotal) if ltotal is not None else None,
                        v_str,
                    )
                    self._last_probe_signal[event_id] = sig
                    return sig
            except Exception:  # noqa: BLE001
                pass

        # 3. Legacy fallback: leaderboard_after_1000
        persisted = extra.get("leaderboard_after_1000")
        if isinstance(persisted, dict) and persisted.get("source") != "admin_manual":
            upd_dt = _parse_iso_dt(persisted.get("binance_updated_at"))
            upd_iso = upd_dt.astimezone(timezone.utc).isoformat() if upd_dt else None
            elig = persisted.get("eligible_user_count")
            ltotal = persisted.get("list_total")
            ranked = persisted.get("ranked_total")
            p_vol_dec = _parse_volume_decimal(persisted.get("probe_total_volume"))
            p_vol_str = _fmt_plain_decimal(p_vol_dec) if p_vol_dec is not None else None
            if (
                upd_iso is not None
                or elig is not None
                or ltotal is not None
                or ranked is not None
                or p_vol_str is not None
            ):
                e_val = int(elig) if elig is not None else (int(ranked) if ranked is not None else None)
                l_val = int(ltotal) if ltotal is not None else (int(ranked) if ranked is not None else None)
                sig = (upd_iso, e_val, l_val, p_vol_str)
                self._last_probe_signal[event_id] = sig
                return sig
        return None

    @staticmethod
    def _signal_diff_fields(
        stored: tuple[str | None, int | None, int | None] | tuple[str | None, int | None, int | None, str | None] | None,
        incoming: LightProbeSignal,
    ) -> list[str]:
        if stored is None:
            return ["no_stored_probe"]
        diffs: list[str] = []
        s_upd = stored[0]
        s_elig = stored[1]
        s_tot = stored[2]
        s_vol = stored[3] if len(stored) >= 4 else None
        i_upd, i_elig, i_tot, i_vol = incoming.canonical_tuple()
        if s_upd != i_upd:
            diffs.append(f"updatedTime:{s_upd}->{i_upd}")
        s_count = s_elig if s_elig is not None else s_tot
        i_count = i_elig if i_elig is not None else i_tot
        if s_count != i_count:
            diffs.append(f"count:{s_count}->{i_count}")
        if s_tot is not None and i_tot is not None and s_tot != i_tot:
            diffs.append(f"list_total:{s_tot}->{i_tot}")
        if s_vol is not None and i_vol is not None:
            sd = _parse_volume_decimal(s_vol)
            id_ = _parse_volume_decimal(i_vol)
            if (sd is not None and id_ is not None and sd != id_) or (sd is None and s_vol != i_vol):
                diffs.append(f"total_vol:{s_vol}->{i_vol}")
        elif (s_vol is None) != (i_vol is None) and s_vol is not None:
            diffs.append(f"total_vol:{s_vol}->none")
        return diffs

    @staticmethod
    def _signals_equal(
        stored: tuple[str | None, int | None, int | None] | tuple[str | None, int | None, int | None, str | None],
        incoming: LightProbeSignal,
    ) -> bool:
        return len(LeaderboardChecker._signal_diff_fields(stored, incoming)) == 0

    def is_post_end_settled(
        self,
        event_id: str,
        event: dict[str, Any],
        detail: dict[str, Any] | None = None,
        *,
        now_utc: datetime | None = None,
    ) -> bool:
        """Return True ONLY when an ended Spot event is deleted/tombstoned or past the 20-day retention window."""
        st_str = str(event.get("status") or "").lower()
        if st_str == "deleted":
            return True
        if st_str != "ended":
            return False
        now_dt = now_utc or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        end_at = event.get("end_at")
        if isinstance(end_at, datetime):
            end_utc = (
                end_at.astimezone(timezone.utc)
                if end_at.tzinfo
                else end_at.replace(tzinfo=timezone.utc)
            )
            if now_dt > end_utc + timedelta(hours=self.post_end_window_hours):
                return True
        _ = (event_id, detail)
        return False

    async def _persist_post_end_settled(self, event_id: str) -> None:
        """Kept for retention/test compatibility; Section 9 keeps ended Spot events active for 20 days."""
        return None

    async def _record_post_end_probe_outcome(
        self, event_id: str, event: dict[str, Any], outcome: str
    ) -> None:
        """Track post-end probe statistics cleanly without cutting off probing before 20-day retention."""
        if str(event.get("status") or "").lower() != "ended":
            return
        ev_id = str(event_id)
        st = self._post_end_state.setdefault(
            ev_id,
            {"post_end_changed": False, "post_end_updates": 0, "unchanged_probes": 0},
        )
        if outcome == "updated":
            st["post_end_changed"] = True
            st["post_end_updates"] = int(st.get("post_end_updates") or 0) + 1
            st["unchanged_probes"] = 0
        elif outcome in ("unchanged", "signal_unchanged_hash"):
            st["unchanged_probes"] = int(st.get("unchanged_probes") or 0) + 1

    async def probe_event(
        self,
        event: dict[str, Any],
        *,
        detail: dict[str, Any] | None = None,
        now_mono: float | None = None,
        now_utc: datetime | None = None,
        is_startup_catchup: bool = False,
    ) -> str:
        """Execute ONE light probe (pageSize=10) for a running/settling Spot event with a verified Event ID.

        Detects changes on ANY of: updatedTime OR count OR total volume.
        On signal change, performs full fetch + snapshot + notification in the SAME cycle.
        Logs a structured INFO line on every probe (no secrets).
        """
        if event.get("event_type") != "spot_tournament":
            return "skipped_ineligible"
        if (
            event.get("status") not in ("running", "ended")
            or event.get("is_hidden")
            or event.get("needs_review")
        ):
            return "skipped_ineligible"

        ev_id = str(event.get("id") or "")
        if detail is None and hasattr(self.db, "get_event_detail") and ev_id:
            detail = await self.db.get_event_detail(ev_id, "en")

        if not is_verified_event_id(event, detail):
            return "skipped_missing_id"

        rid = extract_resource_id_from_event(event, detail)
        if rid is None:
            return "skipped_missing_id"

        now_m = time.monotonic() if now_mono is None else now_mono
        now_dt = now_utc or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        if self.is_post_end_settled(ev_id, event, detail, now_utc=now_dt):
            return "skipped_post_end_settled"
        paused_until = self._probe_paused_until_mono.get(ev_id, 0.0)
        paused_until_utc = self._probe_paused_until_utc.get(ev_id)
        if paused_until > now_m and (paused_until_utc is None or now_dt < paused_until_utc):
            logger.debug(
                "Skipping light probe for event_id=%s (paused for %.0fs after earlier error)",
                ev_id,
                paused_until - now_m,
            )
            return "skipped_paused"

        ev_label = (
            str((detail or {}).get("short_title") or ev_id).replace(" ", "_")[:32]
        )
        prev_meta = dict(self._probe_meta.get(ev_id) or {})
        probe_time = now_dt
        try:
            signal = await fetch_light_probe_signal(self.http, rid)
        except Exception as exc:  # noqa: BLE001
            consec = self._probe_consecutive_failures.get(ev_id, 0) + 1
            self._probe_consecutive_failures[ev_id] = consec
            pause_s, reason, _is_explicit = self._compute_error_pause(ev_id, exc)
            self._probe_last_error = reason
            self._probe_paused_until_mono[ev_id] = now_m + pause_s
            self._probe_paused_until_utc[ev_id] = now_dt + timedelta(seconds=pause_s)
            self._probe_pause_reason[ev_id] = reason
            self._probe_meta[ev_id] = {
                **prev_meta,
                "last_probe_at": now_dt.isoformat(),
                "last_probe_mono": now_m,
                "status": "paused_blocked",
                "pause_reason": reason,
                "pause_seconds": int(math.ceil(pause_s)),
                "consecutive_failures": consec,
                "last_error": str(exc)[:200],
            }
            pause_min = max(1, int(math.ceil(pause_s / 60.0)))
            logger.info(
                "leaderboard_probe event=%s rid=%d stamp_utc=none stamp_dhaka=none count=none changed=n action=paused_%dm consec=%d reason=%s",
                ev_label,
                rid,
                pause_min,
                consec,
                reason,
            )
            should_log_incident = (
                not self._probe_incident_logged.get(ev_id)
                or (consec % PROBE_REWARN_CONSECUTIVE_INTERVAL == 0)
            )
            if should_log_incident:
                self._probe_incident_logged[ev_id] = True
                logger.warning(
                    "Light probe failed for event_id=%s (rid=%d, consec=%d); retrying in %dm: %s",
                    ev_id,
                    rid,
                    consec,
                    pause_min,
                    exc,
                )
                if self.error_log is not None:
                    await self.error_log.log(
                        severity="WARNING",
                        component="leaderboard",
                        error_type=type(exc).__name__,
                        message=f"Light probe failed for resourceId={rid} (consec={consec}); retry in {pause_min}m: {exc}",
                        exc=exc,
                        event_id=ev_id or None,
                        bot_action=f"kept last good snapshot and scheduled retry in {pause_min} min",
                    )
            return "blocked_paused"

        # Probe succeeded -> clear incident flag, consecutive failures, and pause
        self._probe_incident_logged.pop(ev_id, None)
        self._probe_consecutive_failures.pop(ev_id, None)
        self._probe_paused_until_mono.pop(ev_id, None)
        self._probe_paused_until_utc.pop(ev_id, None)
        self._probe_pause_reason.pop(ev_id, None)
        if not self._probe_consecutive_failures:
            self._probe_last_error = None

        stamp_utc_s, stamp_dhaka_s = self._format_stamp_utc_dhaka(signal.updated_at)
        sig_count = (
            signal.eligible_user_count
            if signal.eligible_user_count is not None
            else signal.list_total
        )
        sig_vol_s = (
            _fmt_plain_decimal(signal.total_volume)
            if isinstance(signal.total_volume, Decimal)
            else "none"
        )

        stored = await self._get_stored_probe_signal(ev_id, detail)
        diff_fields = self._signal_diff_fields(stored, signal)
        stored_snap = (
            await self.db.get_latest_leaderboard(ev_id)
            if (not diff_fields and hasattr(self.db, "get_latest_leaderboard"))
            else None
        )
        if not diff_fields and (stored_snap is not None or not hasattr(self.db, "get_latest_leaderboard")):
            s_fetch_dt, s_sig_dt = self._extract_stored_snapshot_times(detail, stored_snap)
            if ev_id not in self._fetch_meta and s_fetch_dt is not None:
                self._fetch_meta[ev_id] = {
                    "last_fetch_at": s_fetch_dt.astimezone(timezone.utc).isoformat(),
                    "status": "stored_snapshot",
                    "message": "Restored from stored DB snapshot",
                }

            # Startup catch-up guard: if the latest stored snapshot was NEVER notified
            # (e.g. previous run saved snapshot before crash/deploy), notify immediately (deduped by hash)!
            catchup_notified = False
            if (
                is_startup_catchup
                and stored_snap is not None
                and stored_snap.get("snapshot_hash")
                and self.notifier is not None
                and hasattr(self.db, "has_notification_been_sent")
            ):
                snap_hash = str(stored_snap["snapshot_hash"])
                is_final_u = str(event.get("status") or "").lower() == "ended"
                notif_kind = "final_leaderboard" if is_final_u else "leaderboard"
                already_sent = await self.db.has_notification_been_sent(
                    ev_id, notif_kind, snap_hash
                )
                if not already_sent:
                    detected_time = datetime.now(timezone.utc) if now_utc is None else now_dt
                    after_meta = (
                        ((detail or {}).get("extra_json") or {}).get("leaderboard_after_1000")
                        or {}
                    )
                    a_cnt = after_meta.get("after_1000_count")
                    a_vol = _parse_volume_decimal(after_meta.get("after_1000_total_volume"))
                    a_r1001 = _parse_volume_decimal(after_meta.get("rank_1001_volume"))
                    r_tot = after_meta.get("ranked_total") or stored_snap.get("total_participants")
                    b_upd = _parse_iso_dt(after_meta.get("binance_updated_at")) or signal.updated_at
                    recv_at = (
                        _parse_iso_dt(after_meta.get("received_at"))
                        or _parse_iso_dt(stored_snap.get("fetched_at"))
                        or detected_time
                    )
                    try:
                        await self.notifier.notify_leaderboard_update(
                            event,
                            snap_hash,
                            stored_snap.get("top_10_json") or [],
                            binance_updated_at=b_upd,
                            received_at=recv_at,
                            after_1000_count=int(a_cnt) if a_cnt is not None else None,
                            after_1000_total_volume=a_vol,
                            rank_1001_volume=a_r1001,
                            ranked_total=int(r_tot) if r_tot is not None else None,
                            is_final=is_final_u,
                            now_utc=now_dt,
                        )
                        notify_time = datetime.now(timezone.utc) if now_utc is None else now_dt
                        catchup_notified = True
                        self._record_timing_metrics(
                            ev_id,
                            ev_label,
                            probe_time=probe_time,
                            binance_stamp=b_upd,
                            detected_time=detected_time,
                            notify_time=notify_time,
                        )
                    except Exception as cu_exc:  # noqa: BLE001
                        logger.warning(
                            "Startup catch-up notify failed for event_id=%s: %s",
                            ev_id,
                            cu_exc,
                        )

            meta_update: dict[str, Any] = {
                **prev_meta,
                "last_probe_at": now_dt.isoformat(),
                "last_probe_mono": now_m,
                "status": "catchup_notified" if catchup_notified else "unchanged",
                "binance_updated_at": (
                    signal.updated_at.astimezone(timezone.utc).isoformat()
                    if isinstance(signal.updated_at, datetime)
                    else prev_meta.get("binance_updated_at")
                ),
                "consecutive_failures": 0,
            }
            meta_update.pop("pause_reason", None)
            meta_update.pop("last_error", None)
            if not meta_update.get("last_signal_at") and s_sig_dt is not None:
                meta_update["last_signal_at"] = s_sig_dt.astimezone(timezone.utc).isoformat()
                meta_update["last_signal_restored"] = True
            self._probe_meta[ev_id] = meta_update
            logger.info(
                "leaderboard_probe event=%s rid=%d stamp_utc=%s stamp_dhaka=%s count=%s total_vol=%s changed=%s action=%s",
                ev_label,
                rid,
                stamp_utc_s,
                stamp_dhaka_s,
                sig_count,
                sig_vol_s,
                "y" if catchup_notified else "n",
                "startup_catchup_notified" if catchup_notified else "noop",
            )
            outcome = "updated" if catchup_notified else "unchanged"
            await self._record_post_end_probe_outcome(ev_id, event, outcome)
            return outcome

        # Signal changed (updatedTime OR count OR total volume, or initial fetch) ->
        # full fetch + snapshot + notification in the SAME cycle!
        detected_time = datetime.now(timezone.utc) if now_utc is None else now_dt
        self._probe_meta[ev_id] = {
            **prev_meta,
            "last_probe_at": now_dt.isoformat(),
            "last_probe_mono": now_m,
            "last_signal_at": detected_time.isoformat(),
            "last_signal_restored": False,
            "binance_updated_at": (
                signal.updated_at.astimezone(timezone.utc).isoformat()
                if isinstance(signal.updated_at, datetime)
                else prev_meta.get("binance_updated_at")
            ),
            "consecutive_failures": 0,
            "status": "signal_triggered",
        }
        self._probe_meta[ev_id].pop("pause_reason", None)
        self._probe_meta[ev_id].pop("last_error", None)
        if not diff_fields and stored_snap is None and hasattr(self.db, "get_latest_leaderboard"):
            diff_fields = ["no_prior_snapshot"]
        diff_reason = ",".join(diff_fields) if diff_fields else "-"
        try:
            self._last_notify_at.pop(ev_id, None)
            changed = await self.check_event(
                event, raise_on_error=True, detected_at=detected_time, persist_probe_state=False
            )
            latest_after = (
                await self.db.get_latest_leaderboard(ev_id)
                if hasattr(self.db, "get_latest_leaderboard")
                else None
            )
            latest_hash = str((latest_after or {}).get("snapshot_hash") or "") or None
            await self._persist_probe_state(
                ev_id,
                signal.canonical_tuple(),
                last_full_hash=latest_hash,
                last_full_fetch_at=detected_time,
                last_notified_hash=(latest_hash if changed else None),
            )

            self._probe_meta[ev_id]["status"] = "signal_updated" if changed else "signal_same_hash"
            outcome = "updated" if changed else "signal_unchanged_hash"
            notify_time = (
                (self._last_notify_at.get(ev_id) if now_utc is None else now_dt)
                if changed
                else None
            )
            metrics = self._record_timing_metrics(
                ev_id,
                ev_label,
                probe_time=probe_time,
                binance_stamp=signal.updated_at,
                detected_time=detected_time,
                notify_time=notify_time,
            )
            delay_log = (
                f"{metrics['stamp_to_notify_seconds']:.1f}s"
                if metrics.get("stamp_to_notify_seconds") is not None
                else (
                    f"{metrics['detect_to_notify_seconds']:.1f}s"
                    if metrics.get("detect_to_notify_seconds") is not None
                    else "-"
                )
            )
            logger.info(
                "leaderboard_probe event=%s rid=%d stamp_utc=%s stamp_dhaka=%s count=%s total_vol=%s changed=y action=%s delay=%s diff=%s",
                ev_label,
                rid,
                stamp_utc_s,
                stamp_dhaka_s,
                sig_count,
                sig_vol_s,
                "full_fetch_and_notified" if changed else "full_fetch_same_hash",
                delay_log,
                diff_reason,
            )
            await self._record_post_end_probe_outcome(ev_id, event, outcome)
            return outcome
        except Exception as exc:  # noqa: BLE001
            consec = self._probe_consecutive_failures.get(ev_id, 0) + 1
            self._probe_consecutive_failures[ev_id] = consec
            pause_s, reason, _is_explicit = self._compute_error_pause(ev_id, exc)
            self._probe_last_error = reason
            self._probe_paused_until_mono[ev_id] = now_m + pause_s
            self._probe_paused_until_utc[ev_id] = now_dt + timedelta(seconds=pause_s)
            self._probe_pause_reason[ev_id] = reason
            self._probe_meta[ev_id]["status"] = "paused_blocked"
            self._probe_meta[ev_id]["pause_reason"] = reason
            self._probe_meta[ev_id]["pause_seconds"] = int(math.ceil(pause_s))
            self._probe_meta[ev_id]["consecutive_failures"] = consec
            self._probe_meta[ev_id]["last_error"] = str(exc)[:200]
            self._probe_incident_logged[ev_id] = True
            pause_min = max(1, int(math.ceil(pause_s / 60.0)))
            logger.info(
                "leaderboard_probe event=%s rid=%d stamp_utc=%s stamp_dhaka=%s count=%s total_vol=%s changed=y action=fetch_failed_paused_%dm consec=%d reason=%s",
                ev_label,
                rid,
                stamp_utc_s,
                stamp_dhaka_s,
                sig_count,
                sig_vol_s,
                pause_min,
                consec,
                reason,
            )
            return "blocked_paused"

    def _record_timing_metrics(
        self,
        event_id: str,
        event_label: str,
        *,
        probe_time: datetime,
        binance_stamp: datetime | None,
        detected_time: datetime,
        notify_time: datetime | None,
    ) -> dict[str, Any]:
        """Record probe_time, binance_stamp, detected_time, notify_time & cycle delay seconds."""
        detect_to_notify_s: float | None = None
        stamp_to_notify_s: float | None = None
        if notify_time is not None:
            detect_to_notify_s = round(
                max(0.0, (notify_time - detected_time).total_seconds()), 2
            )
            if isinstance(binance_stamp, datetime):
                b_utc = (
                    binance_stamp.replace(tzinfo=timezone.utc)
                    if binance_stamp.tzinfo is None
                    else binance_stamp.astimezone(timezone.utc)
                )
                stamp_to_notify_s = round(
                    max(0.0, (notify_time - b_utc).total_seconds()), 2
                )
        entry = {
            "event_id": str(event_id),
            "event_label": event_label,
            "probe_time": probe_time.astimezone(timezone.utc).isoformat(),
            "binance_stamp": (
                binance_stamp.astimezone(timezone.utc).isoformat()
                if isinstance(binance_stamp, datetime)
                else None
            ),
            "detected_time": detected_time.astimezone(timezone.utc).isoformat(),
            "notify_time": (
                notify_time.astimezone(timezone.utc).isoformat()
                if isinstance(notify_time, datetime)
                else None
            ),
            "detect_to_notify_seconds": detect_to_notify_s,
            "stamp_to_notify_seconds": stamp_to_notify_s,
        }
        self._timing_metrics[str(event_id)] = entry
        if notify_time is not None:
            self._last_delay_metrics = dict(entry)
        return entry

    async def refresh_active_token_prices(
        self,
        *,
        now_utc: datetime | None = None,
        timeout_seconds: float = 10.0,
        prefetched_active_rows: list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]] | None = None,
    ) -> None:
        """Refresh USDT prices for active Spot / Alpha Trading / Alpha Points tokens independently."""
        if self.price_service is None:
            return
        cycle_now = now_utc or datetime.now(timezone.utc)
        reward_tokens: list[str] = []
        alpha_points_unlisted: list[str] = []

        rows_source = prefetched_active_rows
        if rows_source is None and hasattr(self.db, "list_published_non_ended_events_with_both_details"):
            try:
                rows_source = await self.db.list_published_non_ended_events_with_both_details()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Price refresh batch active-event load failed: %s", type(exc).__name__)
                rows_source = None

        if rows_source is not None:
            for ev, det_en, _ in rows_source:
                etype = str(ev.get("event_type") or "")
                if etype == "spot_tournament":
                    _, prop_tok, _ = extract_proportional_tier(det_en, ev)
                    tok = prop_tok or ev.get("prize_token")
                    if tok and str(tok) not in reward_tokens:
                        reward_tokens.append(str(tok))
                elif etype == "alpha_trading":
                    a_tok = ev.get("prize_token")
                    if a_tok and str(a_tok) not in reward_tokens:
                        reward_tokens.append(str(a_tok))
                elif etype == "alpha_points":
                    ap_tok = ev.get("prize_token")
                    if ap_tok:
                        tok_s = str(ap_tok)
                        if tok_s not in reward_tokens:
                            reward_tokens.append(tok_s)
                        if self.price_service.get_cached_quote(tok_s, now_utc=cycle_now) is None:
                            alpha_points_unlisted.append(tok_s)
        elif hasattr(self.db, "list_active_events_by_type"):
            try:
                for ev in await self.db.list_active_events_by_type("spot_tournament"):
                    det = (
                        await self.db.get_event_detail(str(ev["id"]), "en")
                        if hasattr(self.db, "get_event_detail")
                        else None
                    )
                    _, prop_tok, _ = extract_proportional_tier(det, ev)
                    tok = prop_tok or ev.get("prize_token")
                    if tok and str(tok) not in reward_tokens:
                        reward_tokens.append(str(tok))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Price refresh spot lookup failed: %s", type(exc).__name__)
            try:
                for a_ev in await self.db.list_active_events_by_type("alpha_trading"):
                    a_tok = a_ev.get("prize_token")
                    if a_tok and str(a_tok) not in reward_tokens:
                        reward_tokens.append(str(a_tok))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Price refresh alpha_trading lookup failed: %s", type(exc).__name__)
            try:
                for ap_ev in await self.db.list_active_events_by_type("alpha_points"):
                    ap_tok = ap_ev.get("prize_token")
                    if ap_tok:
                        tok_s = str(ap_tok)
                        if tok_s not in reward_tokens:
                            reward_tokens.append(tok_s)
                        if self.price_service.get_cached_quote(tok_s, now_utc=cycle_now) is None:
                            alpha_points_unlisted.append(tok_s)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Price refresh alpha_points lookup failed: %s", type(exc).__name__)

        if not reward_tokens:
            return
        try:
            await asyncio.wait_for(
                self.price_service.refresh_tokens(
                    reward_tokens,
                    recheck_unlisted=alpha_points_unlisted or False,
                    now_utc=now_utc,
                ),
                timeout=timeout_seconds,
            )
        except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
            logger.debug("Token price refresh skipped/timed out: %s", exc)

    async def run_probe_cycle(
        self,
        *,
        stagger: bool = True,
        now_utc: datetime | None = None,
        is_startup_catchup: bool = False,
    ) -> dict[str, Any]:
        """Run one independent 5-minute light-probe cycle across running/settling Spot events.

        Price refresh runs concurrently with a tiny cap and NEVER delays or blocks probing.
        """
        cycle_now = now_utc or datetime.now(timezone.utc)
        self._last_cycle_started_mono = time.monotonic()
        self._last_cycle_started_utc = cycle_now
        summary: dict[str, Any] = {
            "last_cycle_at": cycle_now.isoformat(),
            "last_result": "no_events",
            "last_error": None,
            "latest_binance_updated_at": None,
            "probed": 0,
            "signals": 0,
            "updated": 0,
            "paused": 0,
            "missing_id_count": 0,
            "errors": 0,
            "offsets": {},
        }
        seen_ids: set[str] = set()
        try:
            # Batch-load ALL active events + EN details in 1 query (shared with price refresh!)
            prefetched_active_rows: list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]] | None = None
            detail_by_id: dict[str, dict[str, Any] | None] = {}
            if hasattr(self.db, "list_published_non_ended_events_with_both_details"):
                try:
                    prefetched_active_rows = await self.db.list_published_non_ended_events_with_both_details()
                except Exception as batch_exc:  # noqa: BLE001
                    logger.warning("Probe cycle batch load failed, falling back: %s", type(batch_exc).__name__)
                    prefetched_active_rows = None

            if prefetched_active_rows is not None:
                running: list[dict[str, Any]] = []
                for ev, det_en, _ in prefetched_active_rows:
                    ev_id = str(ev["id"])
                    detail_by_id[ev_id] = det_en
                    if ev.get("event_type") == "spot_tournament" and ev.get("status") == "running":
                        running.append(ev)
            else:
                events = await self.db.list_active_events_by_type("spot_tournament")
                running = [ev for ev in events if ev.get("status") == "running"]

            # Bounded post-end probing: also include recently-ended Spot events still settling
            recently_ended: list[dict[str, Any]] = []
            if hasattr(self.db, "list_recently_ended_spot_events"):
                try:
                    recently_ended = await self.db.list_recently_ended_spot_events(
                        within_hours=self.post_end_window_hours, now_utc=cycle_now
                    )
                except Exception as ended_exc:  # noqa: BLE001
                    logger.warning("Failed listing recently ended Spot events: %s", type(ended_exc).__name__)
                    recently_ended = []

            probeable: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
            for ev in running + recently_ended:
                ev_id = str(ev["id"])
                if ev_id in seen_ids:
                    continue
                seen_ids.add(ev_id)
                if ev_id in detail_by_id:
                    det = detail_by_id[ev_id]
                else:
                    det = (
                        await self.db.get_event_detail(ev_id, "en")
                        if hasattr(self.db, "get_event_detail")
                        else None
                    )
                if self.is_post_end_settled(ev_id, ev, det, now_utc=cycle_now):
                    continue
                if not is_verified_event_id(ev, det):
                    if ev.get("status") == "running":
                        summary["missing_id_count"] += 1
                    continue
                probeable.append((ev, det))

            try:
                from bot.perf import record_job_items

                record_job_items(len(probeable))
            except Exception:
                pass

            # Fire price refresh concurrently so price-source 418/403/429 backoff or
            # slow external APIs NEVER delay probe start or reschedule.
            price_task: asyncio.Task[None] | None = None
            if self.price_service is not None:
                price_task = asyncio.create_task(
                    self.refresh_active_token_prices(
                        now_utc=now_utc,
                        timeout_seconds=2.0,
                        prefetched_active_rows=prefetched_active_rows,
                    )
                )
                self._bg_price_tasks.add(price_task)

                def _cleanup_price_task(t_done: asyncio.Task[Any]) -> None:
                    self._bg_price_tasks.discard(t_done)
                    if not t_done.cancelled() and t_done.exception() is not None:
                        logger.debug("Background price task ended with %s", type(t_done.exception()).__name__)

                price_task.add_done_callback(_cleanup_price_task)

            offsets = (
                assign_staggered_probe_offsets(
                    [str(ev["id"]) for ev, _ in probeable],
                    max_offset=self.stagger_max_seconds,
                )
                if stagger and len(probeable) > 1
                else {str(ev["id"]): 0 for ev, _ in probeable}
            )
            self._last_probe_offsets = dict(offsets)
            summary["offsets"] = dict(offsets)

            async def _run_one(ev: dict[str, Any], det: dict[str, Any] | None) -> str:
                delay = offsets.get(str(ev["id"]), 0)
                if delay > 0:
                    await self._sleep(float(delay))
                return await self.probe_event(
                    ev,
                    detail=det,
                    now_utc=now_utc,
                    is_startup_catchup=is_startup_catchup,
                )

            results = await asyncio.gather(
                *(_run_one(ev, det) for ev, det in probeable),
                return_exceptions=True,
            )
            if price_task is not None and not price_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(price_task), timeout=0.5)
                except (asyncio.TimeoutError, Exception):
                    pass

            for res in results:
                if isinstance(res, Exception):
                    summary["errors"] += 1
                    logger.warning("Isolated probe task raised: %s: %s", type(res).__name__, res)
                elif res == "unchanged":
                    summary["probed"] += 1
                elif res == "updated":
                    summary["probed"] += 1
                    summary["signals"] += 1
                    summary["updated"] += 1
                elif res == "signal_unchanged_hash":
                    summary["probed"] += 1
                    summary["signals"] += 1
                elif res == "skipped_paused":
                    summary["paused"] += 1
                elif res == "blocked_paused":
                    summary["errors"] += 1

            if summary["errors"] > 0 and summary["probed"] == 0:
                summary["last_result"] = "error"
                summary["last_error"] = self._probe_last_error
            elif summary["updated"] > 0:
                summary["last_result"] = "updated"
                summary["last_error"] = self._probe_last_error if summary["errors"] > 0 else None
            elif summary["probed"] > 0:
                summary["last_result"] = "unchanged"
                summary["last_error"] = self._probe_last_error if summary["errors"] > 0 else None
            elif summary["paused"] > 0:
                summary["last_result"] = "paused"
                summary["last_error"] = (
                    next(iter(self._probe_pause_reason.values()), None) or self._probe_last_error
                )
            else:
                summary["last_result"] = "no_events"

            freshest_b_dt: datetime | None = None
            for ev, _ in probeable:
                b_iso = (self._probe_meta.get(str(ev["id"])) or {}).get("binance_updated_at")
                b_dt = _parse_iso_dt(b_iso)
                if b_dt is not None and (freshest_b_dt is None or b_dt > freshest_b_dt):
                    freshest_b_dt = b_dt
            if freshest_b_dt is not None:
                summary["latest_binance_updated_at"] = freshest_b_dt.astimezone(timezone.utc).isoformat()

            attempted = summary["probed"] + summary["errors"]
            if attempted > 0 and summary["errors"] == attempted:
                await self.db.record_checker_run(
                    "leaderboard", False, "all leaderboard light probes failed"
                )
            else:
                await self.db.record_checker_run("leaderboard", True)
            self._prune_event_state(active_ids=seen_ids)
        except Exception as exc:  # noqa: BLE001
            summary["errors"] += 1
            summary["last_result"] = "error"
            summary["last_error"] = self._extract_pause_reason(exc)
            logger.exception("Leaderboard light probe cycle failed: %s", exc)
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
        if self._last_delay_metrics:
            summary["last_delay"] = dict(self._last_delay_metrics)
        self._last_cycle_summary = dict(summary)
        return summary

    async def run_startup_catchup_probe(self) -> dict[str, Any]:
        """Immediate catch-up probe on worker startup: compares stored signal and notifies changed/un-notified snapshots."""
        logger.info("Running immediate startup catch-up leaderboard light probe")
        return await self.run_probe_cycle(stagger=False, is_startup_catchup=True)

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
