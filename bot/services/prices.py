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
import time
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
MEXC_TICKER_URL = "https://api.mexc.com/api/v3/ticker/price"
GATEIO_TICKER_URL = "https://api.gateio.ws/api/v4/spot/tickers"
KUCOIN_TICKER_URL = "https://api.kucoin.com/api/v1/market/orderbook/level1"
BITGET_TICKER_URL = "https://api.bitget.com/api/v2/spot/market/tickers"
BINGX_TICKER_URL = "https://open-api.bingx.com/openApi/spot/v1/ticker/price"
HTX_TICKER_URL = "https://api.huobi.pro/market/detail/merged"
GEMINI_TICKER_BASE_URL = "https://api.gemini.com/v1/pubticker"
DEXSCREENER_TOKENS_BASE_URL = "https://api.dexscreener.com/latest/dex/tokens"
GECKOTERMINAL_NETWORKS_BASE_URL = "https://api.geckoterminal.com/api/v2/networks"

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
SOURCE_MEXC = "mexc"
SOURCE_GATEIO = "gateio"
SOURCE_KUCOIN = "kucoin"
SOURCE_BITGET = "bitget"
SOURCE_BINGX = "bingx"
SOURCE_HTX = "htx"
SOURCE_GEMINI = "gemini"
SOURCE_ALPHA_LIST = "alpha_list"
SOURCE_DEXSCREENER = "dexscreener"
SOURCE_GECKOTERMINAL = "geckoterminal"
SOURCE_STABLECOIN = "stablecoin"

ALL_PUBLIC_SOURCES: tuple[str, ...] = (
    SOURCE_BINANCE_GCP,
    SOURCE_OKX,
    SOURCE_BYBIT,
    SOURCE_KRAKEN,
    SOURCE_COINBASE,
    SOURCE_BINANCE_FUTURES,
    SOURCE_COINGECKO,
    SOURCE_MEXC,
    SOURCE_GATEIO,
    SOURCE_KUCOIN,
    SOURCE_BITGET,
    SOURCE_BINGX,
    SOURCE_HTX,
    SOURCE_GEMINI,
    SOURCE_ALPHA_LIST,
    SOURCE_DEXSCREENER,
    SOURCE_GECKOTERMINAL,
)

PRICE_SOURCE_LABELS: dict[str, str] = {
    SOURCE_BINANCE_GCP: "Binance GCP Spot",
    SOURCE_OKX: "OKX Spot",
    SOURCE_BYBIT: "Bybit Spot",
    SOURCE_KRAKEN: "Kraken Spot",
    SOURCE_COINBASE: "Coinbase Spot",
    SOURCE_BINANCE_FUTURES: "Binance Futures (approx)",
    SOURCE_COINGECKO: "CoinGecko",
    SOURCE_MEXC: "MEXC Spot",
    SOURCE_GATEIO: "Gate.io Spot",
    SOURCE_KUCOIN: "KuCoin Spot",
    SOURCE_BITGET: "Bitget Spot",
    SOURCE_BINGX: "BingX Spot",
    SOURCE_HTX: "HTX Spot",
    SOURCE_GEMINI: "Gemini Spot (approx)",
    SOURCE_ALPHA_LIST: "Binance Alpha List",
    SOURCE_DEXSCREENER: "DexScreener (DEX)",
    SOURCE_GECKOTERMINAL: "GeckoTerminal (DEX)",
    SOURCE_STABLECOIN: "Stablecoin ($1)",
}

ALLOWED_EXTERNAL_PRICE_HOSTS: frozenset[str] = frozenset(
    {
        "www.okx.com",
        "api.bybit.com",
        "api.kraken.com",
        "api.exchange.coinbase.com",
        "api.coingecko.com",
        "api.mexc.com",
        "api.gateio.ws",
        "api.kucoin.com",
        "api.bitget.com",
        "open-api.bingx.com",
        "api.huobi.pro",
        "api.gemini.com",
        "api.dexscreener.com",
        "api.geckoterminal.com",
    }
)

DEFAULT_REWARD_VALUATION_TIMEOUT_SECONDS = 0.8
PER_SOURCE_VALUATION_TIMEOUT_SECONDS = 0.35
DEX_MIN_LIQUIDITY_USD = Decimal("10000")
CROSS_CHECK_MAX_DEVIATION_RATIO = Decimal("0.50")
ALL_FAILED_RETRY_COOLDOWN_SECONDS = 10.0

GECKOTERMINAL_NETWORK_BY_CHAIN: dict[str, str] = {
    "56": "bsc",
    "bsc": "bsc",
    "bnb": "bsc",
    "bnb smart chain": "bsc",
    "1": "eth",
    "eth": "eth",
    "ethereum": "eth",
    "8453": "base",
    "base": "base",
    "42161": "arbitrum",
    "arbitrum": "arbitrum",
    "ct_501": "solana",
    "501": "solana",
    "sol": "solana",
    "solana": "solana",
    "137": "polygon_pos",
    "polygon": "polygon_pos",
    "43114": "avax",
    "avax": "avax",
    "10": "optimism",
    "optimism": "optimism",
}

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


