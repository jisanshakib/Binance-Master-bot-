"""Read-only public token USDT price service (5–10 min shared cache, multi-exchange fallback).

Ordered public sources (all read-only, honest UA, no evasion/proxy rotation):
  1. Binance GCP Spot:    https://api-gcp.binance.com/api/v3/ticker/price
  2. OKX Spot:            https://www.okx.com/api/v5/market/ticker?instId=<TOKEN>-USDT
  3. Bybit Spot:          https://api.bybit.com/v5/market/tickers?category=spot&symbol=<TOKEN>USDT
  4. Kraken Spot:         https://api.kraken.com/0/public/Ticker?pair=<PAIR>
  5. Coinbase Spot:       https://api.exchange.coinbase.com/products/<TOKEN>-USD/ticker
  6. Binance Futures:     https://fapi.binance.com/fapi/v1/ticker/price  (mark approx, labeled in Admin)
  7. CoinGecko:           https://api.coingecko.com/api/v3/simple/price
     (optional free COINGECKO_API_KEY via x-cg-demo-api-key header, never logged; keyless works too)

Behavior:
  - Pure Decimal math; never invents prices.
  - Stablecoins (USDT/USDC/FDUSD/etc.) short-circuit to $1 with 0 HTTP calls.
  - User taps NEVER trigger HTTP calls (pure in-memory reads via get_cached_quote()).
  - Unlisted token on a source is NOT an error incident: negative-cached 1h for that source
    and transparently falls through to the next source.
  - On HTTP 418/403: rest that endpoint for 60 min; on HTTP 429: rest 15 min (or Retry-After).
  - On total failure: keep last good price with original timestamp if <1h old; hide $ if >=1h old;
    log ErrorLog once per incident.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable
from urllib.parse import urlparse

import httpx

from bot.checkers.http_client import FetchError, HONEST_USER_AGENT, OfficialBinanceClient

logger = logging.getLogger(__name__)

SPOT_TICKER_GCP_URL = "https://api-gcp.binance.com/api/v3/ticker/price"
OKX_TICKER_URL = "https://www.okx.com/api/v5/market/ticker"
BYBIT_TICKER_URL = "https://api.bybit.com/v5/market/tickers"
KRAKEN_TICKER_URL = "https://api.kraken.com/0/public/Ticker"
COINBASE_TICKER_BASE_URL = "https://api.exchange.coinbase.com/products"
FUTURES_TICKER_URL = "https://fapi.binance.com/fapi/v1/ticker/price"
COINGECKO_SIMPLE_PRICE_URL = "https://api.coingecko.com/api/v3/simple/price"

# Backwards-compatible aliases
SPOT_TICKER_PRIMARY_URL = SPOT_TICKER_GCP_URL
SPOT_TICKER_FALLBACK_URL = FUTURES_TICKER_URL
SPOT_TICKER_PRICE_URL = SPOT_TICKER_GCP_URL

SOURCE_BINANCE_GCP = "binance_gcp"
SOURCE_OKX = "okx"
SOURCE_BYBIT = "bybit"
SOURCE_KRAKEN = "kraken"
SOURCE_COINBASE = "coinbase"
SOURCE_BINANCE_FUTURES = "binance_futures"
SOURCE_COINGECKO = "coingecko"
SOURCE_STABLECOIN = "stablecoin"

ALL_PUBLIC_SOURCES: tuple[str, ...] = (
    SOURCE_BINANCE_GCP,
    SOURCE_OKX,
    SOURCE_BYBIT,
    SOURCE_KRAKEN,
    SOURCE_COINBASE,
    SOURCE_BINANCE_FUTURES,
    SOURCE_COINGECKO,
)

PRICE_SOURCE_LABELS: dict[str, str] = {
    SOURCE_BINANCE_GCP: "Binance GCP Spot",
    SOURCE_OKX: "OKX Spot",
    SOURCE_BYBIT: "Bybit Spot",
    SOURCE_KRAKEN: "Kraken Spot",
    SOURCE_COINBASE: "Coinbase Spot",
    SOURCE_BINANCE_FUTURES: "Binance Futures (approx)",
    SOURCE_COINGECKO: "CoinGecko",
    SOURCE_STABLECOIN: "Stablecoin ($1)",
}

ALLOWED_EXTERNAL_PRICE_HOSTS: frozenset[str] = frozenset(
    {
        "www.okx.com",
        "api.bybit.com",
        "api.kraken.com",
        "api.exchange.coinbase.com",
        "api.coingecko.com",
    }
)

DEFAULT_PRICE_TTL_SECONDS = 300.0        # 5 minutes for exchange spot tickers
COINGECKO_PRICE_TTL_SECONDS = 600.0      # 10 minutes for CoinGecko public API
MAX_STALE_SECONDS = 3600.0               # Keep last price with timestamp if <1h; hide $ if >=1h
UNKNOWN_SYMBOL_TTL_SECONDS = 3600.0      # Negative cache for unlisted symbols per source
BLOCK_BACKOFF_SECONDS = 3600.0           # Rest blocked endpoint 60 min after HTTP 418 / 403
RATE_LIMIT_429_BACKOFF_SECONDS = 900.0   # 15 min polite backoff on HTTP 429
PUBLIC_MAX_RESPONSE_BYTES = 256 * 1024

# Stablecoins whose 1 token == $1 USD (no external ticker call required)
STABLECOIN_TOKENS: frozenset[str] = frozenset(
    {"USDT", "USDC", "FDUSD", "BUSD", "TUSD", "USDP", "DAI", "USD", "USDE"}
)

# Kraken ticker symbol aliases (e.g. BTC -> XBT, DOGE -> XDG; BNB -> BNBUSD, SENT -> SENTUSD)
KRAKEN_SYMBOL_MAP: dict[str, str] = {
    "BTC": "XBT",
    "DOGE": "XDG",
}

# Verified CoinGecko coin IDs (unknown/unmapped tokens cleanly return None -> hide $, never guess)
COINGECKO_IDS_BY_TOKEN: dict[str, str] = {
    "BNB": "binancecoin",
    "SENT": "sentient",
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "SOL": "solana",
    "XRP": "ripple",
    "DOGE": "dogecoin",
    "ADA": "cardano",
    "TRX": "tron",
    "TON": "the-open-network",
    "SUI": "sui",
    "AVAX": "avalanche-2",
    "LINK": "chainlink",
    "LTC": "litecoin",
    "DOT": "polkadot",
    "NEAR": "near",
    "ARB": "arbitrum",
    "OP": "optimism",
    "APT": "aptos",
    "ALGO": "algorand",
    "STRK": "starknet",
    "POL": "polygon-ecosystem-token",
    "MATIC": "polygon-ecosystem-token",
}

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


def token_to_kraken_pair(token: str | None) -> str | None:
    """Map a verified non-stable token symbol to Kraken '<BASE>USD' pair (e.g. BNBUSD, XBTUSD)."""
    norm = normalize_reward_token(token)
    if not norm or norm in STABLECOIN_TOKENS or not _TOKEN_RE.match(norm):
        return None
    base = KRAKEN_SYMBOL_MAP.get(norm, norm)
    return f"{base}USD"


def token_to_coingecko_id(token: str | None) -> str | None:
    """Map a known non-stable token symbol to its verified CoinGecko ID, or None if unknown."""
    norm = normalize_reward_token(token)
    if not norm or norm in STABLECOIN_TOKENS:
        return None
    return COINGECKO_IDS_BY_TOKEN.get(norm)


def format_price_source_label(source: str | None) -> str:
    """Human-readable label for a price source key."""
    if not source:
        return "unknown"
    return PRICE_SOURCE_LABELS.get(source, str(source))


def _parse_positive_decimal(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    try:
        dec = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return dec if dec > 0 else None


# ------------------------------------------------------------------
# Pure exchange ticker response parsers: return (Decimal | None, is_unlisted)
# ------------------------------------------------------------------
def parse_okx_ticker(payload: Any) -> tuple[Decimal | None, bool]:
    """Parse OKX /api/v5/market/ticker JSON -> (price_dec, is_unlisted)."""
    if not isinstance(payload, dict):
        return None, False
    code = str(payload.get("code") or "")
    if code == "51001":
        return None, True
    if code != "0":
        return None, False
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        return None, True
    first = data[0]
    if not isinstance(first, dict):
        return None, False
    return _parse_positive_decimal(first.get("last")), False


def parse_bybit_ticker(payload: Any) -> tuple[Decimal | None, bool]:
    """Parse Bybit /v5/market/tickers JSON -> (price_dec, is_unlisted)."""
    if not isinstance(payload, dict):
        return None, False
    ret_code = payload.get("retCode")
    if ret_code == 10001:
        return None, True
    if ret_code != 0:
        return None, False
    result = payload.get("result")
    items = result.get("list") if isinstance(result, dict) else None
    if not isinstance(items, list) or not items:
        return None, True
    first = items[0]
    if not isinstance(first, dict):
        return None, False
    return _parse_positive_decimal(first.get("lastPrice")), False


def parse_kraken_ticker(payload: Any) -> tuple[Decimal | None, bool]:
    """Parse Kraken /0/public/Ticker JSON -> (price_dec, is_unlisted)."""
    if not isinstance(payload, dict):
        return None, False
    errs = payload.get("error")
    if isinstance(errs, list) and errs:
        joined = " ".join(str(e) for e in errs).lower()
        if "unknown asset pair" in joined or "invalid arguments" in joined:
            return None, True
        return None, False
    result = payload.get("result")
    if not isinstance(result, dict) or not result:
        return None, True
    entry = next(iter(result.values()))
    if not isinstance(entry, dict):
        return None, False
    last_arr = entry.get("c")
    if isinstance(last_arr, list) and last_arr:
        return _parse_positive_decimal(last_arr[0]), False
    return None, False


def parse_coinbase_ticker(payload: Any) -> tuple[Decimal | None, bool]:
    """Parse Coinbase /products/<PAIR>/ticker JSON -> (price_dec, is_unlisted)."""
    if not isinstance(payload, dict):
        return None, False
    msg = str(payload.get("message") or "").lower()
    if "notfound" in msg or "not found" in msg:
        return None, True
    return _parse_positive_decimal(payload.get("price")), False


@dataclass(frozen=True)
class TokenPriceQuote:
    """Cached USDT/USD price for a single reward token (Decimal only)."""

    token: str
    symbol: str | None
    price_usdt: Decimal
    fetched_at: datetime
    is_stable: bool = False
    is_stale: bool = False
    source: str = ""


class TokenPriceService:
    """Shared 5–10 min price cache with ordered multi-exchange fallback & per-source backoff."""

    def __init__(
        self,
        http_client: OfficialBinanceClient | None,
        *,
        gcp_url: str = SPOT_TICKER_GCP_URL,
        okx_url: str | None = OKX_TICKER_URL,
        bybit_url: str | None = BYBIT_TICKER_URL,
        kraken_url: str | None = KRAKEN_TICKER_URL,
        coinbase_base_url: str | None = COINBASE_TICKER_BASE_URL,
        futures_url: str | None = FUTURES_TICKER_URL,
        coingecko_url: str | None = COINGECKO_SIMPLE_PRICE_URL,
        coingecko_api_key: str = "",
        public_http_client: httpx.AsyncClient | None = None,
        coingecko_http_client: httpx.AsyncClient | None = None,
        ttl_seconds: float = DEFAULT_PRICE_TTL_SECONDS,
        coingecko_ttl_seconds: float = COINGECKO_PRICE_TTL_SECONDS,
        max_stale_seconds: float = MAX_STALE_SECONDS,
        unknown_ttl_seconds: float = UNKNOWN_SYMBOL_TTL_SECONDS,
        block_backoff_seconds: float = BLOCK_BACKOFF_SECONDS,
        error_log: Any | None = None,
        cache: Any | None = None,
    ) -> None:
        self.http = http_client
        self.gcp_url = gcp_url
        self.okx_url = okx_url
        self.bybit_url = bybit_url
        self.kraken_url = kraken_url
        self.coinbase_base_url = coinbase_base_url
        self.futures_url = futures_url
        self.coingecko_url = coingecko_url
        self._coingecko_api_key = (coingecko_api_key or "").strip()

        shared_ext = public_http_client or coingecko_http_client
        self._owns_ext_client = shared_ext is None
        self._ext_client = shared_ext or httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=False,
            headers={
                "User-Agent": HONEST_USER_AGENT,
                "Accept": "application/json",
            },
        )
        # Keep separate cg client if both were explicitly passed by tests
        self._cg_client = coingecko_http_client or self._ext_client

        self.ttl_seconds = max(30.0, float(ttl_seconds))
        self.coingecko_ttl_seconds = max(self.ttl_seconds, float(coingecko_ttl_seconds))
        self.max_stale_seconds = max(self.coingecko_ttl_seconds, float(max_stale_seconds))
        self.unknown_ttl_seconds = max(60.0, float(unknown_ttl_seconds))
        self.block_backoff_seconds = max(60.0, float(block_backoff_seconds))
        self.error_log = error_log
        self.cache = cache

        self._quotes: dict[str, TokenPriceQuote] = {}
        self._unknown_until: dict[tuple[str, str], datetime] = {}  # (source, token) -> until
        self._incident_logged: set[str] = set()
        self._source_blocked_until: dict[str, datetime] = {}
        self._source_last_status: dict[str, str] = {}
        self._refresh_lock = asyncio.Lock()
        self.last_success_source: str | None = None
        self.last_success_at: datetime | None = None

    def _prune_memory(self, now: datetime) -> None:
        """Keep in-memory quotes, unknown negative cache, and incident sets strictly bounded."""
        if len(self._quotes) > 512:
            expired_q = [
                tok
                for tok, q in self._quotes.items()
                if (now - self._ensure_utc(q.fetched_at)).total_seconds() >= self.max_stale_seconds
            ]
            for tok in expired_q:
                self._quotes.pop(tok, None)
            if len(self._quotes) > 512:
                oldest = sorted(
                    self._quotes.items(), key=lambda kv: self._ensure_utc(kv[1].fetched_at)
                )
                for tok, _ in oldest[: len(self._quotes) - 384]:
                    self._quotes.pop(tok, None)
        if len(self._unknown_until) > 2048:
            expired_u = [k for k, until in self._unknown_until.items() if now >= until]
            for k in expired_u:
                self._unknown_until.pop(k, None)
            if len(self._unknown_until) > 2048:
                oldest_u = sorted(self._unknown_until.items(), key=lambda kv: kv[1])
                for k, _ in oldest_u[: len(self._unknown_until) - 1536]:
                    self._unknown_until.pop(k, None)
        if len(self._incident_logged) > 512:
            self._incident_logged.clear()

    async def close(self) -> None:
        if self._owns_ext_client and self._ext_client is not None:
            await self._ext_client.aclose()

    @staticmethod
    def _ensure_utc(dt: datetime | None) -> datetime:
        if dt is None:
            return datetime.now(timezone.utc)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _validate_external_url(url: str) -> None:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or host not in ALLOWED_EXTERNAL_PRICE_HOSTS
        ):
            raise ValueError(f"Blocked non-allowlisted price host: {host}")

    def _effective_ttl(self, quote: TokenPriceQuote) -> float:
        if quote.source == SOURCE_COINGECKO:
            return self.coingecko_ttl_seconds
        return self.ttl_seconds

    def source_block_remaining(
        self, source: str, *, now_utc: datetime | None = None
    ) -> float:
        """Seconds remaining in 60-min 418/403 (or 15-min 429) rest window for a named source."""
        until = self._source_blocked_until.get(source)
        if until is None:
            return 0.0
        now = self._ensure_utc(now_utc)
        rem = (until - now).total_seconds()
        if rem <= 0:
            self._source_blocked_until.pop(source, None)
            return 0.0
        return rem

    def _record_source_block(
        self,
        source: str,
        status_code: int,
        now: datetime,
        *,
        duration_seconds: float | None = None,
        retry_after: float | None = None,
    ) -> float:
        base = self.block_backoff_seconds if duration_seconds is None else float(duration_seconds)
        delay = max(base, float(retry_after)) if retry_after is not None else base
        self._source_blocked_until[source] = now + timedelta(seconds=delay)
        self._source_last_status[source] = f"blocked_http_{status_code}"
        logger.warning(
            "Price source %s returned HTTP %d; resting for %d min",
            source,
            status_code,
            int(round(delay / 60.0)),
        )
        return delay

    def _record_source_success(self, source: str, now: datetime) -> None:
        self._source_blocked_until.pop(source, None)
        self._source_last_status[source] = "ok"
        self.last_success_source = source
        self.last_success_at = now
        self._incident_logged.discard("all_failed")
        self._incident_logged.discard(source)

    def _redact_key(self, text: str) -> str:
        if self._coingecko_api_key and self._coingecko_api_key in text:
            return text.replace(self._coingecko_api_key, "[REDACTED]")
        return text

    def get_cached_quote(
        self,
        token: str | None,
        *,
        now_utc: datetime | None = None,
    ) -> TokenPriceQuote | None:
        """Pure in-memory lookup (ZERO HTTP calls).

        - Stablecoins -> immediate $1.00 quote with is_stable=True.
        - Cached non-stable token -> quote if age < max_stale_seconds (<1h),
          marking is_stale=True if age >= source TTL (5m exchanges / 10m CoinGecko).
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
                source=SOURCE_STABLECOIN,
            )

        quote = self._quotes.get(norm)
        if quote is None:
            return None

        age = (now - self._ensure_utc(quote.fetched_at)).total_seconds()
        if age >= self.max_stale_seconds:
            return None
        if age >= self._effective_ttl(quote):
            return TokenPriceQuote(
                token=quote.token,
                symbol=quote.symbol,
                price_usdt=quote.price_usdt,
                fetched_at=quote.fetched_at,
                is_stable=False,
                is_stale=True,
                source=quote.source,
            )
        return quote

    def set_quote(
        self,
        token: str,
        price_usdt: Decimal | str,
        *,
        fetched_at: datetime | None = None,
        source: str = SOURCE_BINANCE_GCP,
    ) -> TokenPriceQuote | None:
        """Store a verified Decimal quote (also useful in tests and after direct fetches)."""
        norm = normalize_reward_token(token)
        sym = token_to_usdt_symbol(norm)
        if not norm or sym is None:
            return None
        dec = _parse_positive_decimal(price_usdt)
        if dec is None:
            return None
        ts = self._ensure_utc(fetched_at)
        q = TokenPriceQuote(
            token=norm,
            symbol=sym,
            price_usdt=dec,
            fetched_at=ts,
            is_stable=False,
            is_stale=False,
            source=source,
        )
        prev = self._quotes.get(norm)
        self._quotes[norm] = q
        self._unknown_until.pop((source, norm), None)
        self._incident_logged.discard(norm)
        self._prune_memory(ts)
        if self.cache is not None and (prev is None or prev.price_usdt != q.price_usdt):
            self.cache.event_details.clear()
        return q

    def _is_fresh(self, norm: str, now: datetime) -> bool:
        q = self._quotes.get(norm)
        if q is None:
            return False
        age = (now - self._ensure_utc(q.fetched_at)).total_seconds()
        return 0 <= age < self._effective_ttl(q)

    def _is_known_unknown(self, source: str, norm: str, now: datetime) -> bool:
        until = self._unknown_until.get((source, norm))
        if until is None:
            return False
        if now >= until:
            self._unknown_until.pop((source, norm), None)
            return False
        return True

    def _mark_unknown(self, source: str, norm: str, now: datetime) -> None:
        self._unknown_until[(source, norm)] = now + timedelta(seconds=self.unknown_ttl_seconds)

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
        safe_msg = self._redact_key(message)
        logger.warning("TokenPriceService incident [%s]: %s", incident_key, safe_msg)
        if self.error_log is not None:
            try:
                await self.error_log.log(
                    severity="WARNING",
                    component="leaderboard",
                    error_type="TokenPriceFetchError",
                    message=safe_msg,
                    exc=exc,
                    bot_action="kept last good price if <1h else hid USD value; token amount still shown",
                )
            except Exception:  # noqa: BLE001
                logger.debug("Could not write TokenPriceFetchError to error_log")

    def _parse_binance_item(
        self, item: Any, expected_tokens_by_sym: dict[str, str], source: str, now: datetime
    ) -> TokenPriceQuote | None:
        if not isinstance(item, dict):
            return None
        sym = str(item.get("symbol") or "").strip().upper()
        tok = expected_tokens_by_sym.get(sym)
        if not tok:
            return None
        dec = _parse_positive_decimal(item.get("price"))
        if dec is None:
            return None
        return self.set_quote(tok, dec, fetched_at=now, source=source)

    async def _public_get_json(
        self,
        source: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        client: httpx.AsyncClient | None = None,
        now: datetime,
    ) -> tuple[int, Any | None, str | None]:
        """Polite read-only GET against an allowlisted public exchange/aggregator host.

        Returns (status_code, parsed_json_or_none, error_summary_or_none).
        Handles 403/418 (60m rest) and 429 (15m rest or Retry-After) cleanly.
        """
        self._validate_external_url(url)
        eff_client = client or self._ext_client
        if eff_client is None:
            return 0, None, None
        try:
            resp = await eff_client.get(url, params=params, headers=headers)
        except Exception as exc:  # noqa: BLE001
            self._source_last_status[source] = "error_net"
            return 0, None, f"{source} error: {self._redact_key(type(exc).__name__)}"

        status = resp.status_code
        if status in (418, 403):
            ra_raw = resp.headers.get("Retry-After")
            ra_val = float(ra_raw) if ra_raw and ra_raw.strip().isdigit() else None
            self._record_source_block(source, status, now, retry_after=ra_val)
            return status, None, f"{source} HTTP {status}"
        if status == 429:
            ra_raw = resp.headers.get("Retry-After")
            ra_val = float(ra_raw) if ra_raw and ra_raw.strip().isdigit() else None
            self._record_source_block(
                source,
                429,
                now,
                duration_seconds=RATE_LIMIT_429_BACKOFF_SECONDS,
                retry_after=ra_val,
            )
            return status, None, f"{source} HTTP 429"
        if status in (400, 404):
            # May indicate unlisted pair/symbol — parse JSON body if present, let caller decide
            try:
                return status, resp.json(), None
            except ValueError:
                return status, None, None
        if status != 200:
            self._source_last_status[source] = f"error_{status}"
            return status, None, f"{source} HTTP {status}"
        if len(resp.content) > PUBLIC_MAX_RESPONSE_BYTES:
            return status, None, f"{source} response exceeded size cap"
        try:
            return status, resp.json(), None
        except ValueError:
            return status, None, f"{source} invalid JSON"

    # ------------------------------------------------------------------
    # Source 1: Binance GCP Spot mirror
    # ------------------------------------------------------------------
    async def _try_binance_gcp(
        self, to_fetch: dict[str, str], now: datetime
    ) -> tuple[dict[str, TokenPriceQuote], str | None]:
        if self.http is None or not self.gcp_url:
            return {}, None
        if self.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=now) > 0:
            return {}, None

        eligible = {
            sym: tok
            for sym, tok in to_fetch.items()
            if not self._is_known_unknown(SOURCE_BINANCE_GCP, tok, now)
        }
        if not eligible:
            return {}, None

        fetched: dict[str, TokenPriceQuote] = {}

        async def _single(sym: str, tok: str) -> str | None:
            try:
                payload = await self.http.get_json(
                    self.gcp_url,
                    params={"symbol": sym},
                    bypass_cache=True,
                    raise_on_error=True,
                )
            except FetchError as exc:
                if exc.status_code == 400:
                    self._mark_unknown(SOURCE_BINANCE_GCP, tok, now)
                    return None
                if exc.status_code == 429:
                    self._record_source_block(
                        SOURCE_BINANCE_GCP,
                        429,
                        now,
                        duration_seconds=RATE_LIMIT_429_BACKOFF_SECONDS,
                        retry_after=exc.retry_after,
                    )
                    return "gcp HTTP 429"
                if exc.status_code in (418, 403):
                    self._record_source_block(
                        SOURCE_BINANCE_GCP, exc.status_code, now, retry_after=exc.retry_after
                    )
                    return f"gcp HTTP {exc.status_code}"
                self._source_last_status[SOURCE_BINANCE_GCP] = f"error_{exc.status_code or 'net'}"
                return f"gcp error: {exc}"
            except Exception as exc:  # noqa: BLE001
                self._source_last_status[SOURCE_BINANCE_GCP] = "error_net"
                return f"gcp error: {type(exc).__name__}"

            if isinstance(payload, dict):
                q = self._parse_binance_item(payload, {sym: tok}, SOURCE_BINANCE_GCP, now)
                if q is not None:
                    fetched[q.token] = q
                    self._record_source_success(SOURCE_BINANCE_GCP, now)
            return None

        if len(eligible) == 1:
            sym, tok = next(iter(eligible.items()))
            err = await _single(sym, tok)
            return fetched, err

        sym_list = sorted(eligible.keys())
        batch_param = json.dumps(sym_list, separators=(",", ":"))
        try:
            payload = await self.http.get_json(
                self.gcp_url,
                params={"symbols": batch_param},
                bypass_cache=True,
                raise_on_error=True,
            )
            if isinstance(payload, list):
                for item in payload:
                    q = self._parse_binance_item(item, eligible, SOURCE_BINANCE_GCP, now)
                    if q is not None:
                        fetched[q.token] = q
                if fetched:
                    self._record_source_success(SOURCE_BINANCE_GCP, now)
                return fetched, None
            return fetched, "gcp returned non-list batch payload"
        except FetchError as exc:
            if exc.status_code == 400:
                last_err: str | None = None
                for sym, tok in eligible.items():
                    if self.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=now) > 0:
                        break
                    err = await _single(sym, tok)
                    if err:
                        last_err = err
                return fetched, last_err
            if exc.status_code == 429:
                self._record_source_block(
                    SOURCE_BINANCE_GCP,
                    429,
                    now,
                    duration_seconds=RATE_LIMIT_429_BACKOFF_SECONDS,
                    retry_after=exc.retry_after,
                )
                return fetched, "gcp HTTP 429"
            if exc.status_code in (418, 403):
                self._record_source_block(
                    SOURCE_BINANCE_GCP, exc.status_code, now, retry_after=exc.retry_after
                )
                return fetched, f"gcp HTTP {exc.status_code}"
            self._source_last_status[SOURCE_BINANCE_GCP] = f"error_{exc.status_code or 'net'}"
            return fetched, f"gcp error: {exc}"
        except Exception as exc:  # noqa: BLE001
            self._source_last_status[SOURCE_BINANCE_GCP] = "error_net"
            return fetched, f"gcp error: {type(exc).__name__}"

    # ------------------------------------------------------------------
    # Source 2: OKX public Spot ticker
    # ------------------------------------------------------------------
    async def _try_okx(
        self, to_fetch: dict[str, str], now: datetime
    ) -> tuple[dict[str, TokenPriceQuote], str | None]:
        if not self.okx_url or self.source_block_remaining(SOURCE_OKX, now_utc=now) > 0:
            return {}, None
        fetched: dict[str, TokenPriceQuote] = {}
        last_err: str | None = None
        for tok in sorted(set(to_fetch.values())):
            if self._is_known_unknown(SOURCE_OKX, tok, now):
                continue
            if self.source_block_remaining(SOURCE_OKX, now_utc=now) > 0:
                break
            status, payload, err = await self._public_get_json(
                SOURCE_OKX, self.okx_url, params={"instId": f"{tok}-USDT"}, now=now
            )
            if err:
                last_err = err
                if status in (403, 418, 429):
                    break
                continue
            price, unlisted = parse_okx_ticker(payload)
            if unlisted or status in (400, 404):
                self._mark_unknown(SOURCE_OKX, tok, now)
                continue
            if price is not None:
                q = self.set_quote(tok, price, fetched_at=now, source=SOURCE_OKX)
                if q is not None:
                    fetched[q.token] = q
                    self._record_source_success(SOURCE_OKX, now)
        return fetched, last_err

    # ------------------------------------------------------------------
    # Source 3: Bybit public Spot ticker
    # ------------------------------------------------------------------
    async def _try_bybit(
        self, to_fetch: dict[str, str], now: datetime
    ) -> tuple[dict[str, TokenPriceQuote], str | None]:
        if not self.bybit_url or self.source_block_remaining(SOURCE_BYBIT, now_utc=now) > 0:
            return {}, None
        fetched: dict[str, TokenPriceQuote] = {}
        last_err: str | None = None
        for sym, tok in sorted(to_fetch.items()):
            if self._is_known_unknown(SOURCE_BYBIT, tok, now):
                continue
            if self.source_block_remaining(SOURCE_BYBIT, now_utc=now) > 0:
                break
            status, payload, err = await self._public_get_json(
                SOURCE_BYBIT,
                self.bybit_url,
                params={"category": "spot", "symbol": sym},
                now=now,
            )
            if err:
                last_err = err
                if status in (403, 418, 429):
                    break
                continue
            price, unlisted = parse_bybit_ticker(payload)
            if unlisted or status in (400, 404):
                self._mark_unknown(SOURCE_BYBIT, tok, now)
                continue
            if price is not None:
                q = self.set_quote(tok, price, fetched_at=now, source=SOURCE_BYBIT)
                if q is not None:
                    fetched[q.token] = q
                    self._record_source_success(SOURCE_BYBIT, now)
        return fetched, last_err

    # ------------------------------------------------------------------
    # Source 4: Kraken public Spot ticker
    # ------------------------------------------------------------------
    async def _try_kraken(
        self, to_fetch: dict[str, str], now: datetime
    ) -> tuple[dict[str, TokenPriceQuote], str | None]:
        if not self.kraken_url or self.source_block_remaining(SOURCE_KRAKEN, now_utc=now) > 0:
            return {}, None
        fetched: dict[str, TokenPriceQuote] = {}
        last_err: str | None = None
        for tok in sorted(set(to_fetch.values())):
            if self._is_known_unknown(SOURCE_KRAKEN, tok, now):
                continue
            if self.source_block_remaining(SOURCE_KRAKEN, now_utc=now) > 0:
                break
            pair = token_to_kraken_pair(tok)
            if not pair:
                continue
            status, payload, err = await self._public_get_json(
                SOURCE_KRAKEN, self.kraken_url, params={"pair": pair}, now=now
            )
            if err:
                last_err = err
                if status in (403, 418, 429):
                    break
                continue
            price, unlisted = parse_kraken_ticker(payload)
            if unlisted or status in (400, 404):
                self._mark_unknown(SOURCE_KRAKEN, tok, now)
                continue
            if price is not None:
                q = self.set_quote(tok, price, fetched_at=now, source=SOURCE_KRAKEN)
                if q is not None:
                    fetched[q.token] = q
                    self._record_source_success(SOURCE_KRAKEN, now)
        return fetched, last_err

    # ------------------------------------------------------------------
    # Source 5: Coinbase public Spot ticker
    # ------------------------------------------------------------------
    async def _try_coinbase(
        self, to_fetch: dict[str, str], now: datetime
    ) -> tuple[dict[str, TokenPriceQuote], str | None]:
        if not self.coinbase_base_url or self.source_block_remaining(SOURCE_COINBASE, now_utc=now) > 0:
            return {}, None
        fetched: dict[str, TokenPriceQuote] = {}
        last_err: str | None = None
        base = self.coinbase_base_url.rstrip("/")
        for tok in sorted(set(to_fetch.values())):
            if self._is_known_unknown(SOURCE_COINBASE, tok, now):
                continue
            if self.source_block_remaining(SOURCE_COINBASE, now_utc=now) > 0:
                break
            url = f"{base}/{tok}-USD/ticker"
            status, payload, err = await self._public_get_json(SOURCE_COINBASE, url, now=now)
            if err:
                last_err = err
                if status in (403, 418, 429):
                    break
                continue
            if status == 404:
                self._mark_unknown(SOURCE_COINBASE, tok, now)
                continue
            price, unlisted = parse_coinbase_ticker(payload)
            if unlisted or status == 400:
                self._mark_unknown(SOURCE_COINBASE, tok, now)
                continue
            if price is not None:
                q = self.set_quote(tok, price, fetched_at=now, source=SOURCE_COINBASE)
                if q is not None:
                    fetched[q.token] = q
                    self._record_source_success(SOURCE_COINBASE, now)
        return fetched, last_err

    # ------------------------------------------------------------------
    # Source 6: Binance Futures ticker (mark approx)
    # ------------------------------------------------------------------
    async def _try_binance_futures(
        self, to_fetch: dict[str, str], now: datetime
    ) -> tuple[dict[str, TokenPriceQuote], str | None]:
        if self.http is None or not self.futures_url:
            return {}, None
        if self.source_block_remaining(SOURCE_BINANCE_FUTURES, now_utc=now) > 0:
            return {}, None

        fetched: dict[str, TokenPriceQuote] = {}
        last_err: str | None = None
        for sym, tok in sorted(to_fetch.items()):
            if self._is_known_unknown(SOURCE_BINANCE_FUTURES, tok, now):
                continue
            if self.source_block_remaining(SOURCE_BINANCE_FUTURES, now_utc=now) > 0:
                break
            try:
                payload = await self.http.get_json(
                    self.futures_url,
                    params={"symbol": sym},
                    bypass_cache=True,
                    raise_on_error=True,
                )
            except FetchError as exc:
                if exc.status_code == 400:
                    self._mark_unknown(SOURCE_BINANCE_FUTURES, tok, now)
                    continue
                if exc.status_code == 429:
                    self._record_source_block(
                        SOURCE_BINANCE_FUTURES,
                        429,
                        now,
                        duration_seconds=RATE_LIMIT_429_BACKOFF_SECONDS,
                        retry_after=exc.retry_after,
                    )
                    last_err = "futures HTTP 429"
                    break
                if exc.status_code in (418, 403):
                    self._record_source_block(
                        SOURCE_BINANCE_FUTURES, exc.status_code, now, retry_after=exc.retry_after
                    )
                    last_err = f"futures HTTP {exc.status_code}"
                    break
                self._source_last_status[SOURCE_BINANCE_FUTURES] = f"error_{exc.status_code or 'net'}"
                last_err = f"futures error: {exc}"
                continue
            except Exception as exc:  # noqa: BLE001
                self._source_last_status[SOURCE_BINANCE_FUTURES] = "error_net"
                last_err = f"futures error: {type(exc).__name__}"
                continue

            if isinstance(payload, dict):
                q = self._parse_binance_item(payload, {sym: tok}, SOURCE_BINANCE_FUTURES, now)
                if q is not None:
                    fetched[q.token] = q
                    self._record_source_success(SOURCE_BINANCE_FUTURES, now)
        return fetched, last_err

    # ------------------------------------------------------------------
    # Source 7: CoinGecko public simple/price (optional x-cg-demo-api-key header)
    # ------------------------------------------------------------------
    async def _try_coingecko(
        self, to_fetch: dict[str, str], now: datetime
    ) -> tuple[dict[str, TokenPriceQuote], str | None]:
        if not self.coingecko_url or self._cg_client is None:
            return {}, None
        if self.source_block_remaining(SOURCE_COINGECKO, now_utc=now) > 0:
            return {}, None

        id_to_tokens: dict[str, list[str]] = {}
        for tok in sorted(set(to_fetch.values())):
            cg_id = token_to_coingecko_id(tok)
            if cg_id:
                id_to_tokens.setdefault(cg_id, []).append(tok)
        if not id_to_tokens:
            return {}, None

        ids_csv = ",".join(sorted(id_to_tokens.keys()))
        req_headers: dict[str, str] | None = None
        if self._coingecko_api_key:
            req_headers = {"x-cg-demo-api-key": self._coingecko_api_key}

        status, data, err = await self._public_get_json(
            SOURCE_COINGECKO,
            self.coingecko_url,
            params={"ids": ids_csv, "vs_currencies": "usd"},
            headers=req_headers,
            client=self._cg_client,
            now=now,
        )
        if err:
            return {}, err
        if status != 200 or not isinstance(data, dict):
            return {}, "coingecko returned non-dict JSON"

        fetched: dict[str, TokenPriceQuote] = {}
        for cg_id, tok_list in id_to_tokens.items():
            entry = data.get(cg_id)
            if not isinstance(entry, dict) or entry.get("usd") is None:
                continue
            raw_usd = str(entry["usd"]).strip()
            for tok in tok_list:
                q = self.set_quote(tok, raw_usd, fetched_at=now, source=SOURCE_COINGECKO)
                if q is not None:
                    fetched[q.token] = q
        if fetched:
            self._record_source_success(SOURCE_COINGECKO, now)
        return fetched, None

    async def refresh_tokens(
        self,
        tokens: Iterable[str | None],
        *,
        force: bool = False,
        recheck_unlisted: bool | Iterable[str] = False,
        now_utc: datetime | None = None,
    ) -> dict[str, TokenPriceQuote]:
        """Refresh USDT prices in order: Binance GCP -> OKX -> Bybit -> Kraken -> Coinbase -> Binance Futures -> CoinGecko."""
        async with self._refresh_lock:
            now = self._ensure_utc(now_utc)
            self._prune_memory(now)
            results: dict[str, TokenPriceQuote] = {}
            remaining: dict[str, str] = {}  # sym -> norm_token
            recheck_all = recheck_unlisted is True
            recheck_set: set[str] = (
                set()
                if isinstance(recheck_unlisted, bool)
                else {normalize_reward_token(x) for x in recheck_unlisted if normalize_reward_token(x)}
            )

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
                if (recheck_all or norm in recheck_set) and not self._is_fresh(norm, now):
                    for src in ALL_PUBLIC_SOURCES:
                        self._unknown_until.pop((src, norm), None)
                remaining[sym] = norm

            if not remaining:
                return results

            errors: list[str] = []
            source_chain = (
                self._try_binance_gcp,
                self._try_okx,
                self._try_bybit,
                self._try_kraken,
                self._try_coinbase,
                self._try_binance_futures,
                self._try_coingecko,
            )
            for fetcher in source_chain:
                if not remaining:
                    break
                got, err = await fetcher(remaining, now)
                if err:
                    errors.append(err)
                for tok, q in got.items():
                    results[tok] = q
                remaining = {s: t for s, t in remaining.items() if t not in results}

            # Log 1 incident ONLY when transport/block errors prevented resolving remaining tokens
            # (purely unlisted tokens fall through silently without error spam).
            if remaining and errors:
                await self._log_incident_once(
                    "all_failed",
                    f"All active price sources failed ({'; '.join(errors)}) for {sorted(remaining.values())}",
                )

            # Serve <1h stale quotes for any unresolved tokens; >=1h returns None (hides $)
            for tok in remaining.values():
                stale_q = self.get_cached_quote(tok, now_utc=now)
                if stale_q is not None:
                    results[tok] = stale_q
            return results

    def status_summary(self, now_utc: datetime | None = None) -> dict[str, Any]:
        """Secret-free status snapshot for Admin Stats & diagnostics."""
        now = self._ensure_utc(now_utc)
        tokens_info: dict[str, Any] = {}
        for tok, q in sorted(self._quotes.items()):
            age = int(max(0, (now - self._ensure_utc(q.fetched_at)).total_seconds()))
            tokens_info[tok] = {
                "symbol": q.symbol,
                "price_usdt": format(q.price_usdt, "f"),
                "source": q.source,
                "source_label": format_price_source_label(q.source),
                "fetched_at_utc": self._ensure_utc(q.fetched_at).isoformat(),
                "age_seconds": age,
                "usable": age < self.max_stale_seconds,
            }
        sources_state: dict[str, dict[str, Any]] = {}
        for src in ALL_PUBLIC_SOURCES:
            rem = int(round(self.source_block_remaining(src, now_utc=now)))
            sources_state[src] = {
                "label": format_price_source_label(src),
                "status": "resting" if rem > 0 else self._source_last_status.get(src, "idle"),
                "rest_seconds": rem,
            }
        return {
            "last_success_source": self.last_success_source,
            "last_success_source_label": (
                format_price_source_label(self.last_success_source)
                if self.last_success_source
                else None
            ),
            "last_success_at": self.last_success_at,
            "coingecko_key_configured": bool(self._coingecko_api_key),
            "sources": sources_state,
            "tokens": tokens_info,
        }
