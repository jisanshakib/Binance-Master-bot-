"""Binance Alpha events & live Alpha Points threshold checker (§4B, §4C, §5.1B)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin

from bot.checkers.http_client import OfficialBinanceClient
from bot.services.events import (
    EventCandidate,
    EventService,
    is_event_already_ended,
    is_past_retention_window,
    parse_money_amount_and_token,
)

logger = logging.getLogger(__name__)

# Official Binance Alpha public endpoints — LIVE VERIFIED RETIRED (HTTP 404, 2026-12-18).
# Alpha Points & Alpha Trading events are now detected via official Binance CMS Announcements.
ALPHA_EVENTS_API = (
    "https://www.binance.com/bapi/defi/v1/public/alpha-trade/agg-activity/list"
)
ALPHA_AIRDROP_API = (
    "https://www.binance.com/bapi/defi/v1/public/alpha-trade/airdrop/list"
)
ALPHA_ENDPOINT_RETIRED = True
ALPHA_SOURCE_COVERED_BY = "announcements"
ALPHA_SOURCE_RETIRED_REASON = (
    "retired_http_404_verified_2026_12_18 "
    "(alpha-trade/airdrop/list & agg-activity/list return 404; "
    "Alpha Points & Alpha Trading covered by Binance CMS Announcements)"
)


class RetiredEndpointError(RuntimeError):
    """Raised when a legacy checker endpoint has been confirmed permanently 404 / retired."""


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


class AlphaChecker:
    """Polls official Binance Alpha endpoints every 60s for Alpha Points & live threshold drops."""

    def __init__(
        self,
        http_client: OfficialBinanceClient,
        event_service: EventService,
        db: Any,
        error_log: Any | None = None,
        *,
        allow_retired_endpoint: bool = False,
    ) -> None:
        self.http = http_client
        self.events = event_service
        self.db = db
        self.error_log = error_log
        self.allow_retired_endpoint = bool(allow_retired_endpoint)
        self.last_source_status: dict[str, dict[str, Any]] = {}

    async def discover_candidates(
        self, *, bypass_cache: bool = False, now_utc: datetime | None = None
    ) -> list[EventCandidate]:
        """Fetch Alpha Points airdrop/TGE candidates; raises RetiredEndpointError when dead."""
        if not self.allow_retired_endpoint:
            self.last_source_status["alpha"] = {
                "ok": False,
                "status": "unavailable",
                "count": 0,
                "error": ALPHA_SOURCE_RETIRED_REASON,
                "covered_by": ALPHA_SOURCE_COVERED_BY,
            }
            raise RetiredEndpointError(ALPHA_SOURCE_RETIRED_REASON)
        payload = await self.http.get_json(
            ALPHA_AIRDROP_API, bypass_cache=bypass_cache, raise_on_error=True
        )
        if not payload or not isinstance(payload.get("data"), (list, dict)):
            return []
        items = (
            payload["data"]
            if isinstance(payload["data"], list)
            else payload["data"].get("list") or []
        )
        candidates: list[EventCandidate] = []
        for item in items:
            try:
                ev_id = str(item.get("id") or item.get("activityId") or "").strip()
                title = str(item.get("title") or item.get("name") or "").strip()
                start_at = _ms_to_utc(item.get("startTime"))
                end_at = _ms_to_utc(item.get("endTime"))
                raw_url = str(item.get("detailUrl") or item.get("url") or "").strip()
                official_url = urljoin("https://www.binance.com/", raw_url) if raw_url.startswith("/") else raw_url
                if not (ev_id and title and start_at and end_at and official_url):
                    continue
                if is_past_retention_window(end_at, now_utc=now_utc):
                    continue
                if is_event_already_ended(end_at, now_utc=now_utc):
                    existing_ev = None
                    if self.db is not None and hasattr(self.db, "get_event_by_source"):
                        existing_ev = await self.db.get_event_by_source("binance_alpha", ev_id)
                    if existing_ev is None and self.db is not None and hasattr(self.db, "get_event_by_official_url"):
                        existing_ev = await self.db.get_event_by_official_url(official_url)
                    if existing_ev is None:
                        if self.db is not None and hasattr(self.db, "record_ended_first_seen"):
                            await self.db.record_ended_first_seen(
                                "binance_alpha", ev_id, end_at, official_url=official_url, now_utc=now_utc
                            )
                        continue
                elif self.db is not None and hasattr(self.db, "clear_ended_first_seen"):
                    await self.db.clear_ended_first_seen("binance_alpha", ev_id)
                if (
                    self.db is not None
                    and hasattr(self.db, "is_event_tombstoned")
                    and await self.db.is_event_tombstoned(
                        "binance_alpha", ev_id, official_url=official_url
                    )
                ):
                    continue
                token = str(item.get("tokenSymbol") or item.get("asset") or "").upper()
                alloc = item.get("perUserAmount") or item.get("allocation")
                prize_text = (
                    f"{alloc} {token}".strip()
                    if alloc and token
                    else str(item.get("prizePool") or "")
                )
                amt, tok = parse_money_amount_and_token(prize_text)
                raw_cost = item.get("consumePoints")
                extra = {
                    "token": token or tok,
                    "event_kind": str(item.get("type") or "Airdrop"),
                    "threshold": item.get("initialThreshold") or item.get("pointsThreshold"),
                    "current_threshold": item.get("currentThreshold"),
                    "cost_points": raw_cost if raw_cost is not None else None,
                    "allocation": prize_text or None,
                    "confirm_window": "24 hours",
                    "threshold_drop_rule": item.get("dropRule"),
                    "remaining_pool": item.get("remainingPool"),
                }
                candidates.append(
                    EventCandidate(
                        source="binance_alpha",
                        source_event_id=ev_id,
                        event_type="alpha_points",
                        start_at=start_at,
                        end_at=end_at,
                        prize_pool_text=prize_text,
                        prize_pool_amount=amt,
                        prize_token=tok or token or None,
                        official_url=official_url,
                        detail_en={
                            "title": title,
                            "short_title": title,
                            "how_to_join": (
                                "1. Open Binance Alpha Events.\n"
                                "2. Verify your Alpha Points meet the active threshold.\n"
                                "3. Confirm your claim within 24 hours."
                            ),
                            "reward_text": prize_text,
                            "rank_table_json": [],
                            "extra_json": extra,
                        },
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed parsing Alpha airdrop item: %s", exc)
        return candidates

    async def _poll_alpha_airdrops(self) -> int:
        candidates = await self.discover_candidates(bypass_cache=False)
        processed = 0
        for cand in candidates:
            try:
                await self.events.ingest_candidate(cand)
                processed += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed ingesting Alpha airdrop %s: %s", cand.source_event_id, exc)
        return processed

    async def run_once(self) -> int:
        if not self.allow_retired_endpoint:
            self.last_source_status["alpha"] = {
                "ok": False,
                "status": "unavailable",
                "count": 0,
                "error": ALPHA_SOURCE_RETIRED_REASON,
                "covered_by": ALPHA_SOURCE_COVERED_BY,
            }
            logger.debug("Alpha checker skipped: %s", ALPHA_SOURCE_RETIRED_REASON)
            return 0
        processed = 0
        try:
            processed += await self._poll_alpha_airdrops()
            await self.db.record_checker_run("alpha", True)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Alpha checker failed: %s", exc)
            await self.db.record_checker_run("alpha", False, str(exc))
            if self.error_log is not None:
                await self.error_log.log(
                    severity="ERROR",
                    component="alpha",
                    error_type=type(exc).__name__,
                    message=str(exc),
                    exc=exc,
                    bot_action="kept last good data, stopped that cycle",
                )
        return processed