def parse_mexc_ticker(
    payload: Any, *, expected_symbol: str | None = None
) -> tuple[Decimal | None, bool]:
    """Parse MEXC /api/v3/ticker/price JSON -> (price_dec, is_unlisted)."""
    if not isinstance(payload, dict):
        return None, False
    if payload.get("code") in (-1121, -1100) or "invalid symbol" in str(payload.get("msg") or "").lower():
        return None, True
    sym = str(payload.get("symbol") or "").strip().upper()
    if expected_symbol and sym and sym != expected_symbol.upper():
        return None, False
    return _parse_positive_decimal(payload.get("price")), False


def parse_gateio_ticker(
    payload: Any, *, expected_pair: str | None = None
) -> tuple[Decimal | None, bool]:
    """Parse Gate.io /api/v4/spot/tickers JSON -> (price_dec, is_unlisted)."""
    if isinstance(payload, dict):
        lbl = str(payload.get("label") or "").upper()
        if "INVALID_CURRENCY" in lbl or "NOT_FOUND" in lbl:
            return None, True
        return None, False
    if not isinstance(payload, list) or not payload:
        return None, True
    first = payload[0]
    if not isinstance(first, dict):
        return None, False
    pair = str(first.get("currency_pair") or "").strip().upper()
    if expected_pair and pair and pair != expected_pair.upper():
        return None, False
    return _parse_positive_decimal(first.get("last")), False


def parse_kucoin_ticker(payload: Any) -> tuple[Decimal | None, bool]:
    """Parse KuCoin /api/v1/market/orderbook/level1 JSON -> (price_dec, is_unlisted)."""
    if not isinstance(payload, dict):
        return None, False
    code = str(payload.get("code") or "")
    if code and code != "200000":
        return None, False
    data = payload.get("data")
    if data is None:
        return None, True
    if not isinstance(data, dict):
        return None, False
    return _parse_positive_decimal(data.get("price")), False


def parse_bitget_ticker(
    payload: Any, *, expected_symbol: str | None = None
) -> tuple[Decimal | None, bool]:
    """Parse Bitget /api/v2/spot/market/tickers JSON -> (price_dec, is_unlisted)."""
    if not isinstance(payload, dict):
        return None, False
    code = str(payload.get("code") or "")
    if code in ("40034", "40001") or "does not exist" in str(payload.get("msg") or "").lower():
        return None, True
    if code != "00000":
        return None, False
    items = payload.get("data")
    if not isinstance(items, list) or not items:
        return None, True
    first = items[0]
    if not isinstance(first, dict):
        return None, False
    sym = str(first.get("symbol") or "").strip().upper()
    if expected_symbol and sym and sym != expected_symbol.upper():
        return None, False
    return _parse_positive_decimal(first.get("lastPr")), False


def parse_bingx_ticker(
    payload: Any, *, expected_symbol: str | None = None
) -> tuple[Decimal | None, bool]:
    """Parse BingX /openApi/spot/v1/ticker/price JSON -> (price_dec, is_unlisted)."""
    if not isinstance(payload, dict):
        return None, False
    code = payload.get("code")
    if code == 100204 or "not found" in str(payload.get("msg") or "").lower():
        return None, True
    if code != 0:
        return None, False
    items = payload.get("data")
    if not isinstance(items, list) or not items:
        return None, True
    first = items[0]
    if not isinstance(first, dict):
        return None, False
    if expected_symbol:
        got = str(first.get("symbol") or "").strip().upper().replace("_", "").replace("-", "")
        if got and got != expected_symbol.upper().replace("_", "").replace("-", ""):
            return None, False
    trades = first.get("trades")
    if isinstance(trades, list) and trades and isinstance(trades[0], dict):
        return _parse_positive_decimal(trades[0].get("price")), False
    return _parse_positive_decimal(first.get("price")), False


def parse_htx_ticker(
    payload: Any, *, expected_ch: str | None = None
) -> tuple[Decimal | None, bool]:
    """Parse HTX /market/detail/merged JSON -> (price_dec, is_unlisted)."""
    if not isinstance(payload, dict):
        return None, False
    if str(payload.get("status") or "").lower() == "error":
        err_code = str(payload.get("err-code") or "").lower()
        if "invalid-parameter" in err_code or "invalid" in err_code:
            return None, True
        return None, False
    if expected_ch:
        ch = str(payload.get("ch") or "").strip().lower()
        if ch and ch != expected_ch.lower():
            return None, False
    tick = payload.get("tick")
    if not isinstance(tick, dict):
        return None, False
    return _parse_positive_decimal(tick.get("close")), False


def parse_gemini_ticker(payload: Any) -> tuple[Decimal | None, bool]:
    """Parse Gemini /v1/pubticker/<sym>usd JSON -> (price_dec, is_unlisted)."""
    if not isinstance(payload, dict):
        return None, False
    if str(payload.get("result") or "").lower() == "error":
        return None, True
    return _parse_positive_decimal(payload.get("last")), False


