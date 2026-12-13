"""Read-only public token USDT price service (no API key, 5-min shared cache, 3-source chain).

Ordered public sources (all read-only, no API key, honest UA, no evasion/proxy rotation):
  1. Binance GCP Spot mirror:   https://api-gcp.binance.com/api/v3/ticker/price
  2. Binance Futures ticker:    https://fapi.binance.com/fapi/v1/ticker/price
     (futures mark approx — honestly labeled in Admin, value still shown with ≈)
  3. CoinGecko public API:      https://api.coingecko.com/api/v3/simple/price
     (strict rate limit -> 10-min cache TTL; curated verified ID mapping; unknown token -> hide $)

Behavior:
  - Pure Decimal math; never invents prices.
  - Stablecoins (USDT/USDC/FDUSD/etc.) short-circuit to $1 with 0 HTTP calls.
  - User taps NEVER trigger HTTP calls (pure in-memory reads via get_cached_quote()).
  - After HTTP 418/403 on any source: rest that source for 60 minutes and immediately try next source.
  - On total failure: keep last good price with original timestamp if <1h old; hide $ if >=1h old;
    log ErrorLog once per incident.
"""

from __future__ import annotations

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
FUTURES_TICKER_URL = "https://fapi.binance.com/fapi/v1/ticker/price"
COINGECKO_SIMPLE_PRICE_URL = "https://api.coingecko.com/api/v3/simple/price"

# Backwards-compatible aliases
SPOT_TICKER_PRIMARY_URL = SPOT_TICKER_GCP_URL
SPOT_TICKER_FALLBACK_URL = FUTURES_TICKER_URL
SPOT_TICKER_PRICE_URL = SPOT_TICKER_GCP_URL

SOURCE_BINANCE_GCP = "binance_gcp"
SOURCE_BINANCE_FUTURES = "binance_futures"
SOURCE_COINGECKO = "coingecko"
SOURCE_STABLECOIN = "stablecoin"

PRICE_SOURCE_LABELS: dict[str, str] = {
    SOURCE_BINANCE_GCP: "Binance GCP Spot",
    SOURCE_BINANCE_FUTURES: "Binance Futures (approx)",
    SOURCE_COINGECKO: "CoinGecko",
    SOURCE_STABLECOIN: "Stablecoin ($1)",
}

DEFAULT_PRICE_TTL_SECONDS = 300.0        # 5 minutes for Binance endpoints
COINGECKO_PRICE_TTL_SECONDS = 600.0      # 10 minutes for CoinGecko free public API
MAX_STALE_SECONDS = 3600.0               # Keep last price with timestamp if <1h; hide $ if >=1h
UNKNOWN_SYMBOL_TTL_SECONDS = 3600.0      # Negative cache for HTTP 400 unlisted symbols
BLOCK_BACKOFF_SECONDS = 3600.0           # Rest blocked endpoint 60 min after HTTP 418 / 403
COINGECKO_429_BACKOFF_SECONDS = 900.0    # 15 min polite backoff on CoinGecko HTTP 429
COINGECKO_MAX_RESPONSE_BYTES = 256 * 1024

# Stablecoins whose 1 token == $1 USD (no external ticker call required)
STABLECOIN_TOKENS: frozenset[str] = frozenset(
    {"USDT", "USDC", "FDUSD", "BUSD", "TUSD", "USDP", "DAI", "USD", "USDE"}
)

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


@dataclass(frozen=True)
class TokenPriceQuote:
    """Cached USDT price for a single reward token (Decimal only)."""

    token: str
    symbol: str | None
    price_usdt: Decimal
    fetched_at: datetime
    is_stable: bool = False
    is_stale: bool = False
    source: str = ""


