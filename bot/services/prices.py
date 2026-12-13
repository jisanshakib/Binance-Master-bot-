"""Read-only Binance Spot public ticker price service (no API key, 5-min shared cache).

- Uses ONLY official Binance Spot public endpoint:
    GET https://api.binance.com/api/v3/ticker/price?symbol=<TOKEN>USDT
    (or batch ?symbols=["BNBUSDT","SENTUSDT"] when multiple tokens are needed).
- All math uses Decimal; never invents prices.
- User taps NEVER trigger HTTP price calls (pure in-memory reads via get_cached_quote()).
- Background refresh aligns with the 5-minute leaderboard probe cycle (1 call per cycle).
- On failure: keeps last good price with its fetched_at if <1h old; hides $ value if >=1h old;
  logs ErrorLog once per incident.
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

SPOT_TICKER_PRICE_URL = "https://api.binance.com/api/v3/ticker/price"

DEFAULT_PRICE_TTL_SECONDS = 300.0      # 5 minutes (aligned with leaderboard probe cycle)
MAX_STALE_SECONDS = 3600.0             # Keep last price with timestamp if <1h; hide $ if >=1h
UNKNOWN_SYMBOL_TTL_SECONDS = 3600.0    # Negative cache for HTTP 400 unlisted symbols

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
        ttl_seconds: float = DEFAULT_PRICE_TTL_SECONDS,
        max_stale_seconds: float = MAX_STALE_SECONDS,
        unknown_ttl_seconds: float = UNKNOWN_SYMBOL_TTL_SECONDS,
        error_log: Any | None = None,
        cache: Any | None = None,
    ) -> None:
        self.http = http_client
        self.ttl_seconds = max(30.0, float(ttl_seconds))
        self.max_stale_seconds = max(self.ttl_seconds, float(max_stale_seconds))
        self.unknown_ttl_seconds = max(60.0, float(unknown_ttl_seconds))
        self.error_log = error_log
        self.cache = cache

        self._quotes: dict[str, TokenPriceQuote] = {}
        self._unknown_until: dict[str, datetime] = {}
        self._incident_logged: set[str] = set()

    @staticmethod
    def _ensure_utc(dt: datetime | None) -> datetime:
        if dt is None:
            return datetime.now(timezone.utc)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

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

    async def _fetch_single_symbol(
        self, tok: str, sym: str, now: datetime
    ) -> TokenPriceQuote | None:
        if self.http is None:
            return None
        try:
            payload = await self.http.get_json(
                SPOT_TICKER_PRICE_URL,
                params={"symbol": sym},
                bypass_cache=True,
                raise_on_error=True,
            )
        except FetchError as exc:
            if exc.status_code == 400:
                # Confirmed unlisted Spot symbol (e.g. Alpha-only token like STRN) — negative-cache 1h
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
        except Exception as exc:  # noqa: BLE001
            await self._log_incident_once(
                tok,
                f"Unexpected error fetching Binance Spot ticker for {sym}: {type(exc).__name__}",
                exc=exc,
            )
            return None

        if isinstance(payload, dict):
            q = self._parse_price_item(payload, {sym: tok}, now)
            if q is not None:
                return q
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

        # Batch fetch: 1 tiny HTTP call for all needed symbols
        sym_list = sorted(to_fetch.keys())
        batch_param = json.dumps(sym_list, separators=(",", ":"))
        try:
            payload = await self.http.get_json(
                SPOT_TICKER_PRICE_URL,
                params={"symbols": batch_param},
                bypass_cache=True,
                raise_on_error=True,
            )
            if isinstance(payload, list):
                self._incident_logged.discard("batch")
                for item in payload:
                    q = self._parse_price_item(item, to_fetch, now)
                    if q is not None:
                        results[q.token] = q
                # Any requested symbol absent from valid batch response -> keep stale if <1h
                for sym, tok in to_fetch.items():
                    if tok not in results:
                        stale_q = self.get_cached_quote(tok, now_utc=now)
                        if stale_q is not None:
                            results[tok] = stale_q
                return results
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
        except Exception as exc:  # noqa: BLE001
            await self._log_incident_once(
                "batch",
                f"Unexpected error on Binance Spot batch ticker: {type(exc).__name__}",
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
