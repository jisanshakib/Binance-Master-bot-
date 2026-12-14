"""Binance Web3 Booster Campaign live data engine (official public JSON APIs, no scraping).

Live-verified read-only 2026-12-14 against web3.binance.com (HTTP 200, no login):
  1. List projects:
       GET https://web3.binance.com/bapi/defi/v1/friendly/wallet-direct/exclusive-booster
       -> data.currentTime, data.campaignsByProject[] (projectId, projectName, projectIsActive,
          totalJoinCount, totalRewardsAmount)
  2. Project overview (sections):
       GET https://web3.binance.com/bapi/defi/v1/friendly/wallet-direct/exclusive-booster?projectId=<id>
       -> data.campaignsByProject[0].campaignsBySection.EXCLUSIVE_BOOSTER[]
          (opCampaignIdStr, nameKey, rewardsKey, startTime, endTime, status, joinCount,
           alphaPointsThreshold, alphaPointsDeduction, webUrl)
  3. Campaign detail (sectors, tasks, per-task joinCount, sector rewards & verifiedUsers):
       GET https://web3.binance.com/bapi/defi/v1/friendly/wallet-direct/airdrop/details?airdropId=<id>
       -> data.airdrop (id, airdropName, startTime, endTime, totalRewardsDescription, joinCount,
          alphaPointsThreshold, alphaPointsDeduction, rewardExpireTime, airdropRulesHighlight,
          dappList[].joinCount, dappList[].rewards[].{totalReward, tokenName, numberOfRewards,
          verifiedUsers, type, rewardPerUnit}, dappList[].taskList[].{id, title, type, joinCount})
"""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.checkers.http_client import FetchError, OfficialBinanceClient
from bot.services.events import (
    EventCandidate,
    EventService,
    compute_status_from_dates,
    get_shared_event_detail_lock,
    is_event_already_ended,
    is_past_retention_window,
    parse_money_amount_and_token,
)

logger = logging.getLogger(__name__)

BOOSTER_LIST_URL = (
    "https://web3.binance.com/bapi/defi/v1/friendly/wallet-direct/exclusive-booster"
)
BOOSTER_DETAIL_URL = (
    "https://web3.binance.com/bapi/defi/v1/friendly/wallet-direct/airdrop/details"
)

DEFAULT_BOOSTER_POLL_SECONDS = 300  # polite ~5 min polling per running campaign
BOOSTER_BACKOFF_STEPS: tuple[float, ...] = (300.0, 600.0, 1200.0, 1800.0)
MAX_CHANGE_INTERVAL_SAMPLES = 50

_SLOTS_IN_TEXT_RE = re.compile(
    r"(?:(?:first|top|max(?:imum)?|total|capped\s+at|limited\s+to)\s+([0-9][0-9,]{2,})\s*(?:slots?|users?|participants?|winners?|spots?)"
    r"|([0-9][0-9,]{2,})\s*(?:total\s+)?(?:slots?|spots?)\b)",
    re.IGNORECASE,
)


def _ms_to_utc(ms: Any) -> datetime | None:
    if ms is None or isinstance(ms, bool):
        return None
    try:
        val = float(ms)
        if val <= 0:
            return None
        if val > 1e12:
            val /= 1000.0
        return datetime.fromtimestamp(val, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _to_non_neg_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        if isinstance(val, str):
            s = val.strip().replace(",", "")
            if not s:
                return None
            n = int(Decimal(s))
        else:
            n = int(val)
        return n if n >= 0 else None
    except (TypeError, ValueError, InvalidOperation):
        return None


def _clean_alpha_pts(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val).strip())
        if not d.is_finite() or d <= 0:
            return None
        return int(d)
    except (InvalidOperation, ValueError):
        return None


def extract_total_slots_from_text(text: str | None) -> int | None:
    """Extract explicit campaign-wide slot cap from official announcement/rules (never invents)."""
    if not text:
        return None
    m = _SLOTS_IN_TEXT_RE.search(text)
    if not m:
        return None
    raw = m.group(1) or m.group(2)
    return _to_non_neg_int(raw)


