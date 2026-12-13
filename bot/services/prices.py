"""Read-only Binance Spot public ticker price service (no API key, 5-min shared cache).

- Primary official market-data mirror (cloud-friendly, no API key):
    GET https://data-api.binance.vision/api/v3/ticker/price
- Fallback official Spot API:
    GET https://api.binance.com/api/v3/ticker/price
- Supports single `?symbol=<TOKEN>USDT` or batch `?symbols=["BNBUSDT","SENTUSDT"]` with
  automatic HTTP 400 fallback for unlisted symbols (1h negative cache).
- All math uses Decimal; never invents prices.
- User taps NEVER trigger HTTP price calls (pure in-memory reads via get_cached_quote()).
- Background refresh aligns with the 5-minute leaderboard probe cycle (1 call per cycle).
- On HTTP 418/403: long per-endpoint backoff (30 min -> 60 min) so blocked cloud IPs are
  never probed every 5 minutes; keeps last good price with timestamp if <1h, hides $ if >=1h,
  and logs ErrorLog once per incident.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from bot.checkers.http_client import FetchError, OfficialBinanceClient

logger = logging.getLogger(__name__)

SPOT_TICKER_PRIMARY_URL = "https://data-api.binance.vision/api/v3/ticker/price"
SPOT_TICKER_FALLBACK_URL = "https://api.binance.com/api/v3/ticker/price"
SPOT_TICKER_PRICE_URL = SPOT_TICKER_PRIMARY_URL  # Backwards-compatible alias

DEFAULT_PRICE_TTL_SECONDS = 300.0        # 5 minutes (aligned with leaderboard probe cycle)
MAX_STALE_SECONDS = 3600.0               # Keep last price with timestamp if <1h; hide $ if >=1h
UNKNOWN_SYMBOL_TTL_SECONDS = 3600.0      # Negative cache for HTTP 400 unlisted symbols
BLOCK_BACKOFF_STEPS_SECONDS = (1800.0, 3600.0)  # 30 min -> 60 min on HTTP 418 / 403

# Stablecoins whose 1 token == $1 USD (no external ticker call required)
STABLECOIN_TOKENS: frozenset[str] = frozenset(
    {"USDT", "USDC", "FDUSD", "BUSD", "TUSD", "USDP", "DAI", "USD", "USDE"}
)

_TOKEN_RE = re.compile(r"^[A-Z0-9]{1,15}$")


def normalize_reward_token(token: str | None) -> str:
    """Normalize a reward token symbol (strip whitespace / leading $, uppercase)."""
    if not token:
        return ""
    return str(token).strip().lstrip("$").strip().upper()


def is_stablecoin_token(token: str | None) -> bool:
    """Return True if the reward token is a USD stablecoin (value = amount, no ticker call)."""
    return normalize_reward_token(token) in STABLECOIN_TOKENS


def token_to_usdt_symbol(token: str | None) -> str | None:
    """Map a verified non-stable reward token symbol to '<TOKEN>USDT', or None if stable/invalid."""
    norm = normalize_reward_token(token)
    if not norm or norm in STABLECOIN_TOKENS:
        return None
    if not _TOKEN_RE.match(norm):
        return None
    return f"{norm}USDT"


@dataclass(frozen=True)
class TokenPriceQuote:
    """Cached Binance Spot USDT price for a single reward token (Decimal only)."""

    token: str
    symbol: str | None
    price_usdt: Decimal
    fetched_at: datetime
    is_stable: bool = False
    is_stale: bool = False


class TokenPriceService:
    """Shared 5-minute Binance Spot ticker cache (never called on public user taps)."""

    def __init__(
        self,
        http_client: OfficialBinanceClient | None,
        *,
        primary_url: str = SPOT_TICKER_PRIMARY_URL,
        fallback_url: str | None = SPOT_TICKER_FALLBACK_URL,
        ttl_seconds: float = DEFAULT_PRICE_TTL_SECONDS,
        max_stale_seconds: float = MAX_STALE_SECONDS,
        unknown_ttl_seconds: float = UNKNOWN_SYMBOL_TTL_SECONDS,
        block_backoff_steps: tuple[float, ...] = BLOCK_BACKOFF_STEPS_SECONDS,
        error_log: Any | None = None,
        cache: Any | None = None,
    ) -> None:
        self.http = http_client
        self.primary_url = primary_url
        self.fallback_url = fallback_url
        self.ttl_seconds = max(30.0, float(ttl_seconds))
        self.max_stale_seconds = max(self.ttl_seconds, float(max_stale_seconds))
        self.unknown_ttl_seconds = max(60.0, float(unknown_ttl_seconds))
        self.block_backoff_steps = tuple(
            max(60.0, float(s)) for s in (block_backoff_steps or BLOCK_BACKOFF_STEPS_SECONDS)
        )
        self.error_log = error_log
        self.cache = cache

        self._quotes: dict[str, TokenPriceQuote] = {}
        self._unknown_until: dict[str, datetime] = {}
        self._incident_logged: set[str] = set()
        self._endpoint_blocked_until: dict[str, datetime] = {}
        self._endpoint_block_streak: dict[str, int] = {}

    @staticmethod
    def _ensure_utc(dt: datetime | None) -> datetime:
        if dt is None:
            return datetime.now(timezone.utc)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _endpoints(self) -> list[str]:
        urls = [self.primary_url]
        if self.fallback_url and self.fallback_url != self.primary_url:
            urls.append(self.fallback_url)
        return urls

    def endpoint_block_remaining(
        self, url: str, *, now_utc: datetime | None = None
    ) -> float:
        """Seconds remaining in 418/403 long backoff for an endpoint URL."""
        until = self._endpoint_blocked_until.get(url)
        if until is None:
            return 0.0
        now = self._ensure_utc(now_utc)
        rem = (until - now).total_seconds()
        if rem <= 0:
            self._endpoint_blocked_until.pop(url, None)
            return 0.0
        return rem

    def _record_endpoint_block(
        self, url: str, status_code: int, now: datetime, retry_after: float | None = None
    ) -> float:
        streak = self._endpoint_block_streak.get(url, 0)
        step = self.block_backoff_steps[min(streak, len(self.block_backoff_steps) - 1)]
        self._endpoint_block_streak[url] = streak + 1
        delay = max(step, float(retry_after)) if retry_after is not None else step
        delay = min(delay, float(self.block_backoff_steps[-1]))
        self._endpoint_blocked_until[url] = now + timedelta(seconds=delay)
        logger.warning(
            "Price ticker endpoint %s returned HTTP %d; backing off for %d min (streak=%d)",
            url,
            status_code,
            int(round(delay / 60.0)),
            streak + 1,
        )
        return delay

    def _record_endpoint_success(self, url: str) -> None:
        self._endpoint_blocked_until.pop(url, None)
        self._endpoint_block_streak.pop(url, None)
        self._incident_logged.discard("all_blocked")
        self._incident_logged.discard("batch")

    def get_cached_quote(
        self,
        token: str | None,
        *,
        now_utc: datetime | None = None,
    ) -> TokenPriceQuote | None:
        """Pure in-memory lookup (ZERO HTTP calls).

        - Stablecoins -> immediate $1.00 quote with is_stable=True.
        - Cached non-stable token -> quote if age < max_stale_seconds (<1h),
          marking is_stale=True if age >= ttl_seconds.
        - Missing / >=1h stale / unknown token -> None (caller hides $ value).
        """
        norm = normalize_reward_token(token)
        if not norm:
            return None
        now = self._ensure_utc(now_utc)
        if norm in STABLECOIN_TOKENS:
            return TokenPriceQuote(
                token=norm,
                symbol=None,
                price_usdt=Decimal("1"),
                fetched_at=now,
                is_stable=True,
                is_stale=False,
            )

        quote = self._quotes.get(norm)
        if quote is None:
            return None

        age = (now - self._ensure_utc(quote.fetched_at)).total_seconds()
        if age >= self.max_stale_seconds:
            return None
        if age >= self.ttl_seconds:
            return TokenPriceQuote(
                token=quote.token,
                symbol=quote.symbol,
                price_usdt=quote.price_usdt,
                fetched_at=quote.fetched_at,
                is_stable=False,
                is_stale=True,
            )
        return quote

    def set_quote(
        self,
        token: str,
        price_usdt: Decimal | str,
        *,
        fetched_at: datetime | None = None,
    ) -> TokenPriceQuote | None:
        """Store a verified Decimal quote (also useful in tests and after direct fetches)."""
        norm = normalize_reward_token(token)
        sym = token_to_usdt_symbol(norm)
        if not norm or sym is None:
            return None
        try:
            dec = price_usdt if isinstance(price_usdt, Decimal) else Decimal(str(price_usdt))
        except (InvalidOperation, TypeError, ValueError):
            return None
        if dec <= 0:
            return None
        ts = self._ensure_utc(fetched_at)
        q = TokenPriceQuote(
            token=norm,
            symbol=sym,
            price_usdt=dec,
            fetched_at=ts,
            is_stable=False,
            is_stale=False,
        )
        prev = self._quotes.get(norm)
        self._quotes[norm] = q
        self._unknown_until.pop(norm, None)
        self._incident_logged.discard(norm)
        if self.cache is not None and (prev is None or prev.price_usdt != q.price_usdt):
            # Invalidate rendered detail cache so users immediately see updated USD estimate
            # (price movement NEVER triggers any user notification!).
            self.cache.event_details.clear()
        return q

    def _is_fresh(self, norm: str, now: datetime) -> bool:
        q = self._quotes.get(norm)
        if q is None:
            return False
        age = (now - self._ensure_utc(q.fetched_at)).total_seconds()
        return 0 <= age < self.ttl_seconds

    def _is_known_unknown(self, norm: str, now: datetime) -> bool:
        until = self._unknown_until.get(norm)
        if until is None:
            return False
        if now >= until:
            self._unknown_until.pop(norm, None)
            return False
        return True

    async def _log_incident_once(
        self,
        incident_key: str,
        message: str,
        *,
        exc: Exception | None = None,
    ) -> None:
        if incident_key in self._incident_logged:
            return
        self._incident_logged.add(incident_key)
        logger.warning("TokenPriceService incident [%s]: %s", incident_key, message)
        if self.error_log is not None:
            try:
                await self.error_log.log(
                    severity="WARNING",
                    component="leaderboard",
                    error_type="TokenPriceFetchError",
                    message=message,
                    exc=exc,
                    bot_action="kept last good price if <1h else hid USD value; token amount still shown",
                )
            except Exception:  # noqa: BLE001
                logger.debug("Could not write TokenPriceFetchError to error_log")

    def _parse_price_item(
        self, item: Any, expected_tokens_by_sym: dict[str, str], now: datetime
    ) -> TokenPriceQuote | None:
        if not isinstance(item, dict):
            return None
        sym = str(item.get("symbol") or "").strip().upper()
        raw_price = item.get("price")
        tok = expected_tokens_by_sym.get(sym)
        if not tok or raw_price is None:
            return None
        try:
            dec = Decimal(str(raw_price).strip())
        except (InvalidOperation, ValueError):
            return None
        if dec <= 0:
            return None
        return self.set_quote(tok, dec, fetched_at=now)

    async def _get_json_with_fallback(
        self, params: dict[str, Any], now: datetime
    ) -> tuple[Any | None, str | None, FetchError | None]:
        """Try primary market-data mirror first, falling back to api.binance.com on error/418/403.

        Skips any endpoint currently in 418/403 long backoff (30-60 min).
        Returns (payload, used_url, last_error).
        """
        if self.http is None:
            return None, None, None

        candidates = [
            u for u in self._endpoints() if self.endpoint_block_remaining(u, now_utc=now) <= 0
        ]
        if not candidates:
            return None, None, None

        last_err: FetchError | None = None
        for url in candidates:
            try:
                payload = await self.http.get_json(
                    url,
                    params=params,
                    bypass_cache=True,
                    raise_on_error=True,
                )
                self._record_endpoint_success(url)
                return payload, url, None
            except FetchError as exc:
                last_err = exc
                if exc.status_code == 400:
                    # Invalid symbol (-1121) is an API data answer, not an endpoint outage
                    self._record_endpoint_success(url)
                    raise
                if exc.status_code in (418, 403):
                    self._record_endpoint_block(
                        url, exc.status_code, now, retry_after=exc.retry_after
                    )
                    continue
                # Transient 429 / 5xx / timeout -> try fallback endpoint once if available
                logger.warning(
                    "Price ticker endpoint %s failed (status=%s): %s",
                    url,
                    exc.status_code,
                    exc,
                )
                continue
            except Exception as exc:  # noqa: BLE001
                last_err = FetchError(f"Unexpected error from {url}: {type(exc).__name__}")
                continue
        return None, None, last_err

    async def _fetch_single_symbol(
        self, tok: str, sym: str, now: datetime
    ) -> TokenPriceQuote | None:
        if self.http is None:
            return None
        try:
            payload, _, last_err = await self._get_json_with_fallback({"symbol": sym}, now)
        except FetchError as exc:
            if exc.status_code == 400:
                self._unknown_until[tok] = now + timedelta(seconds=self.unknown_ttl_seconds)
                logger.info(
                    "Token %s (%s) not listed on Binance Spot ticker (HTTP 400); hiding USD value",
                    tok,
                    sym,
                )
                return None
            await self._log_incident_once(
                tok,
                f"Binance Spot ticker failed for {sym}: {exc}",
                exc=exc,
            )
            return None

        if isinstance(payload, dict):
            q = self._parse_price_item(payload, {sym: tok}, now)
            if q is not None:
                return q
        if last_err is not None:
            await self._log_incident_once(
                tok,
                f"Binance Spot ticker failed for {sym}: {last_err}",
                exc=last_err,
            )
        elif payload is not None:
            await self._log_incident_once(
                tok, f"Binance Spot ticker returned unparseable payload for {sym}"
            )
        return None

    async def refresh_tokens(
        self,
        tokens: Iterable[str | None],
        *,
        force: bool = False,
        now_utc: datetime | None = None,
    ) -> dict[str, TokenPriceQuote]:
        """Refresh USDT prices for non-stable reward tokens (at most 1 batch call per 5-min cycle).

        - Stablecoins are returned immediately without HTTP calls.
        - Fresh cached tokens (<5m) are reused without HTTP calls unless force=True.
        - If all endpoints are in 418/403 long backoff (30-60m), makes 0 HTTP calls and
          serves <1h stale quotes if available (or hides $ once >=1h).
        - If a batch call returns HTTP 400 (because one symbol in the batch is unlisted),
          falls back once to per-symbol calls and negative-caches unlisted symbols for 1h.
        """
        now = self._ensure_utc(now_utc)
        results: dict[str, TokenPriceQuote] = {}
        to_fetch: dict[str, str] = {}  # sym -> norm_token

        for raw in tokens:
            norm = normalize_reward_token(raw)
            if not norm:
                continue
            if norm in STABLECOIN_TOKENS:
                q = self.get_cached_quote(norm, now_utc=now)
                if q is not None:
                    results[norm] = q
                continue
            sym = token_to_usdt_symbol(norm)
            if sym is None:
                continue
            if not force and self._is_fresh(norm, now):
                q = self.get_cached_quote(norm, now_utc=now)
                if q is not None:
                    results[norm] = q
                continue
            if not force and self._is_known_unknown(norm, now):
                continue
            to_fetch[sym] = norm

        if not to_fetch or self.http is None:
            for sym, tok in to_fetch.items():
                fallback_q = self.get_cached_quote(tok, now_utc=now)
                if fallback_q is not None:
                    results[tok] = fallback_q
            return results

        # Respect 418/403 long backoff across all endpoints (do NOT probe every 5 min into a block)
        available = [
            u for u in self._endpoints() if self.endpoint_block_remaining(u, now_utc=now) <= 0
        ]
        if not available:
            for sym, tok in to_fetch.items():
                stale_q = self.get_cached_quote(tok, now_utc=now)
                if stale_q is not None:
                    results[tok] = stale_q
            return results

        if len(to_fetch) == 1:
            sym, tok = next(iter(to_fetch.items()))
            q = await self._fetch_single_symbol(tok, sym, now)
            if q is not None:
                results[tok] = q
            else:
                stale_q = self.get_cached_quote(tok, now_utc=now)
                if stale_q is not None:
                    results[tok] = stale_q
            return results

        # Batch fetch: 1 tiny HTTP call for all needed symbols (primary mirror -> fallback)
        sym_list = sorted(to_fetch.keys())
        batch_param = json.dumps(sym_list, separators=(",", ":"))
        try:
            payload, _, last_err = await self._get_json_with_fallback(
                {"symbols": batch_param}, now
            )
            if isinstance(payload, list):
                for item in payload:
                    q = self._parse_price_item(item, to_fetch, now)
                    if q is not None:
                        results[q.token] = q
                for sym, tok in to_fetch.items():
                    if tok not in results:
                        stale_q = self.get_cached_quote(tok, now_utc=now)
                        if stale_q is not None:
                            results[tok] = stale_q
                return results
            if last_err is not None:
                key = (
                    "all_blocked"
                    if last_err.status_code in (418, 403)
                    else "batch"
                )
                await self._log_incident_once(
                    key,
                    f"Binance Spot batch ticker failed for {len(sym_list)} symbol(s): {last_err}",
                    exc=last_err,
                )
            elif payload is not None:
                await self._log_incident_once(
                    "batch", "Binance Spot batch ticker returned unexpected non-list payload"
                )
        except FetchError as exc:
            if exc.status_code == 400:
                # At least one symbol in batch is unlisted on Spot; probe individually once
                # so unlisted symbols get negative-cached for 1h and future cycles batch cleanly.
                for sym, tok in to_fetch.items():
                    q = await self._fetch_single_symbol(tok, sym, now)
                    if q is not None:
                        results[tok] = q
                    else:
                        stale_q = self.get_cached_quote(tok, now_utc=now)
                        if stale_q is not None:
                            results[tok] = stale_q
                return results
            await self._log_incident_once(
                "batch",
                f"Binance Spot batch ticker failed for {len(sym_list)} symbol(s): {exc}",
                exc=exc,
            )

        # Fallback to <1h stale quotes if available
        for sym, tok in to_fetch.items():
            if tok not in results:
                stale_q = self.get_cached_quote(tok, now_utc=now)
                if stale_q is not None:
                    results[tok] = stale_q
        return results

    def status_summary(self, now_utc: datetime | None = None) -> dict[str, Any]:
        """Secret-free status snapshot for diagnostics."""
        now = self._ensure_utc(now_utc)
        out: dict[str, Any] = {}
        for tok, q in sorted(self._quotes.items()):
            age = int(max(0, (now - self._ensure_utc(q.fetched_at)).total_seconds()))
            out[tok] = {
                "symbol": q.symbol,
                "price_usdt": format(q.price_usdt, "f"),
                "fetched_at_utc": self._ensure_utc(q.fetched_at).isoformat(),
                "age_seconds": age,
                "usable": age < self.max_stale_seconds,
            }
        return out