class TokenPriceService:
    """Shared 5-min (10-min CoinGecko) price cache with 3-source fallback & 60-min 418 rest."""

    def __init__(
        self,
        http_client: OfficialBinanceClient | None,
        *,
        gcp_url: str = SPOT_TICKER_GCP_URL,
        futures_url: str | None = FUTURES_TICKER_URL,
        coingecko_url: str | None = COINGECKO_SIMPLE_PRICE_URL,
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
        self.futures_url = futures_url
        self.coingecko_url = coingecko_url
        self._owns_cg_client = coingecko_http_client is None
        self._cg_client = coingecko_http_client or httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=False,
            headers={
                "User-Agent": HONEST_USER_AGENT,
                "Accept": "application/json",
            },
        )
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
        self.last_success_source: str | None = None
        self.last_success_at: datetime | None = None

    async def close(self) -> None:
        if self._owns_cg_client and self._cg_client is not None:
            await self._cg_client.aclose()

    @staticmethod
    def _ensure_utc(dt: datetime | None) -> datetime:
        if dt is None:
            return datetime.now(timezone.utc)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _effective_ttl(self, quote: TokenPriceQuote) -> float:
        if quote.source == SOURCE_COINGECKO:
            return self.coingecko_ttl_seconds
        return self.ttl_seconds

    def source_block_remaining(
        self, source: str, *, now_utc: datetime | None = None
    ) -> float:
        """Seconds remaining in 60-min 418/403 (or 429) rest window for a named source."""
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

    def get_cached_quote(
        self,
        token: str | None,
        *,
        now_utc: datetime | None = None,
    ) -> TokenPriceQuote | None:
        """Pure in-memory lookup (ZERO HTTP calls).

        - Stablecoins -> immediate $1.00 quote with is_stable=True.
        - Cached non-stable token -> quote if age < max_stale_seconds (<1h),
          marking is_stale=True if age >= source TTL (5m Binance / 10m CoinGecko).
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
            source=source,
        )
        prev = self._quotes.get(norm)
        self._quotes[norm] = q
        self._unknown_until.pop((source, norm), None)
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
        return 0 <= age < self._effective_ttl(q)

    def _is_known_unknown(self, source: str, norm: str, now: datetime) -> bool:
        until = self._unknown_until.get((source, norm))
        if until is None:
            return False
        if now >= until:
            self._unknown_until.pop((source, norm), None)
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

    def _parse_binance_item(
        self, item: Any, expected_tokens_by_sym: dict[str, str], source: str, now: datetime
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
        return self.set_quote(tok, dec, fetched_at=now, source=source)

    # ------------------------------------------------------------------
    # Source A: Binance GCP Spot mirror (batch + single HTTP 400 fallback)
    # ------------------------------------------------------------------
    async def _try_binance_gcp(
        self, to_fetch: dict[str, str], now: datetime
    ) -> tuple[dict[str, TokenPriceQuote], str | None]:
        """Try https://api-gcp.binance.com/api/v3/ticker/price. Returns (fetched_quotes, err_msg)."""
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
                    self._unknown_until[(SOURCE_BINANCE_GCP, tok)] = now + timedelta(
                        seconds=self.unknown_ttl_seconds
                    )
                    return None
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
                # One or more symbols unlisted on Spot -> probe individually once
                last_err: str | None = None
                for sym, tok in eligible.items():
                    if self.source_block_remaining(SOURCE_BINANCE_GCP, now_utc=now) > 0:
                        break
                    err = await _single(sym, tok)
                    if err:
                        last_err = err
                return fetched, last_err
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
    # Source B: Binance Futures ticker (single ?symbol=<TOK>USDT, mark approx)
    # ------------------------------------------------------------------
    async def _try_binance_futures(
        self, to_fetch: dict[str, str], now: datetime
    ) -> tuple[dict[str, TokenPriceQuote], str | None]:
        """Try https://fapi.binance.com/fapi/v1/ticker/price (single requests per symbol)."""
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
                    self._unknown_until[(SOURCE_BINANCE_FUTURES, tok)] = now + timedelta(
                        seconds=self.unknown_ttl_seconds
                    )
                    continue
                if exc.status_code in (418, 403):
                    self._record_source_block(
                        SOURCE_BINANCE_FUTURES, exc.status_code, now, retry_after=exc.retry_after
                    )
                    last_err = f"futures HTTP {exc.status_code}"
                    break
                self._source_last_status[SOURCE_BINANCE_FUTURES] = f"error_{exc.status_code or 'net'}"
                last_err = f"futures error: {exc}"
                break
            except Exception as exc:  # noqa: BLE001
                self._source_last_status[SOURCE_BINANCE_FUTURES] = "error_net"
                last_err = f"futures error: {type(exc).__name__}"
                break

            if isinstance(payload, dict):
                q = self._parse_binance_item(payload, {sym: tok}, SOURCE_BINANCE_FUTURES, now)
                if q is not None:
                    fetched[q.token] = q
                    self._record_source_success(SOURCE_BINANCE_FUTURES, now)
        return fetched, last_err

    # ------------------------------------------------------------------
    # Source C: CoinGecko public simple/price (final fallback, 10-min TTL)
    # ------------------------------------------------------------------
    async def _try_coingecko(
        self, to_fetch: dict[str, str], now: datetime
    ) -> tuple[dict[str, TokenPriceQuote], str | None]:
        """Try https://api.coingecko.com/api/v3/simple/price for mapped tokens only."""
        if not self.coingecko_url or self._cg_client is None:
            return {}, None
        if self.source_block_remaining(SOURCE_COINGECKO, now_utc=now) > 0:
            return {}, None

        parsed = urlparse(self.coingecko_url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != "api.coingecko.com":
            raise ValueError("CoinGecko URL must be https://api.coingecko.com/...")

        id_to_tokens: dict[str, list[str]] = {}
        for tok in sorted(set(to_fetch.values())):
            cg_id = token_to_coingecko_id(tok)
            if cg_id:
                id_to_tokens.setdefault(cg_id, []).append(tok)
        if not id_to_tokens:
            return {}, None

        ids_csv = ",".join(sorted(id_to_tokens.keys()))
        fetched: dict[str, TokenPriceQuote] = {}
        try:
            resp = await self._cg_client.get(
                self.coingecko_url,
                params={"ids": ids_csv, "vs_currencies": "usd"},
            )
            if resp.status_code in (418, 403):
                self._record_source_block(SOURCE_COINGECKO, resp.status_code, now)
                return {}, f"coingecko HTTP {resp.status_code}"
            if resp.status_code == 429:
                ra_raw = resp.headers.get("Retry-After")
                ra_val = float(ra_raw) if ra_raw and ra_raw.strip().isdigit() else None
                self._record_source_block(
                    SOURCE_COINGECKO,
                    429,
                    now,
                    duration_seconds=COINGECKO_429_BACKOFF_SECONDS,
                    retry_after=ra_val,
                )
                return {}, "coingecko HTTP 429"
            if resp.status_code != 200:
                self._source_last_status[SOURCE_COINGECKO] = f"error_{resp.status_code}"
                return {}, f"coingecko HTTP {resp.status_code}"
            if len(resp.content) > COINGECKO_MAX_RESPONSE_BYTES:
                return {}, "coingecko response exceeded size cap"
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            self._source_last_status[SOURCE_COINGECKO] = "error_net"
            return {}, f"coingecko error: {type(exc).__name__}"

        if not isinstance(data, dict):
            return {}, "coingecko returned non-dict JSON"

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
        now_utc: datetime | None = None,
    ) -> dict[str, TokenPriceQuote]:
        """Refresh USDT prices in strict source order: api-gcp -> fapi -> CoinGecko.

        - Stablecoins return immediately (0 HTTP calls).
        - Fresh cached tokens (<5m Binance / <10m CoinGecko) are reused (0 HTTP calls).
        - Blocked sources rest 60 min without being hammered every 5 min.
        - Unknown/unlisted tokens cleanly return no quote (hide $, never invent).
        """
        now = self._ensure_utc(now_utc)
        results: dict[str, TokenPriceQuote] = {}
        remaining: dict[str, str] = {}  # sym -> norm_token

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
            remaining[sym] = norm

        if not remaining:
            return results

        errors: list[str] = []

        # 1. Binance GCP Spot mirror
        if remaining:
            got_gcp, err_gcp = await self._try_binance_gcp(remaining, now)
            if err_gcp:
                errors.append(err_gcp)
            for tok, q in got_gcp.items():
                results[tok] = q
            remaining = {s: t for s, t in remaining.items() if t not in results}

        # 2. Binance Futures ticker (mark approx)
        if remaining:
            got_fut, err_fut = await self._try_binance_futures(remaining, now)
            if err_fut:
                errors.append(err_fut)
            for tok, q in got_fut.items():
                results[tok] = q
            remaining = {s: t for s, t in remaining.items() if t not in results}

        # 3. CoinGecko public simple/price (final fallback)
        if remaining:
            got_cg, err_cg = await self._try_coingecko(remaining, now)
            if err_cg:
                errors.append(err_cg)
            for tok, q in got_cg.items():
                results[tok] = q
            remaining = {s: t for s, t in remaining.items() if t not in results}

        # Log 1 incident if any tokens failed across sources due to transport/block errors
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
        for src in (SOURCE_BINANCE_GCP, SOURCE_BINANCE_FUTURES, SOURCE_COINGECKO):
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
            "sources": sources_state,
            "tokens": tokens_info,
        }
