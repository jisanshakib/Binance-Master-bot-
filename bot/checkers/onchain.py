"""On-chain ERC-20 Mint-log engine for DeFi participant counting (§5.4, §7)."""

from __future__ import annotations

import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse

import httpx

from bot.formatting import is_defi_equal_share

logger = logging.getLogger(__name__)

# ERC-20 Transfer(address indexed from, address indexed to, uint256 value)
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ZERO_ADDRESS_TOPIC = "0x0000000000000000000000000000000000000000000000000000000000000000"

MAX_BLOCK_CHUNK = 5_000  # §5.4: at most 5,000 blocks per eth_getLogs call
REORG_SAFETY_BLOCKS = 12  # §5.4: minus 12 blocks from latest block
RATE_LIMIT_COOLDOWN_SECONDS = 600  # §5.4: stop using an RPC for 10 min after 429

# Public fallback RPCs (used ONLY if primary paid/free Alchemy/Infura key fails — §5.4)
FALLBACK_RPCS: dict[int, list[str]] = {
    1: [
        "https://ethereum-rpc.publicnode.com",
        "https://mainnet.gateway.tenderly.co",
        "https://eth-mainnet.public.blastapi.io",
    ],
    56: [
        "https://bsc-rpc.publicnode.com",
        "https://bsc-mainnet.public.blastapi.io",
        "https://bsc.gateway.tenderly.co",
    ],
}


def _safe_rpc_label(url: str) -> str:
    """Return host-only label so API keys in RPC paths are NEVER logged (§5.4)."""
    parsed = urlparse(url)
    return parsed.hostname or "rpc"


def decode_mint_log(log: dict[str, Any]) -> dict[str, Any] | None:
    """Decode an ERC-20 Transfer-from-zero log into a mint record (§7)."""
    if not isinstance(log, dict) or log.get("removed") is True:
        return None
    topics = log.get("topics") or []
    if len(topics) < 3:
        return None
    if str(topics[0]).lower() != TRANSFER_TOPIC:
        return None
    if str(topics[1]).lower() != ZERO_ADDRESS_TOPIC:
        return None

    tx_hash = str(log.get("transactionHash") or "").lower()
    if not tx_hash:
        return None

    raw_log_index = log.get("logIndex")
    raw_block = log.get("blockNumber")
    raw_data = log.get("data")
    if raw_log_index is None or raw_block is None:
        return None
    if raw_data is None or (isinstance(raw_data, str) and raw_data.strip().lower() in ("", "0x")):
        raw_data = "0x0"

    try:
        log_index = int(raw_log_index, 16) if isinstance(raw_log_index, str) else int(raw_log_index)
        block_number = int(raw_block, 16) if isinstance(raw_block, str) else int(raw_block)
        amount_raw = int(raw_data, 16) if isinstance(raw_data, str) else int(raw_data)
    except (TypeError, ValueError):
        return None

    recipient_hex = str(topics[2]).lower().removeprefix("0x")
    recipient = "0x" + recipient_hex[-40:].zfill(40)

    return {
        "tx_hash": tx_hash,
        "log_index": log_index,
        "block_number": block_number,
        "recipient": recipient,
        "amount_raw": amount_raw,
    }


