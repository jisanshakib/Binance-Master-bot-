"""Binance Wallet Web3 Discover (DeFi / RWA Earn & Booster Campaigns) checker (§5.1C)."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urljoin

_EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

from bot.checkers.http_client import OfficialBinanceClient
from bot.services.events import (
    EventCandidate,
    EventService,
    is_past_retention_window,
    parse_money_amount_and_token,
)

logger = logging.getLogger(__name__)

# Official Binance Wallet Discover endpoints (web3.binance.com / www.binance.com)
WEB3_BOOSTER_API = (
    "https://web3.binance.com/bapi/defi/v1/public/wallet-direct/booster/campaign/list"
)
WEB3_DEFI_API = (
    "https://web3.binance.com/bapi/defi/v1/public/wallet-direct/earn/campaign/list"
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


class Web3Checker:
    """Polls official Binance Wallet Discover data every 10 minutes (§5.1C, §5.2)."""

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

    async def discover_defi_candidates(
        self, *, bypass_cache: bool = False, now_utc: datetime | None = None
    ) -> list[EventCandidate]:
        payload = await self.http.get_json(
            WEB3_DEFI_API, bypass_cache=bypass_cache, raise_on_error=True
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
                ev_id = str(item.get("campaignId") or item.get("id") or "").strip()
                title = str(item.get("title") or item.get("vaultName") or "").strip()
                start_at = _ms_to_utc(item.get("startTime"))
                end_at = _ms_to_utc(item.get("endTime"))
                raw_url = str(item.get("detailUrl") or item.get("url") or "").strip()
                official_url = urljoin("https://web3.binance.com/", raw_url) if raw_url.startswith("/") else raw_url
                if not (ev_id and title and start_at and end_at and official_url):
                    continue
                if is_past_retention_window(end_at, now_utc=now_utc):
                    continue
                if (
                    self.db is not None
                    and hasattr(self.db, "is_event_tombstoned")
                    and await self.db.is_event_tombstoned(
                        "binance_web3_defi", ev_id, official_url=official_url
                    )
                ):
                    continue
                prize_text = str(item.get("rewardPool") or "").strip()
                amt, tok = parse_money_amount_and_token(prize_text)
                vault_meta: dict[str, Any] | None = None
                raw_addr = str(item.get("receiptTokenAddress") or "").strip()
                raw_chain = item.get("chainId")
                if raw_addr and _EVM_ADDRESS_RE.match(raw_addr) and item.get("startBlock") and raw_chain is not None:
                    raw_dec = item.get("receiptDecimals")
                    raw_min_dep = item.get("minDeposit")
                    raw_usd = item.get("prizePoolUsd")
                    parsed_usd: Decimal | None = None
                    if raw_usd is not None and str(raw_usd).strip() != "":
                        try:
                            d_usd = Decimal(str(raw_usd).replace("$", "").replace(",", "").strip())
                            if d_usd.is_finite() and d_usd >= 0:
                                parsed_usd = d_usd
                        except (InvalidOperation, ValueError):
                            parsed_usd = None
                    min_dep_val = Decimal("0")
                    if raw_min_dep is not None and str(raw_min_dep).strip() != "":
                        try:
                            min_dep_val = Decimal(str(raw_min_dep).replace(",", "").strip())
                        except (InvalidOperation, ValueError):
                            min_dep_val = Decimal("0")
                    vault_meta = {
                        "chain_id": int(raw_chain),
                        "receipt_token": raw_addr.lower(),
                        "receipt_decimals": int(raw_dec) if raw_dec is not None else 6,
                        "deposit_token": str(item.get("depositToken") or "USDC"),
                        "min_deposit": min_dep_val,
                        "start_block": int(item["startBlock"]),
                        "last_scanned_block": 0,
                        "prize_pool_usd": parsed_usd,
                        "share_rule": str(item.get("shareRule") or "equal"),
                    }
                extra = {
                    "vault_name": item.get("vaultName") or title,
                    "protocol": item.get("protocolName") or "Binance Wallet DeFi",
                    "deposit_token": item.get("depositToken"),
                    "min_deposit": f"{item.get('minDeposit')} {item.get('depositToken')}"
                    if item.get("minDeposit") and item.get("depositToken")
                    else None,
                    "apy": item.get("apyText")
                    or (f"{item['apy']}%" if item.get("apy") else None),
                    "lock_period": item.get("lockPeriod"),
                    "redemption_rules": item.get("redemptionRules"),
                    "receipt_token_symbol": item.get("receiptTokenSymbol"),
                }
                candidates.append(
                    EventCandidate(
                        source="binance_web3_defi",
                        source_event_id=ev_id,
                        event_type="defi",
                        start_at=start_at,
                        end_at=end_at,
                        prize_pool_text=prize_text,
                        prize_pool_amount=amt,
                        prize_token=tok,
                        official_url=official_url,
                        detail_en={
                            "title": title,
                            "short_title": title[:28],
                            "how_to_join": (
                                "1. Open Binance Wallet > Discover > DeFi.\n"
                                "2. Subscribe at least the minimum deposit.\n"
                                "3. Hold the receipt token for the stated period."
                            ),
                            "reward_text": item.get("rewardDescription") or prize_text,
                            "rank_table_json": [],
                            "extra_json": extra,
                        },
                        defi_vault=vault_meta,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed parsing Web3 DeFi campaign: %s", exc)
        return candidates

    async def discover_booster_candidates(
        self, *, bypass_cache: bool = False, now_utc: datetime | None = None
    ) -> list[EventCandidate]:
        payload = await self.http.get_json(
            WEB3_BOOSTER_API, bypass_cache=bypass_cache, raise_on_error=True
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
                ev_id = str(item.get("campaignId") or item.get("id") or "").strip()
                title = str(item.get("title") or item.get("projectName") or "").strip()
                start_at = _ms_to_utc(item.get("startTime"))
                end_at = _ms_to_utc(item.get("endTime"))
                raw_url = str(item.get("detailUrl") or item.get("url") or "").strip()
                official_url = urljoin("https://web3.binance.com/", raw_url) if raw_url.startswith("/") else raw_url
                if not (ev_id and title and start_at and end_at and official_url):
                    continue
                if is_past_retention_window(end_at, now_utc=now_utc):
                    continue
                if (
                    self.db is not None
                    and hasattr(self.db, "is_event_tombstoned")
                    and await self.db.is_event_tombstoned(
                        "binance_web3_booster", ev_id, official_url=official_url
                    )
                ):
                    continue
                prize_text = str(item.get("rewardPool") or "").strip()
                amt, tok = parse_money_amount_and_token(prize_text)
                quests = [
                    {
                        "action": str(q.get("title") or q.get("description") or "").strip(),
                        "verification": str(
                            q.get("verifyMethod") or "Verified in Binance Wallet"
                        ),
                    }
                    for q in (item.get("quests") or [])
                    if isinstance(q, dict) and (q.get("title") or q.get("description"))
                ]
                extra = {
                    "project": item.get("projectName") or title,
                    "token": item.get("tokenSymbol") or tok,
                    "stages": item.get("stageInfo") or "Weekly Booster Campaign",
                    "alpha_threshold": item.get("alphaPointsThreshold"),
                    "quests": quests,
                    "vesting": item.get("vestingSchedule"),
                    "unlock_date": item.get("unlockDate"),
                    "tge_date": item.get("tgeDate"),
                }
                candidates.append(
                    EventCandidate(
                        source="binance_web3_booster",
                        source_event_id=ev_id,
                        event_type="booster",
                        start_at=start_at,
                        end_at=end_at,
                        prize_pool_text=prize_text,
                        prize_pool_amount=amt,
                        prize_token=tok,
                        official_url=official_url,
                        detail_en={
                            "title": title,
                            "short_title": title[:28],
                            "how_to_join": (
                                "1. Open Binance Wallet > Discover > Booster.\n"
                                "2. Complete each quest and verify in the Wallet.\n"
                                "3. After project lock-up ends, claim manually (small BNB gas may be required)."
                            ),
                            "reward_text": prize_text,
                            "rank_table_json": [],
                            "extra_json": extra,
                        },
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed parsing Web3 Booster campaign: %s", exc)
        return candidates

    async def _poll_defi_campaigns(self) -> int:
        cands = await self.discover_defi_candidates(bypass_cache=False)
        processed = 0
        for c in cands:
            try:
                await self.events.ingest_candidate(c)
                processed += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed ingesting Web3 DeFi %s: %s", c.source_event_id, exc)
        return processed

    async def _poll_booster_campaigns(self) -> int:
        cands = await self.discover_booster_candidates(bypass_cache=False)
        processed = 0
        for c in cands:
            try:
                await self.events.ingest_candidate(c)
                processed += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed ingesting Web3 Booster %s: %s", c.source_event_id, exc)
        return processed

    async def run_once(self) -> int:
        processed = 0
        errors: list[tuple[str, Exception]] = []
        for label, fn in (
            ("defi", self._poll_defi_campaigns),
            ("booster", self._poll_booster_campaigns),
        ):
            try:
                processed += await fn()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Web3 %s poll failed: %s", label, exc)
                errors.append((label, exc))
                if self.error_log is not None:
                    await self.error_log.log(
                        severity="ERROR",
                        component="web3",
                        error_type=type(exc).__name__,
                        message=f"Web3 {label} poll failed: {exc}",
                        exc=exc,
                        bot_action="kept last good data, continued cycle",
                    )
        if errors:
            summary = "; ".join(f"{lbl}: {e}" for lbl, e in errors)
            await self.db.record_checker_run("web3", False, summary)
        else:
            await self.db.record_checker_run("web3", True)
        return processed