def compute_booster_remaining_slots(
    total_slots: int | None, joined_count: int | None
) -> int | None:
    """Compute remaining slots strictly as max(0, total_slots - joined_count) when both are known."""
    if total_slots is None or total_slots <= 0 or joined_count is None or joined_count < 0:
        return None
    return max(0, int(total_slots) - int(joined_count))


def extract_eligible_count_from_obj(obj: dict[str, Any] | None) -> int | None:
    """Extract explicit verified-eligible / completed-all-tasks count if present (never invents)."""
    if not isinstance(obj, dict):
        return None
    for key in (
        "eligibleCount",
        "completedAllTasksCount",
        "allTasksCompletedCount",
        "qualifiedCount",
        "verifiedUsers",
        "verifiedUserCount",
    ):
        val = _to_non_neg_int(obj.get(key))
        if val is not None:
            return val
    return None


def parse_booster_detail_payload(
    detail_payload: dict[str, Any],
    *,
    project_meta: dict[str, Any] | None = None,
    campaign_meta: dict[str, Any] | None = None,
    fetched_at: datetime | None = None,
) -> EventCandidate | None:
    """Parse official Binance Booster detail JSON into a validated EventCandidate.

    - Preserves grouped sectors (`dappList`) and tasks (`taskList`).
    - Records verified eligible count ONLY when explicitly provided (e.g. `verifiedUsers` /
      `eligibleCount` / `completedAllTasksCount`); never invents or conflates `joinCount`.
    - Records `total_slots` / `remaining_slots` ONLY when explicit slot cap exists.
    """
    data = detail_payload.get("data") if isinstance(detail_payload, dict) else None
    airdrop = data.get("airdrop") if isinstance(data, dict) else None
    if not isinstance(airdrop, dict):
        return None

    airdrop_id = str(airdrop.get("id") or (campaign_meta or {}).get("opCampaignIdStr") or "").strip()
    if not airdrop_id:
        return None

    project_id = airdrop.get("projectId") or (project_meta or {}).get("projectId")
    project_name = str(
        (project_meta or {}).get("projectName") or airdrop.get("airdropName") or ""
    ).strip()
    title = str(
        airdrop.get("airdropName")
        or (campaign_meta or {}).get("nameKey")
        or project_name
    ).strip()
    if not title:
        return None

    # Never mix pure Pre-TGE campaigns into Booster
    t_low = title.lower()
    if "pre-tge" in t_low and "booster" not in t_low:
        return None

    start_at = _ms_to_utc(airdrop.get("startTime")) or _ms_to_utc((campaign_meta or {}).get("startTime"))
    end_at = _ms_to_utc(airdrop.get("endTime")) or _ms_to_utc((campaign_meta or {}).get("endTime"))
    data_at = (
        _ms_to_utc((data or {}).get("currentTime"))
        or _ms_to_utc((project_meta or {}).get("currentTime"))
        or fetched_at
        or datetime.now(timezone.utc)
    )

    prize_text = str(
        airdrop.get("totalRewardsDescription")
        or (campaign_meta or {}).get("rewardsKey")
        or (project_meta or {}).get("totalRewardsAmount")
        or ""
    ).strip()
    prize_amt, prize_tok = parse_money_amount_and_token(prize_text)

    joined_count = _to_non_neg_int(airdrop.get("joinCount"))
    if joined_count is None:
        joined_count = _to_non_neg_int((campaign_meta or {}).get("joinCount"))

    # Campaign-level explicit eligible count (if Binance adds it on a live campaign)
    campaign_eligible = extract_eligible_count_from_obj(airdrop) or extract_eligible_count_from_obj(
        campaign_meta
    )

    # Campaign-level explicit total slots (ONLY from explicit field or rules text, never guessed)
    total_slots = (
        _to_non_neg_int(airdrop.get("totalSlots"))
        or _to_non_neg_int(airdrop.get("maxParticipants"))
        or _to_non_neg_int((campaign_meta or {}).get("totalSlots"))
        or extract_total_slots_from_text(str(airdrop.get("airdropRulesHighlight") or ""))
    )

    alpha_threshold = (
        _clean_alpha_pts(airdrop.get("alphaPointsThreshold"))
        or _clean_alpha_pts((campaign_meta or {}).get("alphaPointsThreshold"))
    )
    alpha_cost = (
        _clean_alpha_pts(airdrop.get("alphaPointsDeduction"))
        or _clean_alpha_pts((campaign_meta or {}).get("alphaPointsDeduction"))
    )

    claim_deadline_dt = _ms_to_utc(airdrop.get("rewardExpireTime"))
    unlock_dt = _ms_to_utc((campaign_meta or {}).get("rewardsDistributionTime"))
    vesting_desc = str((campaign_meta or {}).get("rewardsDistributionDescription") or "").strip() or None

    # Parse grouped sectors (dappList) and tasks (taskList)
    sectors: list[dict[str, Any]] = []
    flat_quests: list[dict[str, Any]] = []
    raw_dapps = airdrop.get("dappList") or []
    if isinstance(raw_dapps, list):
        for s_idx, dapp in enumerate(raw_dapps, start=1):
            if not isinstance(dapp, dict):
                continue
            s_name = str(dapp.get("dappName") or f"Sector {s_idx}").strip()
            s_joined = _to_non_neg_int(dapp.get("joinCount"))
            s_eligible = extract_eligible_count_from_obj(dapp)
            s_rewards_list = dapp.get("rewards") if isinstance(dapp.get("rewards"), list) else []
            s_reward_text: str | None = None
            s_reward_type: str | None = None
            s_winner_slots: int | None = None
            if s_rewards_list and isinstance(s_rewards_list[0], dict):
                r0 = s_rewards_list[0]
                if s_eligible is None:
                    s_eligible = extract_eligible_count_from_obj(r0)
                s_reward_type = str(r0.get("type") or "").strip() or None
                s_winner_slots = _to_non_neg_int(r0.get("numberOfRewards"))
                tot_r = str(r0.get("totalReward") or "").strip()
                tok_r = str(r0.get("tokenName") or prize_tok or "").strip()
                if tot_r and tok_r:
                    try:
                        d_tot = Decimal(tot_r)
                        fmt_tot = f"{int(d_tot):,}" if d_tot == d_tot.to_integral_value() else tot_r
                    except InvalidOperation:
                        fmt_tot = tot_r
                    s_reward_text = f"{fmt_tot} {tok_r}"

            s_tasks: list[dict[str, Any]] = []
            for tk in dapp.get("taskList") or []:
                if not isinstance(tk, dict):
                    continue
                t_title = str(tk.get("title") or tk.get("description") or "").strip()
                if not t_title:
                    continue
                t_pts = (
                    _to_non_neg_int(tk.get("points"))
                    or _to_non_neg_int(tk.get("score"))
                    or _to_non_neg_int(tk.get("rewardPoints"))
                )
                t_joined = _to_non_neg_int(tk.get("joinCount"))
                t_type = str(tk.get("type") or "").strip() or "TASK"
                s_tasks.append(
                    {
                        "id": tk.get("id"),
                        "title": t_title,
                        "type": t_type,
                        "points": t_pts,
                        "joined_count": t_joined,
                    }
                )
                flat_quests.append(
                    {
                        "action": t_title,
                        "verification": f"Binance Wallet ({t_type})",
                        "points": t_pts,
                    }
                )
            sectors.append(
                {
                    "id": dapp.get("id"),
                    "name": s_name,
                    "priority": int(dapp.get("dappPriority") or s_idx),
                    "joined_count": s_joined,
                    "eligible_count": s_eligible,
                    "reward_text": s_reward_text,
                    "reward_type": s_reward_type,
                    "winner_slots": s_winner_slots,
                    "tasks": s_tasks,
                }
            )

    # Only lift a single sector's verifiedUsers to campaign-level eligible_count when there is 1 sector
    # (multi-sector campaigns may have overlapping wallets, so each sector shows its own verified eligible count).
    if campaign_eligible is None and len(sectors) == 1 and sectors[0].get("eligible_count") is not None:
        campaign_eligible = sectors[0]["eligible_count"]

    remaining_slots = compute_booster_remaining_slots(total_slots, joined_count)

    # Build official Binance Web3 URL
    official_url = ""
    raw_web_url = str((campaign_meta or {}).get("webUrl") or "").strip()
    if raw_web_url.startswith("https://"):
        official_url = raw_web_url
    elif project_id is not None:
        official_url = f"https://web3.binance.com/en/booster/{project_id}/{airdrop_id}"
    else:
        official_url = f"https://www.binance.com/en/web3-campaign/airdrop/{airdrop_id}"

    alpha_str: str | None = None
    if alpha_threshold is not None and alpha_cost is not None:
        alpha_str = f"{alpha_threshold}+ Alpha Points (cost {alpha_cost})"
    elif alpha_threshold is not None:
        alpha_str = f"{alpha_threshold}+ Alpha Points"

    extra_en: dict[str, Any] = {
        "project": project_name or title,
        "token": prize_tok,
        "airdrop_id": airdrop_id,
        "project_id": int(project_id) if project_id is not None else None,
        "stages": f"{len(sectors)} sector(s)" if sectors else None,
        "alpha_threshold": alpha_str,
        "alpha_points_threshold": alpha_threshold,
        "alpha_points_cost": alpha_cost,
        "joined_count": joined_count,
        "eligible_count": campaign_eligible,
        "total_slots": total_slots,
        "remaining_slots": remaining_slots,
        "booster_data_at": data_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "booster_stale": False,
        "booster_sectors": sectors,
        "quests": flat_quests,
        "vesting": vesting_desc,
        "unlock_date": unlock_dt.strftime("%Y-%m-%d %H:%M UTC") if unlock_dt else None,
        "claim_deadline_at": (
            claim_deadline_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if claim_deadline_dt
            else None
        ),
        "dates_missing": start_at is None or end_at is None,
    }

    return EventCandidate(
        source="binance_web3_booster",
        source_event_id=airdrop_id,
        event_type="booster",
        start_at=start_at,
        end_at=end_at,
        prize_pool_text=prize_text,
        prize_pool_amount=prize_amt,
        prize_token=prize_tok,
        official_url=official_url,
        detail_en={
            "title": title,
            "short_title": title[:28].strip(),
            "how_to_join": (
                "1. Open Binance Wallet > Discover > Booster.\n"
                "2. Complete each sector's tasks and verify inside Binance Wallet.\n"
                "3. Claim rewards once unlock/distribution opens."
            ),
            "reward_text": prize_text,
            "rank_table_json": [],
            "extra_json": extra_en,
        },
    )