class RpcPool:
    """Read-only JSON-RPC client with primary-first preference & 10-min 429 cooldown (§5.4)."""

    def __init__(
        self,
        eth_rpc_url: str = "",
        bsc_rpc_url: str = "",
        timeout: float = 30.0,
    ) -> None:
        self._primary: dict[int, str] = {}
        if eth_rpc_url:
            self._primary[1] = eth_rpc_url
        if bsc_rpc_url:
            self._primary[56] = bsc_rpc_url
        self._cooldown_until: dict[str, float] = {}
        self._client = httpx.AsyncClient(timeout=timeout)
        self._req_id = 1

    async def close(self) -> None:
        await self._client.aclose()

    def _endpoints_for_chain(self, chain_id: int) -> list[str]:
        urls: list[str] = []
        if chain_id in self._primary:
            urls.append(self._primary[chain_id])
        urls.extend(FALLBACK_RPCS.get(chain_id, []))
        now = time.monotonic()
        return [u for u in urls if now >= self._cooldown_until.get(u, 0.0)]

    def _mark_rate_limited(self, url: str) -> None:
        self._cooldown_until[url] = time.monotonic() + RATE_LIMIT_COOLDOWN_SECONDS
        logger.warning(
            "RPC %s returned 429; cooling down for %ds",
            _safe_rpc_label(url),
            RATE_LIMIT_COOLDOWN_SECONDS,
        )

    async def call(self, chain_id: int, method: str, params: list[Any]) -> Any:
        endpoints = self._endpoints_for_chain(chain_id)
        if not endpoints:
            raise RuntimeError(f"No healthy RPC endpoints available for chain_id={chain_id}")

        last_err_safe: str | None = None
        for url in endpoints:
            self._req_id += 1
            payload = {
                "jsonrpc": "2.0",
                "id": self._req_id,
                "method": method,
                "params": params,
            }
            host_label = _safe_rpc_label(url)
            try:
                resp = await self._client.post(url, json=payload)
                if resp.status_code == 429:
                    self._mark_rate_limited(url)
                    last_err_safe = f"HTTP 429 on {host_label}"
                    continue
                resp.raise_for_status()
                body = resp.json()
                if not isinstance(body, dict):
                    last_err_safe = f"Non-dict JSON-RPC response on {host_label}"
                    continue
                if "error" in body and body["error"] is not None:
                    err_obj = body["error"]
                    msg = str(err_obj.get("message", err_obj) if isinstance(err_obj, dict) else err_obj)
                    code = err_obj.get("code") if isinstance(err_obj, dict) else None
                    if code == 429 or "rate limit" in msg.lower() or "too many requests" in msg.lower():
                        self._mark_rate_limited(url)
                        last_err_safe = f"RPC 429 rate-limit on {host_label}"
                        continue
                    raise RuntimeError(f"RPC error ({host_label}): {msg}")
                return body.get("result")
            except httpx.HTTPError as exc:
                status_c = getattr(getattr(exc, "response", None), "status_code", None)
                last_err_safe = (
                    f"{type(exc).__name__}(status={status_c}) on {host_label}"
                    if status_c is not None
                    else f"{type(exc).__name__} on {host_label}"
                )
                logger.warning(
                    "RPC HTTP failure on %s (%s): %s",
                    host_label,
                    method,
                    last_err_safe,
                )
                continue
            except Exception as exc:  # noqa: BLE001
                # Never embed raw RPC URL/path/query (which may carry API keys) in raised RuntimeError
                safe_msg = str(exc)
                if url and url in safe_msg:
                    safe_msg = safe_msg.replace(url, host_label)
                last_err_safe = f"{type(exc).__name__} on {host_label}: {safe_msg[:180]}"
                logger.warning(
                    "RPC call failed on %s (%s): %s",
                    host_label,
                    method,
                    last_err_safe,
                )
                continue

        raise RuntimeError(
            f"All RPC endpoints failed for chain_id={chain_id} method={method}: {last_err_safe or 'unknown'}"
        )

    async def get_latest_block(self, chain_id: int) -> int:
        res = await self.call(chain_id, "eth_blockNumber", [])
        if not isinstance(res, str) or not res.strip():
            raise RuntimeError(f"Invalid eth_blockNumber result for chain_id={chain_id}")
        return int(res, 16)

    async def get_mint_logs(
        self,
        chain_id: int,
        token_address: str,
        from_block: int,
        to_block: int,
    ) -> list[dict[str, Any]]:
        if to_block - from_block + 1 > MAX_BLOCK_CHUNK:
            raise ValueError(
                f"Block chunk too large ({to_block - from_block + 1} > {MAX_BLOCK_CHUNK})"
            )
        filter_params = {
            "address": token_address.lower(),
            "fromBlock": hex(from_block),
            "toBlock": hex(to_block),
            "topics": [TRANSFER_TOPIC, ZERO_ADDRESS_TOPIC],
        }
        result = await self.call(chain_id, "eth_getLogs", [filter_params])
        return result or []


