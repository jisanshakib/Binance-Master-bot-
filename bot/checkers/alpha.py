"""Binance Alpha events & live Alpha Points threshold checker (§4B, §4C, §5.1B)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from bot.checkers.http_client import OfficialBinanceClient
from bot.services.events import EventCandidate, EventService, parse_money_amount_and_token

logger = logging.getLogger(__name__)

# Official Binance Alpha public endpoints
ALPHA_EVENTS_API = (
    "https://www.binance.com/bapi/defi/v1/public/alpha-trade/agg-activity/list"
)
ALPHA_AIRDROP_API = (
    "https://www.binance.com/bapi/defi/v1/public/alpha-trade/airdrop/list"
)


def _ms_to_utc(ms: Any) -> datetime | None:
    if ms is None:
        return None
    try:
        val = float(ms)
        if val > 1e12:
            val /= 1000.0
        return datetime.fromtimestamp(val, tz=timezone.utc)
    except (TypeError, ValueError):
        return None


class AlphaChecker:
    """Polls official Binance Alpha endpoints every 60s for Alpha Points & live threshold drops."""

    def __init__(
        self,
        http_client: OfficialBinanceClient,
        event_service: EventService,
        db: Any,
        error_log: Any | None = None,
    ) -> None:
        self.http = http_client
        self.events = event_service
        self.db = db
        self.error_log = error_log

    async def discover_candidates(
        self, *, bypass_cache: bool = False
    ) -> list[EventCandidate]:
        """Fetch Alpha Points airdrop/TGE candidates; raises on source failure."""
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
                official_url = str(item.get("detailUrl") or item.get("url") or "").strip()
                if not (ev_id and title and start_at and end_at and official_url):
                    continue
                token = str(item.get("tokenSymbol") or item.get("asset") or "").upper()
                alloc = item.get("perUserAmount") or item.get("allocation")
                prize_text = (
                    f"{alloc} {token}".strip()
                    if alloc and token
                    else str(item.get("prizePool") or "")
                )
                amt, tok = parse_money_amount_and_token(prize_text)
                extra = {
                    "token": token or tok,
                    "event_kind": str(item.get("type") or "Airdrop"),
                    "threshold": item.get("initialThreshold") or item.get("pointsThreshold"),
                    "current_threshold": item.get("currentThreshold"),
                    "cost_points": item.get("consumePoints") or 15,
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
                            "short_title": title[:28],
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
            await self.events.ingest_candidate(cand)
            processed += 1
        return processed

    async def run_once(self) -> int:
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