def parse_dexscreener_tokens(
    payload: Any,
    *,
    contract_address: str,
    min_liquidity_usd: Decimal = DEX_MIN_LIQUIDITY_USD,
) -> tuple[Decimal | None, bool]:
    """Contract-exact DexScreener parser with liquidity sanity guard (>= $10k)."""
    if not isinstance(payload, dict):
        return None, False
    pairs = payload.get("pairs")
    if not isinstance(pairs, list) or not pairs:
        return None, True
    target = contract_address.strip().lower()
    best_price: Decimal | None = None
    best_liq = Decimal("-1")
    matched_contract = False
    for pair in pairs:
        if not isinstance(pair, dict):
            continue
        base_addr = str(((pair.get("baseToken") or {}) if isinstance(pair.get("baseToken"), dict) else {}).get("address") or "").strip().lower()
        if base_addr != target:
            continue
        matched_contract = True
        liq_raw = ((pair.get("liquidity") or {}) if isinstance(pair.get("liquidity"), dict) else {}).get("usd")
        liq = _parse_positive_decimal(liq_raw) or Decimal("0")
        if liq < min_liquidity_usd:
            continue
        price_d = _parse_positive_decimal(pair.get("priceUsd"))
        if price_d is not None and liq > best_liq:
            best_liq = liq
            best_price = price_d
    if not matched_contract:
        return None, True
    return best_price, False


def parse_geckoterminal_token(
    payload: Any,
    *,
    contract_address: str,
    min_liquidity_usd: Decimal = DEX_MIN_LIQUIDITY_USD,
) -> tuple[Decimal | None, bool]:
    """Contract-exact GeckoTerminal parser with reserve/liquidity sanity guard."""
    if not isinstance(payload, dict):
        return None, False
    data = payload.get("data")
    if not isinstance(data, dict):
        return None, True
    attrs = data.get("attributes")
    if not isinstance(attrs, dict):
        return None, False
    got_addr = str(attrs.get("address") or "").strip().lower()
    if got_addr and got_addr != contract_address.strip().lower():
        return None, True
    reserve = _parse_positive_decimal(attrs.get("total_reserve_in_usd")) or Decimal("0")
    if reserve < min_liquidity_usd:
        return None, False
    return _parse_positive_decimal(attrs.get("price_usd")), False