class OnChainChecker:
    """Incrementally scans ERC-20 mint logs for registered DeFi vaults every 15 min (§7)."""

    def __init__(
        self,
        rpc_pool: RpcPool,
        db: Any,
        max_block_chunk: int = MAX_BLOCK_CHUNK,
        reorg_safety: int = REORG_SAFETY_BLOCKS,
        cache: Any | None = None,
        error_log: Any | None = None,
        notifier: Any | None = None,
    ) -> None:
        self.rpc = rpc_pool
        self.db = db
        self.max_block_chunk = min(max_block_chunk, MAX_BLOCK_CHUNK)
        self.reorg_safety = reorg_safety
        self.cache = cache
        self.error_log = error_log
        self.notifier = notifier

    async def _maybe_notify_equal_share_update(
        self,
        event_id: Any,
        vault: dict[str, Any],
        stats: dict[str, Any],
    ) -> bool:
        """Notify on material participant / per-person reward changes for active equal-share DeFi events."""
        if self.notifier is None or not hasattr(self.notifier, "notify_defi_equal_share_update"):
            return False
        uniq = int(stats.get("unique_participants") or 0)
        est_raw = stats.get("estimated_reward_per_person")
        if uniq <= 0 or est_raw is None:
            return False
        try:
            est_dec = est_raw if isinstance(est_raw, Decimal) else Decimal(str(est_raw))
        except (InvalidOperation, ValueError):
            return False
        if not est_dec.is_finite() or est_dec <= 0:
            return False

        event = await self.db.get_event(event_id) if hasattr(self.db, "get_event") else None
        if not event or event.get("event_type") != "defi":
            return False
        if event.get("status") != "running" or event.get("is_hidden") or event.get("needs_review"):
            return False

        det_en = await self.db.get_event_detail(event_id, "en")
        if not det_en or not is_defi_equal_share(event, det_en, vault):
            return False

        extra_en = dict(det_en.get("extra_json") or {})
        prev = extra_en.get("equal_share_last_notified")
        is_material = False
        if not isinstance(prev, dict) or prev.get("participants") is None:
            # First verified on-chain milestone (avoid noise on 1-2 test wallets)
            is_material = uniq >= 10
        else:
            prev_p = int(prev.get("participants") or 0)
            try:
                prev_est = Decimal(str(prev.get("per_person") or "0"))
            except (InvalidOperation, ValueError):
                prev_est = Decimal("0")
            p_diff = abs(uniq - prev_p)
            p_pct = (p_diff / prev_p) if prev_p > 0 else 1.0
            e_diff = abs(est_dec - prev_est)
            e_pct = float(e_diff / prev_est) if prev_est > 0 else 1.0
            if (p_diff >= 50 and p_pct >= 0.20) or (e_diff >= Decimal("1") and e_pct >= 0.15):
                is_material = True

        if not is_material:
            return False

        dedupe_key = f"eq:{uniq}:{est_dec.quantize(Decimal('0.01'))}"
        await self.notifier.notify_defi_equal_share_update(
            event, stats, dedupe_key=dedupe_key
        )
        marker = {
            "participants": uniq,
            "per_person": str(est_dec.quantize(Decimal("0.01"))),
        }
        for lang in ("en", "bn"):
            det_l = await self.db.get_event_detail(event_id, lang)
            if det_l:
                upd = dict(det_l)
                ex_l = dict(det_l.get("extra_json") or {})
                ex_l["equal_share_last_notified"] = marker
                upd["extra_json"] = ex_l
                await self.db.upsert_event_detail(event_id, lang, upd)
        return True

    async def _fetch_chunk_resilient(
        self,
        chain_id: int,
        token_address: str,
        start_block: int,
        end_block: int,
    ) -> list[dict[str, Any]]:
        """Fetch logs for [start_block, end_block], subdividing if RPC rejects range size."""
        try:
            return await self.rpc.get_mint_logs(
                chain_id, token_address, start_block, end_block
            )
        except RuntimeError as exc:
            err_low = str(exc).lower()
            is_range_limit = any(
                kw in err_low
                for kw in (
                    "block range",
                    "too many",
                    "limit",
                    "exceed",
                    "10000",
                    "query returned more",
                    "log response size",
                    "max range",
                )
            )
            span = end_block - start_block + 1
            if not is_range_limit or span <= 250:
                raise
            mid = start_block + (span // 2) - 1
            logger.info(
                "Subdividing eth_getLogs chunk [%d..%d] due to RPC limit: %s",
                start_block,
                end_block,
                exc,
            )
            left = await self._fetch_chunk_resilient(
                chain_id, token_address, start_block, mid
            )
            right = await self._fetch_chunk_resilient(
                chain_id, token_address, mid + 1, end_block
            )
            return left + right

    async def scan_vault(
        self,
        vault: dict[str, Any],
        target_block: int | None = None,
        *,
        max_chunks_per_run: int = 40,
    ) -> dict[str, Any]:
        """Incrementally scan a single vault and persist new mints + last_scanned_block."""
        event_id = vault["event_id"]
        chain_id = int(vault["chain_id"])
        token = str(vault["receipt_token"]).lower()
        start_block = int(vault.get("start_block") or 0)
        last_scanned = int(vault.get("last_scanned_block") or 0)
        if start_block <= 0:
            raise ValueError(f"Vault event_id={event_id} has invalid start_block={start_block}")

        if target_block is None:
            latest = await self.rpc.get_latest_block(chain_id)
            safe_head = max(0, latest - self.reorg_safety)
        else:
            safe_head = target_block

        scan_from = max(start_block, last_scanned + 1) if last_scanned > 0 else start_block
        if scan_from > safe_head:
            stats = await self.db.get_defi_onchain_stats(event_id)
            return stats or {"mint_events": 0, "unique_participants": 0}

        cursor = scan_from
        total_inserted = 0
        chunks_done = 0
        chunk_cap = max(1, int(max_chunks_per_run))
        while cursor <= safe_head and chunks_done < chunk_cap:
            chunk_end = min(cursor + self.max_block_chunk - 1, safe_head)
            raw_logs = await self._fetch_chunk_resilient(
                chain_id, token, cursor, chunk_end
            )
            decoded = [m for lg in raw_logs if (m := decode_mint_log(lg)) is not None]
            if decoded:
                total_inserted += await self.db.insert_defi_mints_batch(event_id, decoded)
            await self.db.update_vault_last_scanned_block(event_id, chunk_end)
            cursor = chunk_end + 1
            chunks_done += 1

        if self.cache is not None:
            self.cache.invalidate_event(str(event_id))
        logger.info(
            "On-chain scan complete for event_id=%s blocks=[%d..%d] new_mints=%d",
            event_id,
            scan_from,
            safe_head,
            total_inserted,
        )
        stats = (await self.db.get_defi_onchain_stats(event_id)) or {}
        if self.cache is not None and stats:
            self.cache.set_onchain_stats(str(event_id), stats)
        if stats:
            try:
                await self._maybe_notify_equal_share_update(event_id, vault, stats)
            except Exception as n_exc:  # noqa: BLE001
                logger.warning("Equal-share on-chain notify failed for event_id=%s: %s", event_id, n_exc)
        return stats

    async def scan_event_by_id(self, event_id: str) -> dict[str, Any] | None:
        vault = await self.db.get_defi_vault(event_id)
        if not vault:
            return None
        return await self.scan_vault(vault)

    async def run_once(self) -> int:
        scanned = 0
        failed = 0
        last_err: str | None = None
        try:
            vaults = await self.db.list_active_defi_vaults()
            for vault in vaults:
                try:
                    await self.scan_vault(vault)
                    scanned += 1
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    last_err = str(exc)
                    logger.warning(
                        "On-chain scan failed for vault event_id=%s: %s",
                        vault.get("event_id"),
                        exc,
                    )
                    if self.error_log is not None:
                        await self.error_log.log(
                            severity="ERROR",
                            component="onchain",
                            error_type=type(exc).__name__,
                            message=str(exc),
                            exc=exc,
                            event_id=str(vault.get("event_id")) if vault.get("event_id") else None,
                            bot_action="kept last scanned block and counts, continued next vault",
                        )
            if vaults and failed == len(vaults):
                await self.db.record_checker_run(
                    "onchain", False, last_err or "all vault scans failed"
                )
            else:
                await self.db.record_checker_run("onchain", True)
        except Exception as exc:  # noqa: BLE001
            logger.exception("On-chain checker failed: %s", exc)
            await self.db.record_checker_run("onchain", False, str(exc))
            if self.error_log is not None:
                try:
                    await self.error_log.log(
                        severity="ERROR",
                        component="onchain",
                        error_type=type(exc).__name__,
                        message=str(exc),
                        exc=exc,
                        bot_action="kept last good vault state, stopped onchain cycle",
                    )
                except Exception:  # noqa: BLE001
                    pass
        return scanned
