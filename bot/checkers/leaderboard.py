"""Spot Tournament leaderboard engine with SHA256 change detection & instant alerts (§6)."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.checkers.http_client import OfficialBinanceClient

logger = logging.getLogger(__name__)


def compute_leaderboard_hash(
    top_10: list[dict[str, Any]],
    total_participants: int | None,
    total_volume: Decimal | None,
) -> str:
    """Canonical SHA256 hash of Top 10 + totals (§6.3)."""
    canonical_top = [
        {
            "rank": int(row["rank"]),
            "user_masked": str(row.get("user_masked", "")).strip(),
            "volume": str(row.get("volume", "")).strip(),
            "reward": str(row.get("reward", "")).strip(),
        }
        for row in top_10[:10]
    ]
    payload = {
        "top_10": canonical_top,
        "total_participants": int(total_participants) if total_participants is not None else None,
        "total_volume": str(total_volume) if total_volume is not None else None,
    }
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
    ) -> bool:
        """Compare snapshot hash against DB; insert & notify immediately if changed (§6.3).

        Returns True if a new snapshot was written and notification triggered.
        """
        # §6.5: Never run leaderboard engine on Alpha Trading Competitions unless explicitly enabled
        if event.get("event_type") == "alpha_trading":
            return False
        if not top_10:
            return False

        snap_hash = compute_leaderboard_hash(top_10, total_participants, total_volume)
        latest = await self.db.get_latest_leaderboard(event["id"])
        if latest and latest.get("snapshot_hash") == snap_hash:
            return False  # Unchanged -> NO DB write, NO notification (§6.3)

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