class BoosterChecker:
    """Polls official Binance Web3 Booster JSON APIs politely (~5 min) with backoff, stale guard,
    update-frequency telemetry, and slot-low / slots-full alerts.
    """

    def __init__(
        self,
        http_client: OfficialBinanceClient | None,
        event_service: EventService,
        db: Any,
        notifier: Any | None = None,
        cache: Any | None = None,
        error_log: Any | None = None,
        *,
        poll_interval_seconds: int = DEFAULT_BOOSTER_POLL_SECONDS,
    ) -> None:
        self.http = http_client
        self.events = event_service
        self.db = db
        self.notifier = notifier
        self.cache = cache
        self.error_log = error_log
        self.poll_interval_seconds = max(60, int(poll_interval_seconds))
        self.last_source_status: dict[str, dict[str, Any]] = {}
        self._consecutive_errors: int = 0
        self._backoff_until_mono: float = 0.0
        self._failed_checks: int = 0
        self._last_error: str | None = None
        self._change_intervals: deque[float] = deque(maxlen=MAX_CHANGE_INTERVAL_SAMPLES)
        self._last_change_at: dict[str, datetime] = {}

    def _activate_backoff(self, err_msg: str) -> None:
        self._consecutive_errors += 1
        self._failed_checks += 1
        self._last_error = err_msg[:180]
        idx = min(self._consecutive_errors - 1, len(BOOSTER_BACKOFF_STEPS) - 1)
        delay = BOOSTER_BACKOFF_STEPS[idx]
        self._backoff_until_mono = time.monotonic() + delay
        self.last_source_status["web3_booster"] = {
            "ok": False,
            "status": "failed",
            "error": self._last_error,
            "failed_checks": self._failed_checks,
        }

    def _reset_backoff(self) -> None:
        self._consecutive_errors = 0
        self._backoff_until_mono = 0.0
        self.last_source_status["web3_booster"] = {
            "ok": True,
            "status": "ok",
            "error": None,
            "failed_checks": self._failed_checks,
        }

    def get_stats(self) -> dict[str, Any]:
        """Expose live Booster polling & observed update-frequency telemetry for Admin Stats."""
        samples = list(self._change_intervals)
        return {
            "sample_count": len(samples),
            "avg_interval_seconds": round(sum(samples) / len(samples), 1) if samples else None,
            "min_interval_seconds": round(min(samples), 1) if samples else None,
            "max_interval_seconds": round(max(samples), 1) if samples else None,
            "failed_checks": self._failed_checks,
            "consecutive_errors": self._consecutive_errors,
            "backoff_active": time.monotonic() < self._backoff_until_mono,
            "last_error": self._last_error,
        }

    async def discover_candidates(
        self,
        *,
        bypass_cache: bool = False,
        now_utc: datetime | None = None,
    ) -> list[EventCandidate]:
        """Discover active/recent Booster campaigns strictly from EXCLUSIVE_BOOSTER section."""
        if self.http is None:
            return []
        now_dt = now_utc or datetime.now(timezone.utc)
        try:
            list_payload = await self.http.get_json(
                BOOSTER_LIST_URL, bypass_cache=bypass_cache, raise_on_error=True
            )
        except Exception as exc:  # noqa: BLE001
            self._activate_backoff(str(exc))
            raise

        data = list_payload.get("data") if isinstance(list_payload, dict) else None
        projects = data.get("campaignsByProject") if isinstance(data, dict) else []
        if not isinstance(projects, list):
            self._reset_backoff()
            return []

        candidates: list[EventCandidate] = []
        # Inspect active projects first (plus up to 5 most recent projects to catch newly launched/recent ones)
        ordered = sorted(
            [p for p in projects if isinstance(p, dict) and p.get("projectId") is not None],
            key=lambda p: (0 if p.get("projectIsActive") else 1, -(int(p.get("newestStartTime") or 0))),
        )
        targets = [p for p in ordered if p.get("projectIsActive")] or ordered[:5]

        for proj in targets:
            pid = proj.get("projectId")
            try:
                proj_payload = await self.http.get_json(
                    BOOSTER_LIST_URL,
                    params={"projectId": pid},
                    bypass_cache=bypass_cache,
                    raise_on_error=True,
                )
            except Exception as exc:  # noqa: BLE001
                self._activate_backoff(f"projectId={pid}: {exc}")
                logger.warning("Booster project fetch failed (projectId=%s): %s", pid, exc)
                continue

            p_list = ((proj_payload or {}).get("data") or {}).get("campaignsByProject") or []
            p_obj = p_list[0] if p_list and isinstance(p_list[0], dict) else proj
            sections = p_obj.get("campaignsBySection") or {}
            # Strictly EXCLUSIVE_BOOSTER only (never mix Pre-TGE!)
            booster_items = sections.get("EXCLUSIVE_BOOSTER") or []
            for camp in booster_items:
                if not isinstance(camp, dict):
                    continue
                end_dt = _ms_to_utc(camp.get("endTime"))
                if end_dt is not None and is_past_retention_window(end_dt, now_utc=now_dt):
                    continue
                aid = str(camp.get("opCampaignIdStr") or camp.get("opCampaignId") or "").strip()
                if not aid:
                    continue
                if end_dt is not None and is_event_already_ended(end_dt, now_utc=now_dt):
                    existing_ev = (
                        await self.db.get_event_by_source("binance_web3_booster", aid)
                        if (self.db is not None and hasattr(self.db, "get_event_by_source"))
                        else None
                    )
                    if existing_ev is None:
                        if self.db is not None and hasattr(self.db, "record_ended_first_seen"):
                            await self.db.record_ended_first_seen(
                                "binance_web3_booster", aid, end_dt, now_utc=now_dt
                            )
                        continue
                elif end_dt is not None and self.db is not None and hasattr(self.db, "clear_ended_first_seen"):
                    await self.db.clear_ended_first_seen("binance_web3_booster", aid)
                if (
                    self.db is not None
                    and hasattr(self.db, "is_event_tombstoned")
                    and await self.db.is_event_tombstoned("binance_web3_booster", aid)
                ):
                    continue
                try:
                    detail_payload = await self.http.get_json(
                        BOOSTER_DETAIL_URL,
                        params={"airdropId": aid},
                        bypass_cache=bypass_cache,
                        raise_on_error=True,
                    )
                    cand = parse_booster_detail_payload(
                        detail_payload or {},
                        project_meta=p_obj,
                        campaign_meta=camp,
                        fetched_at=now_dt,
                    )
                    if cand is not None:
                        if is_event_already_ended(cand.end_at, now_utc=now_dt):
                            existing_ev = (
                                await self.db.get_event_by_source("binance_web3_booster", aid)
                                if (self.db is not None and hasattr(self.db, "get_event_by_source"))
                                else None
                            )
                            if existing_ev is None:
                                if cand.end_at is not None and self.db is not None and hasattr(self.db, "record_ended_first_seen"):
                                    await self.db.record_ended_first_seen(
                                        "binance_web3_booster", aid, cand.end_at, official_url=cand.official_url, now_utc=now_dt
                                    )
                                continue
                        elif cand.end_at is not None and self.db is not None and hasattr(self.db, "clear_ended_first_seen"):
                            await self.db.clear_ended_first_seen("binance_web3_booster", aid)
                        candidates.append(cand)
                except Exception as exc:  # noqa: BLE001
                    self._activate_backoff(f"airdropId={aid}: {exc}")
                    logger.warning("Booster detail fetch failed (airdropId=%s): %s", aid, exc)

        if not self._consecutive_errors:
            self._reset_backoff()
        return candidates

    async def _mark_event_stale(self, event: dict[str, Any]) -> None:
        event_id = str(event["id"])
        async with get_shared_event_detail_lock(event_id):
            for lang in ("en", "bn"):
                det = await self.db.get_event_detail(event_id, lang)
                if det is None:
                    continue
                upd = dict(det)
                ex = dict(det.get("extra_json") or {})
                if ex.get("booster_stale") is True:
                    continue
                ex["booster_stale"] = True
                upd["extra_json"] = ex
                await self.db.upsert_event_detail(event_id, lang, upd)
        if self.cache is not None:
            self.cache.invalidate_event(event_id, event.get("subcategory_id"))

    async def process_live_detail_update(
        self,
        event: dict[str, Any],
        detail_payload: dict[str, Any],
        *,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Apply one live Booster detail response with monotonic decrease guard, stale recovery,
        change-interval measurement, and deduplicated slot-low / slots-full alerts.
        """
        now_dt = now_utc or datetime.now(timezone.utc)
        event_id = str(event["id"])
        det_en = await self.db.get_event_detail(event_id, "en") or {}
        prev_extra = dict(det_en.get("extra_json") or {})

        parsed = parse_booster_detail_payload(detail_payload, fetched_at=now_dt)
        if parsed is None:
            self._activate_backoff(f"unparsable detail payload for event_id={event_id}")
            await self._mark_event_stale(event)
            return {"status": "failed", "reason": "unparsable"}

        inc_extra = parsed.detail_en.get("extra_json") or {}
        prev_joined = _to_non_neg_int(prev_extra.get("joined_count"))
        new_joined = _to_non_neg_int(inc_extra.get("joined_count"))

        # Audit Addendum: participant count decrease -> keep last good, label stale, failed check != zero!
        if prev_joined is not None and new_joined is not None and new_joined < prev_joined:
            msg = (
                f"Booster participant count decreased for event_id={event_id} "
                f"({prev_joined} -> {new_joined}); keeping last good count and marking stale"
            )
            logger.warning(msg)
            self._failed_checks += 1
            self._last_error = msg[:180]
            self.last_source_status["web3_booster"] = {
                "ok": False,
                "status": "failed",
                "error": self._last_error,
                "failed_checks": self._failed_checks,
            }
            await self._mark_event_stale(event)
            if self.error_log is not None:
                await self.error_log.log(
                    severity="WARNING",
                    component="web3",
                    error_type="ParticipantCountDecrease",
                    message=msg,
                    event_id=event_id,
                    event_name=det_en.get("title"),
                    bot_action="kept last good participant count and marked card stale",
                )
            return {"status": "stale_decrease", "kept_joined": prev_joined, "seen_joined": new_joined}

        # Record update frequency interval whenever joined_count strictly increases
        changed = prev_joined is not None and new_joined is not None and new_joined > prev_joined
        if changed:
            prev_ts = self._last_change_at.get(event_id)
            if prev_ts is None and prev_extra.get("booster_last_change_at"):
                try:
                    prev_ts = datetime.fromisoformat(
                        str(prev_extra["booster_last_change_at"]).replace("Z", "+00:00")
                    )
                except ValueError:
                    prev_ts = None
            if prev_ts is not None:
                interval_s = (now_dt - prev_ts).total_seconds()
                if interval_s > 0:
                    self._change_intervals.append(interval_s)
            self._last_change_at[event_id] = now_dt
        elif event_id not in self._last_change_at and new_joined is not None:
            self._last_change_at[event_id] = now_dt

        # Preserve manually-known or announcement-parsed total_slots if detail API doesn't carry it
        eff_total_slots = (
            _to_non_neg_int(inc_extra.get("total_slots"))
            or _to_non_neg_int(prev_extra.get("total_slots"))
        )
        eff_joined = new_joined if new_joined is not None else prev_joined
        eff_remaining = compute_booster_remaining_slots(eff_total_slots, eff_joined)
        eff_eligible = inc_extra.get("eligible_count")
        data_at_iso = inc_extra.get("booster_data_at") or now_dt.astimezone(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

        # Persist merged live fields safely into EN + BN details without clobbering translated text
        async with get_shared_event_detail_lock(event_id):
            for lang in ("en", "bn"):
                det_l = await self.db.get_event_detail(event_id, lang)
                if det_l is None:
                    continue
                upd = dict(det_l)
                ex_l = dict(det_l.get("extra_json") or {})
                if eff_joined is not None:
                    ex_l["joined_count"] = eff_joined
                if eff_eligible is not None:
                    ex_l["eligible_count"] = eff_eligible
                if eff_total_slots is not None:
                    ex_l["total_slots"] = eff_total_slots
                if eff_remaining is not None:
                    ex_l["remaining_slots"] = eff_remaining
                ex_l["booster_data_at"] = data_at_iso
                ex_l["booster_stale"] = False
                if changed or "booster_last_change_at" not in ex_l:
                    ex_l["booster_last_change_at"] = now_dt.astimezone(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )
                if inc_extra.get("booster_sectors"):
                    ex_l["booster_sectors"] = inc_extra["booster_sectors"]
                if inc_extra.get("alpha_points_threshold") is not None:
                    ex_l["alpha_points_threshold"] = inc_extra["alpha_points_threshold"]
                if inc_extra.get("alpha_points_cost") is not None:
                    ex_l["alpha_points_cost"] = inc_extra["alpha_points_cost"]
                if inc_extra.get("claim_deadline_at"):
                    ex_l["claim_deadline_at"] = inc_extra["claim_deadline_at"]
                upd["extra_json"] = ex_l
                await self.db.upsert_event_detail(event_id, lang, upd)

        if self.cache is not None:
            self.cache.invalidate_event(event_id, event.get("subcategory_id"))

        self._reset_backoff()

        # Slot-low (<=10% or <=1000 remaining, once per threshold) & Slots-full notifications
        alerts_sent: list[str] = []
        if (
            self.notifier is not None
            and event.get("status") == "running"
            and not event.get("is_hidden")
            and not event.get("needs_review")
            and eff_total_slots is not None
            and eff_total_slots > 0
            and eff_remaining is not None
            and eff_joined is not None
        ):
            if eff_remaining == 0 and hasattr(self.notifier, "notify_booster_slots_full"):
                s, _ = await self.notifier.notify_booster_slots_full(
                    event,
                    joined_count=eff_joined,
                    total_slots=eff_total_slots,
                    data_at=data_at_iso,
                    now_utc=now_dt,
                )
                if s > 0:
                    alerts_sent.append("slots_full")
            elif eff_remaining > 0 and hasattr(self.notifier, "notify_booster_slots_low"):
                # Check <= 10% and <= 1,000 independently (each fires at most once per campaign)
                if eff_remaining * 10 <= eff_total_slots:
                    s, _ = await self.notifier.notify_booster_slots_low(
                        event,
                        joined_count=eff_joined,
                        total_slots=eff_total_slots,
                        remaining_slots=eff_remaining,
                        threshold_key="slots_low_10pct",
                        data_at=data_at_iso,
                        now_utc=now_dt,
                    )
                    if s > 0:
                        alerts_sent.append("slots_low_10pct")
                if eff_remaining <= 1000:
                    s, _ = await self.notifier.notify_booster_slots_low(
                        event,
                        joined_count=eff_joined,
                        total_slots=eff_total_slots,
                        remaining_slots=eff_remaining,
                        threshold_key="slots_low_1000",
                        data_at=data_at_iso,
                        now_utc=now_dt,
                    )
                    if s > 0:
                        alerts_sent.append("slots_low_1000")

        return {
            "status": "ok",
            "changed": changed,
            "joined_count": eff_joined,
            "eligible_count": eff_eligible,
            "remaining_slots": eff_remaining,
            "alerts_sent": alerts_sent,
        }

    async def poll_running_campaigns(
        self, *, now_utc: datetime | None = None, bypass_cache: bool = True
    ) -> dict[str, int]:
        """Poll all active running Booster campaigns for live participant updates."""
        summary = {"polled": 0, "updated": 0, "failed": 0, "skipped_backoff": 0}
        if self.http is None:
            return summary
        if time.monotonic() < self._backoff_until_mono:
            summary["skipped_backoff"] = 1
            return summary

        now_dt = now_utc or datetime.now(timezone.utc)
        running = await self.db.list_active_events_by_type("booster")
        for ev in running:
            if ev.get("status") != "running":
                continue
            det_en = await self.db.get_event_detail(ev["id"], "en") or {}
            ex = det_en.get("extra_json") or {}
            aid = str(
                ex.get("airdrop_id")
                or (ev.get("source_event_id") if ev.get("source") == "binance_web3_booster" else "")
                or ""
            ).strip()
            if not aid:
                continue
            summary["polled"] += 1
            try:
                payload = await self.http.get_json(
                    BOOSTER_DETAIL_URL,
                    params={"airdropId": aid},
                    bypass_cache=bypass_cache,
                    raise_on_error=True,
                )
                res = await self.process_live_detail_update(ev, payload or {}, now_utc=now_dt)
                if res["status"] == "ok":
                    summary["updated"] += 1
                else:
                    summary["failed"] += 1
            except Exception as exc:  # noqa: BLE001
                summary["failed"] += 1
                self._activate_backoff(f"airdropId={aid}: {exc}")
                await self._mark_event_stale(ev)
                logger.warning("Booster live poll failed for event_id=%s (%s): %s", ev["id"], aid, exc)
                if self.error_log is not None:
                    await self.error_log.log(
                        severity="ERROR",
                        component="web3",
                        error_type=type(exc).__name__,
                        message=f"Booster live poll failed for airdropId={aid}: {exc}",
                        exc=exc,
                        event_id=str(ev["id"]),
                        event_name=det_en.get("title"),
                        bot_action="kept last good counts, marked card stale, activated backoff",
                    )
                break  # respect backoff immediately on 429/block/network outage
        return summary

    async def run_once(self, *, now_utc: datetime | None = None) -> int:
        """Full polite cycle: discover new Booster campaigns + poll running live counts."""
        processed = 0
        had_error: str | None = None
        if time.monotonic() < self._backoff_until_mono:
            return 0
        try:
            cands = await self.discover_candidates(bypass_cache=False, now_utc=now_utc)
            for c in cands:
                try:
                    await self.events.ingest_candidate(c, now_utc=now_utc)
                    processed += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed ingesting Booster %s: %s", c.source_event_id, exc)
        except Exception as exc:  # noqa: BLE001
            had_error = str(exc)
            logger.warning("Booster discovery failed: %s", exc)
            if self.error_log is not None:
                await self.error_log.log(
                    severity="ERROR",
                    component="web3",
                    error_type=type(exc).__name__,
                    message=f"Booster discovery failed: {exc}",
                    exc=exc,
                    bot_action="kept last good data, activated backoff",
                )

        poll_res = await self.poll_running_campaigns(now_utc=now_utc)
        processed += poll_res["updated"]
        if had_error or poll_res["failed"] > 0:
            err_txt = had_error or self._last_error or "Booster poll failure"
            await self.db.record_checker_run("booster", False, err_txt)
        else:
            await self.db.record_checker_run("booster", True)
        return processed