def cross_check_consensus_quotes(
    quotes: list[TokenPriceQuote],
    *,
    max_deviation_ratio: Decimal = CROSS_CHECK_MAX_DEVIATION_RATIO,
) -> tuple[TokenPriceQuote | None, list[TokenPriceQuote]]:
    """Compare healthy peer quotes via median and filter out impostor outliers.

    Returns (winning_quote, rejected_outliers).
    """
    valid = [q for q in quotes if q.price_usdt > 0]
    if not valid:
        return None, []
    if len(valid) == 1:
        return valid[0], []
    ordered_prices = sorted(q.price_usdt for q in valid)
    mid = ordered_prices[len(ordered_prices) // 2]
    if mid <= 0:
        return valid[0], []
    accepted: list[TokenPriceQuote] = []
    rejected: list[TokenPriceQuote] = []
    for q in valid:
        dev = abs(q.price_usdt - mid) / mid
        if dev <= max_deviation_ratio:
            accepted.append(q)
        else:
            rejected.append(q)
    return (accepted[0] if accepted else None), rejected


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
        mexc_url: str | None = None,
        gateio_url: str | None = None,
        kucoin_url: str | None = None,
        bitget_url: str | None = None,
        bingx_url: str | None = None,
        htx_url: str | None = None,
        gemini_base_url: str | None = None,
        dexscreener_tokens_base_url: str | None = None,
        geckoterminal_networks_base_url: str | None = None,
        extended_sources_enabled: bool | None = None,
        coingecko_api_key: str = "",
        public_http_client: httpx.AsyncClient | None = None,
        coingecko_http_client: httpx.AsyncClient | None = None,
        market_data: Any | None = None,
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

        # Preserve isolated legacy unit-test configurations that explicitly disable all 4
        # legacy external CEX URLs without enabling new sources explicitly.
        all_legacy_ext_disabled = (
            okx_url is None
            and bybit_url is None
            and kraken_url is None
            and coinbase_base_url is None
        )
        explicit_new_url = any(
            x is not None
            for x in (
                mexc_url,
                gateio_url,
                kucoin_url,
                bitget_url,
                bingx_url,
                htx_url,
                gemini_base_url,
                dexscreener_tokens_base_url,
                geckoterminal_networks_base_url,
            )
        )
        if extended_sources_enabled is None:
            self.extended_sources_enabled = bool(explicit_new_url or not all_legacy_ext_disabled)
        else:
            self.extended_sources_enabled = bool(extended_sources_enabled)

        self.mexc_url = mexc_url if mexc_url is not None else (MEXC_TICKER_URL if self.extended_sources_enabled else None)
        self.gateio_url = gateio_url if gateio_url is not None else (GATEIO_TICKER_URL if self.extended_sources_enabled else None)
        self.kucoin_url = kucoin_url if kucoin_url is not None else (KUCOIN_TICKER_URL if self.extended_sources_enabled else None)
        self.bitget_url = bitget_url if bitget_url is not None else (BITGET_TICKER_URL if self.extended_sources_enabled else None)
        self.bingx_url = bingx_url if bingx_url is not None else (BINGX_TICKER_URL if self.extended_sources_enabled else None)
        self.htx_url = htx_url if htx_url is not None else (HTX_TICKER_URL if self.extended_sources_enabled else None)
        self.gemini_base_url = gemini_base_url if gemini_base_url is not None else (GEMINI_TICKER_BASE_URL if self.extended_sources_enabled else None)
        self.dexscreener_tokens_base_url = (
            dexscreener_tokens_base_url
            if dexscreener_tokens_base_url is not None
            else (DEXSCREENER_TOKENS_BASE_URL if self.extended_sources_enabled else None)
        )
        self.geckoterminal_networks_base_url = (
            geckoterminal_networks_base_url
            if geckoterminal_networks_base_url is not None
            else (GECKOTERMINAL_NETWORKS_BASE_URL if self.extended_sources_enabled else None)
        )
        self.market_data = market_data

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
        self._reference_prices: dict[str, Decimal] = {}
        self._unknown_until: dict[tuple[str, str], datetime] = {}  # (source, token) -> until
        self._all_failed_until: dict[str, datetime] = {}
        self._incident_logged: set[str] = set()
        self._source_blocked_until: dict[str, datetime] = {}
        self._source_last_status: dict[str, str] = {}
        self._source_last_success_at: dict[str, datetime] = {}
        self._source_last_error_class: dict[str, str] = {}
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
        self._source_last_error_class[source] = "rate_limited" if status_code == 429 else f"http_{status_code}"
        logger.warning(
            "Price source %s returned HTTP %d; resting for %d min",
            source,
            status_code,
            int(round(delay / 60.0)),
        )
        return delay

    def _record_source_error(self, source: str, error_class: str, status_label: str | None = None) -> None:
        self._source_last_error_class[source] = error_class
        self._source_last_status[source] = status_label or error_class

    def _record_source_success(self, source: str, now: datetime) -> None:
        self._source_blocked_until.pop(source, None)
        self._source_last_status[source] = "ok"
        self._source_last_success_at[source] = now
        self._source_last_error_class.pop(source, None)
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
        timeout_seconds: float | None = None,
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
            coro = eff_client.get(url, params=params, headers=headers)
            if timeout_seconds is not None and timeout_seconds > 0:
                resp = await asyncio.wait_for(coro, timeout=timeout_seconds)
            else:
                resp = await coro
        except asyncio.TimeoutError:
            self._record_source_error(source, "timeout", "error_timeout")
            return 0, None, f"{source} error: timeout"
        except Exception as exc:  # noqa: BLE001
            self._record_source_error(source, type(exc).__name__, "error_net")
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
            self._record_source_error(source, f"http_{status}", f"error_{status}")
            return status, None, f"{source} HTTP {status}"
        if len(resp.content) > PUBLIC_MAX_RESPONSE_BYTES:
            self._record_source_error(source, "payload_too_large", "error_size")
            return status, None, f"{source} response exceeded size cap"
        try:
            return status, resp.json(), None
        except ValueError:
            self._record_source_error(source, "bad_payload", "error_json")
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

    def _accept_candidate_price(
        self,
        tok: str,
        dec: Decimal,
        source: str,
        now: datetime,
        *,
        reference_price: Decimal | None = None,
    ) -> TokenPriceQuote | None:
        """Validate candidate price against reference (prevents same-symbol wrong-token pricing)."""
        ref = reference_price or self._reference_prices.get(tok)
        if ref is not None and ref > 0:
            dev = abs(dec - ref) / ref
            if dev > CROSS_CHECK_MAX_DEVIATION_RATIO:
                logger.warning(
                    "Rejected outlier price from %s for %s: %s vs ref %s",
                    source,
                    tok,
                    dec,
                    ref,
                )
                self._record_source_error(source, "cross_check_outlier", "error_outlier")
                return None
        q = self.set_quote(tok, dec, fetched_at=now, source=source)
        if q is not None:
            self._reference_prices[tok] = dec
            self._all_failed_until.pop(tok, None)
        return q

    async def _try_single_pair_exchange(
        self,
        source: str,
        base_url: str | None,
        to_fetch: dict[str, str],
        now: datetime,
        *,
        build_req: Any,
        parse_fn: Any,
        timeout_seconds: float | None = None,
        deadline_mono: float | None = None,
        reference_prices: dict[str, Decimal] | None = None,
    ) -> tuple[dict[str, TokenPriceQuote], str | None]:
        if not base_url or self.source_block_remaining(source, now_utc=now) > 0:
            return {}, None
        fetched: dict[str, TokenPriceQuote] = {}
        last_err: str | None = None
        for tok in sorted(set(to_fetch.values())):
            if self._is_known_unknown(source, tok, now):
                continue
            if self.source_block_remaining(source, now_utc=now) > 0:
                break
            eff_to = timeout_seconds
            if deadline_mono is not None:
                rem_budget = deadline_mono - time.monotonic()
                if rem_budget <= 0.04:
                    break
                eff_to = min(eff_to or rem_budget, rem_budget)
            req_url, req_params = build_req(base_url, tok)
            status, payload, err = await self._public_get_json(
                source, req_url, params=req_params, now=now, timeout_seconds=eff_to
            )
            if err:
                last_err = err
                if status in (403, 418, 429):
                    break
                continue
            price, unlisted = parse_fn(payload, tok)
            if unlisted or status in (400, 404):
                self._mark_unknown(source, tok, now)
                continue
            if price is not None:
                ref_p = (reference_prices or {}).get(tok)
                q = self._accept_candidate_price(
                    tok, price, source, now, reference_price=ref_p
                )
                if q is not None:
                    fetched[q.token] = q
                    self._record_source_success(source, now)
                else:
                    last_err = f"{source} cross_check_outlier"
        return fetched, last_err

    async def _try_alpha_list_source(
        self,
        to_fetch: dict[str, str],
        now: datetime,
        *,
        contract_hint: str | None = None,
        market_data: Any | None = None,
    ) -> tuple[dict[str, TokenPriceQuote], str | None]:
        md = market_data or self.market_data
        if md is None:
            return {}, None
        snap = getattr(md, "_alpha_snapshot", None)
        rows = getattr(snap, "rows", None)
        if not rows:
            return {}, None
        fetched: dict[str, TokenPriceQuote] = {}
        wanted_contract = (contract_hint or "").strip().lower()
        for tok in sorted(set(to_fetch.values())):
            matches = [
                r
                for r in rows
                if not r.get("offline")
                and not r.get("offsell")
                and (
                    (wanted_contract and str(r.get("contract_address") or "").strip().lower() == wanted_contract)
                    or (not wanted_contract and str(r.get("symbol") or "").strip().upper() == tok)
                )
            ]
            if len(matches) == 1:
                row = matches[0]
            elif len(matches) > 1 and not wanted_contract:
                # Only use unambiguous high-volume match if symbol collides across chains
                live_high = sorted(
                    matches,
                    key=lambda x: x.get("volume_24h") or Decimal("0"),
                    reverse=True,
                )
                if (live_high[0].get("volume_24h") or Decimal("0")) < DEX_MIN_LIQUIDITY_USD:
                    continue
                row = live_high[0]
            else:
                continue
            p_dec = _parse_positive_decimal(row.get("price"))
            if p_dec is None:
                continue
            q = self._accept_candidate_price(tok, p_dec, SOURCE_ALPHA_LIST, now)
            if q is not None:
                fetched[q.token] = q
                self._record_source_success(SOURCE_ALPHA_LIST, now)
        return fetched, None

    async def _try_dex_contract_fallback(
        self,
        tok: str,
        contract_address: str | None,
        chain_hint: str | None,
        now: datetime,
        *,
        deadline_mono: float | None = None,
        per_source_timeout: float = PER_SOURCE_VALUATION_TIMEOUT_SECONDS,
    ) -> tuple[TokenPriceQuote | None, str | None]:
        ca = (contract_address or "").strip()
        if not ca:
            return None, None
        errs: list[str] = []

        # 1. DexScreener contract-exact
        if self.dexscreener_tokens_base_url and self.source_block_remaining(SOURCE_DEXSCREENER, now_utc=now) <= 0:
            rem = (deadline_mono - time.monotonic()) if deadline_mono is not None else per_source_timeout
            if rem > 0.05:
                ds_url = f"{self.dexscreener_tokens_base_url.rstrip('/')}/{ca}"
                st, payload, err = await self._public_get_json(
                    SOURCE_DEXSCREENER,
                    ds_url,
                    now=now,
                    timeout_seconds=min(per_source_timeout, rem),
                )
                if err:
                    errs.append(err)
                else:
                    price, unlisted = parse_dexscreener_tokens(payload, contract_address=ca)
                    if price is not None:
                        q = self._accept_candidate_price(tok, price, SOURCE_DEXSCREENER, now)
                        if q is not None:
                            self._record_source_success(SOURCE_DEXSCREENER, now)
                            return q, None
                    elif unlisted:
                        self._mark_unknown(SOURCE_DEXSCREENER, tok, now)

        # 2. GeckoTerminal contract-exact
        net = GECKOTERMINAL_NETWORK_BY_CHAIN.get(str(chain_hint or "").strip().lower())
        if net and self.geckoterminal_networks_base_url and self.source_block_remaining(SOURCE_GECKOTERMINAL, now_utc=now) <= 0:
            rem = (deadline_mono - time.monotonic()) if deadline_mono is not None else per_source_timeout
            if rem > 0.05:
                gt_url = f"{self.geckoterminal_networks_base_url.rstrip('/')}/{net}/tokens/{ca}"
                st, payload, err = await self._public_get_json(
                    SOURCE_GECKOTERMINAL,
                    gt_url,
                    now=now,
                    timeout_seconds=min(per_source_timeout, rem),
                )
                if err:
                    errs.append(err)
                else:
                    price, unlisted = parse_geckoterminal_token(payload, contract_address=ca)
                    if price is not None:
                        q = self._accept_candidate_price(tok, price, SOURCE_GECKOTERMINAL, now)
                        if q is not None:
                            self._record_source_success(SOURCE_GECKOTERMINAL, now)
                            return q, None
                    elif unlisted:
                        self._mark_unknown(SOURCE_GECKOTERMINAL, tok, now)

        return None, ("; ".join(errs) if errs else None)

    async def refresh_tokens(
        self,
        tokens: Iterable[str | None],
        *,
        force: bool = False,
        recheck_unlisted: bool | Iterable[str] = False,
        now_utc: datetime | None = None,
        total_timeout_seconds: float | None = None,
        per_source_timeout_seconds: float | None = None,
        reference_prices: dict[str, Decimal] | None = None,
    ) -> dict[str, TokenPriceQuote]:
        """Refresh USDT prices across all verified sources, skipping resting/blocked hosts immediately."""
        from bot.perf import GLOBAL_PERF

        GLOBAL_PERF.price_races_in_flight += 1
        try:
            return await self._refresh_tokens_locked(
                tokens,
                force=force,
                recheck_unlisted=recheck_unlisted,
                now_utc=now_utc,
                total_timeout_seconds=total_timeout_seconds,
                per_source_timeout_seconds=per_source_timeout_seconds,
                reference_prices=reference_prices,
            )
        finally:
            GLOBAL_PERF.price_races_in_flight = max(0, GLOBAL_PERF.price_races_in_flight - 1)

    async def _refresh_tokens_locked(
        self,
        tokens: Iterable[str | None],
        *,
        force: bool = False,
        recheck_unlisted: bool | Iterable[str] = False,
        now_utc: datetime | None = None,
        total_timeout_seconds: float | None = None,
        per_source_timeout_seconds: float | None = None,
        reference_prices: dict[str, Decimal] | None = None,
    ) -> dict[str, TokenPriceQuote]:
        async with self._refresh_lock:
            now = self._ensure_utc(now_utc)
            self._prune_memory(now)
            deadline_mono = (
                time.monotonic() + float(total_timeout_seconds)
                if total_timeout_seconds is not None and total_timeout_seconds > 0
                else None
            )
            src_timeout = (
                float(per_source_timeout_seconds)
                if per_source_timeout_seconds is not None and per_source_timeout_seconds > 0
                else None
            )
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
            refs = reference_prices or self._reference_prices

            async def _wrap_legacy(fn: Any) -> tuple[dict[str, TokenPriceQuote], str | None]:
                target_rem = dict(remaining)
                if not target_rem:
                    return {}, None
                if deadline_mono is not None:
                    rem = deadline_mono - time.monotonic()
                    if rem <= 0.04:
                        return {}, None
                    try:
                        return await asyncio.wait_for(fn(target_rem, now), timeout=min(src_timeout or rem, rem))
                    except asyncio.TimeoutError:
                        return {}, f"{getattr(fn, '__name__', 'source')} timeout"
                return await fn(target_rem, now)

            def _make_single_pair_fetcher(source: str, base_url: str | None, build_req: Any, parse_fn: Any) -> Any:
                async def _run() -> tuple[dict[str, TokenPriceQuote], str | None]:
                    target_rem = dict(remaining)
                    if not target_rem:
                        return {}, None
                    return await self._try_single_pair_exchange(
                        source,
                        base_url,
                        target_rem,
                        now,
                        build_req=build_req,
                        parse_fn=parse_fn,
                        timeout_seconds=src_timeout,
                        deadline_mono=deadline_mono,
                        reference_prices=refs,
                    )

                return _run

            # Tiered waves:
            # Wave 1: Primary Binance GCP spot
            # Wave 2: Top 4 peer CEXs raced concurrently (okx, bybit, kraken, coinbase)
            # Wave 3: Binance Futures + extended CEXs (raced in groups of 4; skip futures unless CEX failed)
            # Wave 4: Quota-limited / catalog fallbacks (coingecko, alpha_list) ONLY if still unresolved
            waves: list[list[tuple[str, Any]]] = [
                [(SOURCE_BINANCE_GCP, lambda f=self._try_binance_gcp: _wrap_legacy(f))],
                [
                    (SOURCE_OKX, lambda f=self._try_okx: _wrap_legacy(f)),
                    (SOURCE_BYBIT, lambda f=self._try_bybit: _wrap_legacy(f)),
                    (SOURCE_KRAKEN, lambda f=self._try_kraken: _wrap_legacy(f)),
                    (SOURCE_COINBASE, lambda f=self._try_coinbase: _wrap_legacy(f)),
                ],
                [(SOURCE_BINANCE_FUTURES, lambda f=self._try_binance_futures: _wrap_legacy(f))],
            ]
            if self.extended_sources_enabled:
                ext_cex = [
                    (SOURCE_MEXC, _make_single_pair_fetcher(
                        SOURCE_MEXC,
                        self.mexc_url,
                        lambda u, t: (u, {"symbol": f"{t}USDT"}),
                        lambda p, t: parse_mexc_ticker(p, expected_symbol=f"{t}USDT"),
                    )),
                    (SOURCE_GATEIO, _make_single_pair_fetcher(
                        SOURCE_GATEIO,
                        self.gateio_url,
                        lambda u, t: (u, {"currency_pair": f"{t}_USDT"}),
                        lambda p, t: parse_gateio_ticker(p, expected_pair=f"{t}_USDT"),
                    )),
                    (SOURCE_KUCOIN, _make_single_pair_fetcher(
                        SOURCE_KUCOIN,
                        self.kucoin_url,
                        lambda u, t: (u, {"symbol": f"{t}-USDT"}),
                        lambda p, _t: parse_kucoin_ticker(p),
                    )),
                    (SOURCE_BITGET, _make_single_pair_fetcher(
                        SOURCE_BITGET,
                        self.bitget_url,
                        lambda u, t: (u, {"symbol": f"{t}USDT"}),
                        lambda p, t: parse_bitget_ticker(p, expected_symbol=f"{t}USDT"),
                    )),
                    (SOURCE_BINGX, _make_single_pair_fetcher(
                        SOURCE_BINGX,
                        self.bingx_url,
                        lambda u, t: (u, {"symbol": f"{t}-USDT"}),
                        lambda p, t: parse_bingx_ticker(p, expected_symbol=f"{t}_USDT"),
                    )),
                    (SOURCE_HTX, _make_single_pair_fetcher(
                        SOURCE_HTX,
                        self.htx_url,
                        lambda u, t: (u, {"symbol": f"{t.lower()}usdt"}),
                        lambda p, t: parse_htx_ticker(p, expected_ch=f"market.{t.lower()}usdt.detail.merged"),
                    )),
                    (SOURCE_GEMINI, _make_single_pair_fetcher(
                        SOURCE_GEMINI,
                        self.gemini_base_url,
                        lambda u, t: (f"{u.rstrip('/')}/{t.lower()}usd", None),
                        lambda p, _t: parse_gemini_ticker(p),
                    )),
                ]
                for i in range(0, len(ext_cex), 4):
                    waves.append(ext_cex[i : i + 4])
                waves.append([
                    (SOURCE_COINGECKO, lambda f=self._try_coingecko: _wrap_legacy(f)),
                    (SOURCE_ALPHA_LIST, lambda: self._try_alpha_list_source(dict(remaining), now)),
                ])
            else:
                waves.append([(SOURCE_COINGECKO, lambda f=self._try_coingecko: _wrap_legacy(f))])

            for raw_wave in waves:
                if not remaining:
                    break
                if deadline_mono is not None and (deadline_mono - time.monotonic()) <= 0.04:
                    break
                # Skip resting/blocked sources immediately before launching any concurrent tasks
                wave = [
                    (src_name, fn)
                    for src_name, fn in raw_wave
                    if self.source_block_remaining(src_name, now_utc=now) <= 0.0
                ]
                if not wave:
                    continue
                if len(wave) == 1:
                    got, err = await wave[0][1]()
                    if err:
                        errors.append(err)
                    for tok, q in got.items():
                        if tok in results:
                            continue
                        ref_p = refs.get(tok)
                        if (
                            ref_p is not None
                            and ref_p > 0
                            and abs(q.price_usdt - ref_p) / ref_p > CROSS_CHECK_MAX_DEVIATION_RATIO
                        ):
                            self._quotes.pop(tok, None)
                            self._record_source_error(q.source, "cross_check_outlier", "error_outlier")
                            errors.append(f"{q.source} outlier rejected for {tok}")
                            continue
                        self._reference_prices[tok] = q.price_usdt
                        results[tok] = q
                    remaining = {s: t for s, t in remaining.items() if t not in results}
                    continue

                task_prio: dict[asyncio.Task[tuple[dict[str, TokenPriceQuote], str | None]], int] = {}
                pending: set[asyncio.Task[tuple[dict[str, TokenPriceQuote], str | None]]] = set()
                for p_idx, (_, fn) in enumerate(wave):
                    tsk = asyncio.create_task(fn())
                    task_prio[tsk] = p_idx
                    pending.add(tsk)
                try:
                    while pending and remaining:
                        rem_s = (
                            max(0.02, deadline_mono - time.monotonic())
                            if deadline_mono is not None
                            else None
                        )
                        if rem_s is not None and rem_s <= 0.02:
                            break
                        done, pending = await asyncio.wait(
                            pending,
                            timeout=rem_s,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if not done:
                            break
                        for task in sorted(done, key=lambda tk: task_prio.get(tk, 999)):
                            try:
                                got, err = await task
                            except asyncio.CancelledError:
                                continue
                            except Exception as race_exc:  # noqa: BLE001
                                errors.append(f"{type(race_exc).__name__}")
                                continue
                            if err:
                                errors.append(err)
                            for tok, q in got.items():
                                if tok in results:
                                    continue
                                ref_p = refs.get(tok)
                                if (
                                    ref_p is not None
                                    and ref_p > 0
                                    and abs(q.price_usdt - ref_p) / ref_p > CROSS_CHECK_MAX_DEVIATION_RATIO
                                ):
                                    self._quotes.pop(tok, None)
                                    self._record_source_error(q.source, "cross_check_outlier", "error_outlier")
                                    errors.append(f"{q.source} outlier rejected for {tok}")
                                    continue
                                self._reference_prices[tok] = q.price_usdt
                                results[tok] = q
                            remaining = {s: t for s, t in remaining.items() if t not in results}
                finally:
                    if pending:
                        for loser in pending:
                            loser.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)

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

    async def resolve_reward_quote(
        self,
        token: str | None,
        *,
        contract_address: str | None = None,
        chain_id: str | None = None,
        chain_name: str | None = None,
        surface: str = "reward",
        timeout_seconds: float = DEFAULT_REWARD_VALUATION_TIMEOUT_SECONDS,
        now_utc: datetime | None = None,
        market_data: Any | None = None,
    ) -> TokenPriceQuote | None:
        """Resolve a reward token's USDT quote using cache + full fallback chain within <=800ms cap.

        Never blocks notifications on resting sources; briefly cools down after all-failed
        (10s) and retries cleanly on the next render/probe.
        """
        norm = normalize_reward_token(token)
        if not norm:
            return None
        now = self._ensure_utc(now_utc)
        if norm in STABLECOIN_TOKENS:
            return self.get_cached_quote(norm, now_utc=now)

        cached = self.get_cached_quote(norm, now_utc=now)
        if cached is not None and not cached.is_stale:
            return cached

        md = market_data or self.market_data
        # Check warm L1 Alpha snapshot directly if token has contract hint or isn't in cache yet
        if contract_address and md is not None:
            got_a, _ = await self._try_alpha_list_source(
                {f"{norm}USDT": norm}, now, contract_hint=contract_address, market_data=md
            )
            if norm in got_a:
                return got_a[norm]

        # Skip redundant immediate network retries inside the brief 10s all-failed window
        fail_until = self._all_failed_until.get(norm)
        if fail_until is not None and now < fail_until:
            return cached
        if fail_until is not None and now >= fail_until:
            self._all_failed_until.pop(norm, None)

        deadline_mono = time.monotonic() + max(0.1, float(timeout_seconds))
        per_src_cap = min(PER_SOURCE_VALUATION_TIMEOUT_SECONDS, max(0.1, float(timeout_seconds) * 0.5))

        # When caller supplies a verified on-chain contract_address, prefer contract-exact DEX sources
        # (DexScreener / GeckoTerminal) before symbol-only CEX lookups so same-symbol impostors cannot win.
        ca = (contract_address or "").strip()
        ch = str(chain_id or chain_name or "").strip()
        if ca and self.extended_sources_enabled and (deadline_mono - time.monotonic()) > 0.05:
            q_dex_first, _ = await self._try_dex_contract_fallback(
                norm, ca, ch, now, deadline_mono=deadline_mono, per_source_timeout=per_src_cap
            )
            if q_dex_first is not None:
                return q_dex_first

        try:
            refreshed = await asyncio.wait_for(
                self.refresh_tokens(
                    [norm],
                    now_utc=now,
                    total_timeout_seconds=timeout_seconds,
                    per_source_timeout_seconds=per_src_cap,
                ),
                timeout=max(0.1, float(timeout_seconds)),
            )
            q = refreshed.get(norm)
            if q is not None and not q.is_stale:
                return q
        except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
            logger.debug("Reward valuation CEX lookup interrupted (%s/%s): %s", surface, norm, type(exc).__name__)

        # Check Alpha token list even if contract wasn't passed (if extended fallback didn't already run)
        if md is not None:
            got_a, _ = await self._try_alpha_list_source({f"{norm}USDT": norm}, now, market_data=md)
            if norm in got_a:
                return got_a[norm]

        # Optional DEX contract-exact lookup via Alpha snapshot contract (if caller didn't provide contract_address)
        if not ca and md is not None:
            snap = getattr(md, "_alpha_snapshot", None)
            for r in getattr(snap, "rows", ()) or ():
                if (
                    not r.get("offline")
                    and not r.get("offsell")
                    and str(r.get("symbol") or "").strip().upper() == norm
                    and r.get("contract_address")
                ):
                    ca = str(r["contract_address"]).strip()
                    ch = str(r.get("chain_id") or r.get("chain_name") or "").strip()
                    break
            if ca and self.extended_sources_enabled and (deadline_mono - time.monotonic()) > 0.05:
                q_dex, _ = await self._try_dex_contract_fallback(
                    norm, ca, ch, now, deadline_mono=deadline_mono, per_source_timeout=per_src_cap
                )
                if q_dex is not None:
                    return q_dex

        # Final check: if still unresolved, log structured warning and retry after 10s
        fallback_q = self.get_cached_quote(norm, now_utc=now)
        if fallback_q is None or fallback_q.is_stale:
            self._all_failed_until[norm] = now + timedelta(seconds=ALL_FAILED_RETRY_COOLDOWN_SECONDS)
            err_snap = {
                s: ("resting" if self.source_block_remaining(s, now_utc=now) > 0 else self._source_last_error_class.get(s, self._source_last_status.get(s, "unlisted_or_idle")))
                for s in ALL_PUBLIC_SOURCES
            }
            logger.warning(
                "Reward USDT valuation unavailable: surface=%s token=%s sources=%s",
                surface,
                norm,
                err_snap,
            )
        return fallback_q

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
            last_ok = self._source_last_success_at.get(src)
            sources_state[src] = {
                "label": format_price_source_label(src),
                "status": "resting" if rem > 0 else self._source_last_status.get(src, "idle"),
                "rest_seconds": rem,
                "last_success_at": last_ok.isoformat() if isinstance(last_ok, datetime) else None,
                "last_error_class": self._source_last_error_class.get(src),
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
