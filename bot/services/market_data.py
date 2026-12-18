"""BME Tools / Alerts / Details Market Data Engine (v2.1.0).

Consolidates:
- Shared UpstreamHttpClient with timeouts, idempotent GET retry/backoff & structured error classes
- Binance Alpha public market data client (token list, ticker, klines, agg-trades, exchange-info)
- Shared cross-user caching (60s list, 30s ticker, 60s/300s klines, 24h CoinGecko detail) + stale-while-error
- CoinGecko 1-to-3 key rotation pool (x-cg-demo-api-key header only, 30/min throttle, credit budget guard)
- Exact Decimal price/volume/percent/Dhaka-time formatters & contract-exact explorer URL builder
- Pure-Python stdlib dark-theme PNG renderer for candlestick charts & 24h hourly volume bars (zero extra deps)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import statistics
import struct
import time
import zlib
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from urllib.parse import urlparse

import httpx

from bot.checkers.http_client import FetchError, OfficialBinanceClient
from bot.formatting import DHAKA_TZ, ensure_utc, escape
from bot.i18n import normalize_lang, to_bn_digits
from bot.perf import GLOBAL_PERF, get_current_tap
from bot.services.prices import ALL_PUBLIC_SOURCES, ALLOWED_EXTERNAL_PRICE_HOSTS, SOURCE_STABLECOIN
from bot.services.registry import (
    CANONICAL_MAJORS_CG_IDS,
    GLOBAL_MOVERS_MIN_MARKET_CAP_USD,
    GLOBAL_MOVERS_MIN_VOLUME_USD,
    HYPE_FIRST_SCREEN_MAJORS_CAP,
    HYPE_MAJORS,
    HYPE_MAJOR_ALIASES,
    HYPE_MAJOR_NAME_BY_SYM,
    HYPE_MIN_VOLUME_USD,
    HYPE_PICKER_FIRST_SCREEN_COUNT,
    RegistrySnapshot,
    VENUE_DISPLAY_LABELS,
    format_listing_lines,
    format_token_listing_block,
    normalize_chain_key,
    resolve_token_listing_states,
)

logger = logging.getLogger(__name__)

# Verified Binance Alpha public endpoints (zero API key required)
ALPHA_TOKEN_LIST_URL = (
    "https://www.binance.com/bapi/defi/v1/public/wallet-direct/buw/wallet/cex/alpha/all/token/list"
)
ALPHA_TICKER_URL = "https://www.binance.com/bapi/defi/v1/public/alpha-trade/ticker"
ALPHA_KLINES_URL = "https://www.binance.com/bapi/defi/v1/public/alpha-trade/klines"
ALPHA_AGG_TRADES_URL = "https://www.binance.com/bapi/defi/v1/public/alpha-trade/agg-trades"
ALPHA_EXCHANGE_INFO_URL = "https://www.binance.com/bapi/defi/v1/public/alpha-trade/get-exchange-info"

COINGECKO_BASE_URL = "https://api.coingecko.com/api/v3"

# Verified global universe & multi-venue endpoints (v2.1.4 — zero API keys required except optional CG demo key)
BINANCE_SPOT_EXCHANGE_INFO_PRIMARY = "https://api-gcp.binance.com/api/v3/exchangeInfo"
BINANCE_SPOT_EXCHANGE_INFO_FALLBACK = "https://data-api.binance.vision/api/v3/exchangeInfo"
BINANCE_SPOT_KLINES_PRIMARY = "https://api-gcp.binance.com/api/v3/klines"
BINANCE_SPOT_KLINES_FALLBACK = "https://data-api.binance.vision/api/v3/klines"
BINANCE_SPOT_AGG_TRADES_PRIMARY = "https://api-gcp.binance.com/api/v3/aggTrades"
BINANCE_SPOT_AGG_TRADES_FALLBACK = "https://data-api.binance.vision/api/v3/aggTrades"
BINANCE_SPOT_24HR_PRIMARY = "https://api-gcp.binance.com/api/v3/ticker/24hr"
BINANCE_SPOT_24HR_FALLBACK = "https://data-api.binance.vision/api/v3/ticker/24hr"

OKX_INSTRUMENTS_URL = "https://www.okx.com/api/v5/public/instruments"
OKX_KLINES_URL = "https://www.okx.com/api/v5/market/candles"
OKX_TRADES_URL = "https://www.okx.com/api/v5/market/trades"

BYBIT_INSTRUMENTS_URL = "https://api.bybit.com/v5/market/instruments-info"
BYBIT_KLINES_URL = "https://api.bybit.com/v5/market/kline"
BYBIT_TRADES_URL = "https://api.bybit.com/v5/market/recent-trade"

MEXC_SYMBOLS_URL = "https://api.mexc.com/api/v3/defaultSymbols"
MEXC_KLINES_URL = "https://api.mexc.com/api/v3/klines"
MEXC_TRADES_URL = "https://api.mexc.com/api/v3/trades"

GATEIO_PAIRS_URL = "https://api.gateio.ws/api/v4/spot/currency_pairs"
GATEIO_KLINES_URL = "https://api.gateio.ws/api/v4/spot/candlesticks"
GATEIO_TRADES_URL = "https://api.gateio.ws/api/v4/spot/trades"

KUCOIN_SYMBOLS_URL = "https://api.kucoin.com/api/v1/symbols"
KUCOIN_KLINES_URL = "https://api.kucoin.com/api/v1/market/candles"
KUCOIN_TRADES_URL = "https://api.kucoin.com/api/v1/market/histories"

BITGET_SYMBOLS_URL = "https://api.bitget.com/api/v2/spot/public/symbols"
BITGET_KLINES_URL = "https://api.bitget.com/api/v2/spot/market/candles"
BITGET_TRADES_URL = "https://api.bitget.com/api/v2/spot/market/fills"

BINGX_SYMBOLS_URL = "https://open-api.bingx.com/openApi/spot/v1/common/symbols"
BINGX_KLINES_URL = "https://open-api.bingx.com/openApi/spot/v2/market/kline"
BINGX_TRADES_URL = "https://open-api.bingx.com/openApi/spot/v1/market/trades"

HTX_SYMBOLS_URL = "https://api.huobi.pro/v1/common/symbols"
HTX_KLINES_URL = "https://api.huobi.pro/market/history/kline"
HTX_TRADES_URL = "https://api.huobi.pro/market/history/trade"

COINBASE_PRODUCTS_URL = "https://api.exchange.coinbase.com/products"
KRAKEN_ASSETS_URL = "https://api.kraken.com/0/public/AssetPairs"

DEXSCREENER_TOKENS_URL = "https://api.dexscreener.com/latest/dex/tokens"
GECKOTERMINAL_NETWORKS_URL = "https://api.geckoterminal.com/api/v2/networks"

CG_COIN_LIST_TTL_SECONDS = 86_400
CG_MARKETS_TTL_SECONDS = 3_600
BINANCE_SPOT_UNIVERSE_TTL_SECONDS = 21_600
CEX_UNIVERSE_TTL_SECONDS = 21_600
DEX_POOL_CACHE_TTL_SECONDS = 1_800
SPOT_EXCHANGE_INFO_MAX_BYTES = 26 * 1024 * 1024
CATALOG_MAX_BYTES = 8 * 1024 * 1024
CEX_KL_TRADES_TIMEOUT_SECONDS = 3.0
CROSS_CHECK_MAX_DEVIATION_RATIO = Decimal("0.50")

# Strict cache TTLs (Section 5 & v2.1.2 SWR + LRU caps)
ALPHA_LIST_TTL_SECONDS = 60
ALPHA_LIST_SWR_GRACE_SECONDS = 300
ALPHA_TICKER_TTL_SECONDS = 30
ALPHA_TICKER_SWR_GRACE_SECONDS = 300
ALPHA_KLINES_SHORT_TTL_SECONDS = 60  # 15m, 1h
ALPHA_KLINES_LONG_TTL_SECONDS = 300  # 4h, 1d
ALPHA_KLINES_SWR_GRACE_SECONDS = 300
ALPHA_EXCHANGE_INFO_TTL_SECONDS = 600
ALPHA_COLD_WAIT_TIMEOUT_SECONDS = 8.0
SPOT_PRICE_TIMEOUT_SECONDS = 0.8
PROJECT_ENRICH_TIMEOUT_SECONDS = 2.5

LRU_QUOTE_CAP = 500
LRU_SEARCH_CAP = 200
LRU_CAPABILITY_CAP = 500
UNIVERSAL_QUOTE_FRESH_TTL_SECONDS = 20
UNIVERSAL_QUOTE_SWR_GRACE_SECONDS = 120
UNIVERSAL_QUOTE_NEGATIVE_TTL_SECONDS = 10
SEARCH_LRU_TTL_SECONDS = 60
CAPABILITY_NEGATIVE_TTL_SECONDS = 60
SMALL_REGISTRY_SYNC_THRESHOLD = 1000

LRU_TICKER_CAP = 500
LRU_KLINES_CAP = 300
LRU_PNG_CAP = 200
LRU_PHOTO_FILE_ID_CAP = 300
LRU_CG_DETAIL_CAP = 500
LRU_CG_SEARCH_CAP = 200
LRU_BN_DESC_CAP = 500
LRU_SPOT_PRICE_CAP = 500

COINGECKO_MARKETS_TTL_SECONDS = 300
COINGECKO_DETAIL_TTL_SECONDS = 86_400
COINGECKO_SEARCH_TTL_SECONDS = 86_400
COINGECKO_UNMATCHED_TTL_SECONDS = 86_400

# CoinGecko safe global throttle & monthly budget thresholds (Section 3 & 5)
COINGECKO_MAX_CALLS_PER_MINUTE = 30
COINGECKO_MONTHLY_CREDIT_LIMIT = 10_000
COINGECKO_WARN_70_CREDITS = 7_000
COINGECKO_WARN_90_CREDITS = 9_000

# Documented Top/Losers & Hype minimum 24h volume floor (Section 7.1 & 7.6)
TOP_LOSERS_MIN_VOLUME_USD = Decimal("10000")
HYPE_MIN_VOLUME_USD = TOP_LOSERS_MIN_VOLUME_USD
HYPE_PICKER_FIRST_SCREEN_COUNT = 10  # 5 rows x 2 buttons (between 8 and 12 per Section 7.2)
HYPE_FIRST_SCREEN_MAJORS_CAP = 6     # BTC, BNB, ETH, SOL, XRP, DOGE + top 4 moving Alpha tokens

# Canonical large-cap majors in fixed Section 7.1 priority order
HYPE_MAJORS: tuple[tuple[str, str], ...] = (
    ("BTC", "Bitcoin"),
    ("BNB", "BNB"),
    ("ETH", "Ethereum"),
    ("SOL", "Solana"),
    ("XRP", "XRP"),
    ("DOGE", "Dogecoin"),
    ("ADA", "Cardano"),
    ("TRX", "Tron"),
    ("LINK", "Chainlink"),
    ("AVAX", "Avalanche"),
)
HYPE_MAJOR_NAME_BY_SYM: dict[str, str] = {s: n for s, n in HYPE_MAJORS}
HYPE_MAJOR_ALIASES: dict[str, str] = {
    "bitcoin": "BTC",
    "btc": "BTC",
    "bnb": "BNB",
    "binance coin": "BNB",
    "binancecoin": "BNB",
    "ethereum": "ETH",
    "eth": "ETH",
    "ether": "ETH",
    "solana": "SOL",
    "sol": "SOL",
    "ripple": "XRP",
    "xrp": "XRP",
    "dogecoin": "DOGE",
    "doge": "DOGE",
    "cardano": "ADA",
    "ada": "ADA",
    "tron": "TRX",
    "trx": "TRX",
    "chainlink": "LINK",
    "link": "LINK",
    "avalanche": "AVAX",
    "avax": "AVAX",
}

FEATURE_SUPPORT_CLASS: dict[str, str] = {
    "tools_price": "universal",
    "tools_info": "universal",
    "tools_chart": "universal",
    "tools_hourly": "universal",
    "alerts_price": "universal",
    "alerts_whale": "universal",
    "alerts_spike": "universal",
    "details_project": "universal",
    "details_backers": "universal",
    "details_unlocks": "universal",
}
VALID_CHART_INTERVALS: dict[str, str] = {
    "15m": "15m",
    "1h": "1h",
    "4h": "4h",
    "1d": "1d",
}

# Fixed per-chain explorer templates (never built from untrusted upstream text; Section 7.5)
CHAIN_EXPLORER_TEMPLATES: dict[str, str] = {
    "bsc": "https://bscscan.com/token/{contract}",
    "bnb": "https://bscscan.com/token/{contract}",
    "bnb smart chain": "https://bscscan.com/token/{contract}",
    "56": "https://bscscan.com/token/{contract}",
    "eth": "https://etherscan.io/token/{contract}",
    "ethereum": "https://etherscan.io/token/{contract}",
    "1": "https://etherscan.io/token/{contract}",
    "sol": "https://solscan.io/token/{contract}",
    "solana": "https://solscan.io/token/{contract}",
    "ct_501": "https://solscan.io/token/{contract}",
    "base": "https://basescan.org/token/{contract}",
    "8453": "https://basescan.org/token/{contract}",
    "arbitrum": "https://arbiscan.io/token/{contract}",
    "42161": "https://arbiscan.io/token/{contract}",
    "polygon": "https://polygonscan.com/token/{contract}",
    "137": "https://polygonscan.com/token/{contract}",
    "optimism": "https://optimistic.etherscan.io/token/{contract}",
    "10": "https://optimistic.etherscan.io/token/{contract}",
    "avalanche": "https://snowtrace.io/token/{contract}",
    "43114": "https://snowtrace.io/token/{contract}",
    "sui": "https://suiscan.xyz/mainnet/coin/{contract}",
    "tron": "https://tronscan.org/#/token20/{contract}",
}

COINGECKO_PLATFORM_BY_CHAIN: dict[str, str] = {
    "bsc": "binance-smart-chain",
    "bnb": "binance-smart-chain",
    "bnb smart chain": "binance-smart-chain",
    "56": "binance-smart-chain",
    "eth": "ethereum",
    "ethereum": "ethereum",
    "1": "ethereum",
    "sol": "solana",
    "solana": "solana",
    "ct_501": "solana",
    "base": "base",
    "8453": "base",
    "arbitrum": "arbitrum-one",
    "42161": "arbitrum-one",
    "polygon": "polygon-pos",
    "137": "polygon-pos",
    "optimism": "optimistic-ethereum",
    "10": "optimistic-ethereum",
    "avalanche": "avalanche",
    "43114": "avalanche",
    "sui": "sui",
    "tron": "tron",
}

_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")
_URL_RE = re.compile(r"https?://[^\s<>'\"]+", re.IGNORECASE)


# ------------------------------------------------------------------
# Exact Decimal Parsers & Formatters (Section 19 Worked Examples)
# ------------------------------------------------------------------
def to_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    s = str(raw).strip().replace(",", "")
    if not s or s.lower() in ("nan", "inf", "-inf", "none", "null"):
        return None
    try:
        d = Decimal(s)
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def format_token_price(raw: Any) -> str:
    """Format token USD price using exact Decimal rules (Section 19).

    - >= $1,000 -> $1,234.57
    - >= $1     -> up to 4 decimals trimmed nicely (min 2 decimals, e.g. $1.2345, $12.34, $2.50)
    - <  $1     -> 5 significant digits (0.0575744 -> $0.05757; 0.000012345678 -> $0.00001235)
    - NEVER formats a live positive price as $0.00!
    """
    d = to_decimal(raw)
    if d is None:
        return "—"
    if d == 0:
        return "$0"
    neg = d < 0
    ad = abs(d)
    prefix = "-$" if neg else "$"
    if ad >= Decimal("1000"):
        q = ad.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return f"{prefix}{q:,.2f}"
    if ad >= Decimal("1"):
        q = ad.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        s = format(q, "f")
        int_p, dec_p = s.split(".")
        dec_trimmed = dec_p.rstrip("0")
        if len(dec_trimmed) < 2:
            dec_trimmed = dec_p[:2]
        return f"{prefix}{int(int_p):,}.{dec_trimmed}"

    # Sub-$1: preserve >=5 decimals and 4+ non-zero significant digits so tiny prices NEVER collapse to $0.00
    exp = ad.adjusted()  # negative integer (e.g. -1 for 0.71759, -2 for 0.05757, -5 for 0.000012345)
    decimal_places = max(5, -exp + 3)
    quant = Decimal(1).scaleb(-decimal_places)
    q = ad.quantize(quant, rounding=ROUND_HALF_UP)
    s = format(q, f".{decimal_places}f")
    return f"{prefix}{s}"


def format_compact_usd(raw: Any) -> str:
    """Bot-wide compact USD formatter ($15.06M, $1.03M, $575,700, $28,650)."""
    d = to_decimal(raw)
    if d is None:
        return "—"
    neg = d < 0
    ad = abs(d)
    prefix = "-$" if neg else "$"
    if ad >= Decimal("1000000000"):
        val = (ad / Decimal("1000000000")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return f"{prefix}{val:.2f}B"
    if ad >= Decimal("1000000"):
        val = (ad / Decimal("1000000")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return f"{prefix}{val:.2f}M"
    if ad >= Decimal("1000"):
        q = ad.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return f"{prefix}{int(q):,}"
    q = ad.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{prefix}{q:,.2f}"


def format_compact_number(raw: Any) -> str:
    """Compact supply/quantity formatter (1.00B, 160.00M, 10.00M, 20,987)."""
    d = to_decimal(raw)
    if d is None:
        return "—"
    ad = abs(d)
    sign = "-" if d < 0 else ""
    if ad >= Decimal("1000000000"):
        val = (ad / Decimal("1000000000")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return f"{sign}{val:.2f}B"
    if ad >= Decimal("1000000"):
        val = (ad / Decimal("1000000")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return f"{sign}{val:.2f}M"
    if ad >= Decimal("1000"):
        q = ad.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return f"{sign}{int(q):,}"
    if ad == ad.to_integral_value():
        return f"{sign}{int(ad):,}"
    q = ad.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{sign}{q}"


def format_percent_signed(raw: Any, *, with_arrow: bool = False) -> str:
    """Format 24h/move percent (Section 19.4): exact 0 -> 0.00% with NO directional arrow."""
    d = to_decimal(raw)
    if d is None:
        return "0.00%"
    q = d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if q == 0:
        return "0.00%"
    if q > 0:
        return f"▲ +{q:.2f}%" if with_arrow else f"+{q:.2f}%"
    return f"▼ {q:.2f}%" if with_arrow else f"{q:.2f}%"


def format_dhaka_as_of(dt: datetime | None, lang: str) -> str:
    """Short Dhaka data-time line matching locked leaderboard style (Section 5 & 23)."""
    norm = normalize_lang(lang)
    eff = ensure_utc(dt) if isinstance(dt, datetime) else datetime.now(timezone.utc)
    local = eff.astimezone(DHAKA_TZ)
    hour24 = local.hour
    hour12 = hour24 % 12 or 12
    minute = local.minute
    if norm == "bn":
        if 5 <= hour24 < 12:
            period = "সকাল"
        elif 12 <= hour24 < 15:
            period = "দুপুর"
        elif 15 <= hour24 < 18:
            period = "বিকাল"
        elif 18 <= hour24 < 20:
            period = "সন্ধ্যা"
        else:
            period = "রাত"
        return f"🕐 {period} {to_bn_digits(hour12)}:{to_bn_digits(f'{minute:02d}')}-এর হিসাব"
    ampm = "AM" if hour24 < 12 else "PM"
    return f"🕐 As of {hour12}:{minute:02d} {ampm} Dhaka"


def format_dhaka_timestamp_line(dt: datetime | None, lang: str) -> str:
    """Timestamp line for alert notifications (date + Dhaka time)."""
    norm = normalize_lang(lang)
    eff = ensure_utc(dt) if isinstance(dt, datetime) else datetime.now(timezone.utc)
    local = eff.astimezone(DHAKA_TZ)
    hour24 = local.hour
    hour12 = hour24 % 12 or 12
    minute = local.minute
    if norm == "bn":
        bn_months = (
            "",
            "জানুয়ারি",
            "ফেব্রুয়ারি",
            "মার্চ",
            "এপ্রিল",
            "মে",
            "জুন",
            "জুলাই",
            "আগস্ট",
            "সেপ্টেম্বর",
            "অক্টোবর",
            "নভেম্বর",
            "ডিসেম্বর",
        )
        period = (
            "সকাল" if 5 <= hour24 < 12
            else "দুপুর" if 12 <= hour24 < 15
            else "বিকাল" if 15 <= hour24 < 18
            else "সন্ধ্যা" if 18 <= hour24 < 20
            else "রাত"
        )
        return (
            f"{to_bn_digits(local.day)} {bn_months[local.month]} · "
            f"{period} {to_bn_digits(hour12)}:{to_bn_digits(f'{minute:02d}')} ঢাকা"
        )
    ampm = "AM" if hour24 < 12 else "PM"
    return f"{local.day} {local.strftime('%b')} · {hour12}:{minute:02d} {ampm} Dhaka"


def format_dhaka_hour_label(dt: datetime, lang: str) -> str:
    """Format single hour label in Dhaka time ('রাত ৯টা' / '9 PM')."""
    local = ensure_utc(dt).astimezone(DHAKA_TZ)
    hour24 = local.hour
    hour12 = hour24 % 12 or 12
    if normalize_lang(lang) == "bn":
        period = (
            "সকাল" if 5 <= hour24 < 12
            else "দুপুর" if 12 <= hour24 < 15
            else "বিকাল" if 15 <= hour24 < 18
            else "সন্ধ্যা" if 18 <= hour24 < 20
            else "রাত"
        )
        return f"{period} {to_bn_digits(hour12)}টা"
    ampm = "AM" if hour24 < 12 else "PM"
    return f"{hour12} {ampm}"


def format_dhaka_date_human(dt: datetime, lang: str, *, include_year: bool = True) -> str:
    local = ensure_utc(dt).astimezone(DHAKA_TZ)
    if normalize_lang(lang) == "bn":
        bn_months = (
            "",
            "জানুয়ারি",
            "ফেব্রুয়ারি",
            "মার্চ",
            "এপ্রিল",
            "মে",
            "জুন",
            "জুলাই",
            "আগস্ট",
            "সেপ্টেম্বর",
            "অক্টোবর",
            "নভেম্বর",
            "ডিসেম্বর",
        )
        base = f"{to_bn_digits(local.day)} {bn_months[local.month]}"
        return f"{base} {to_bn_digits(local.year)}" if include_year else base
    base = f"{local.day} {local.strftime('%b')}"
    return f"{base} {local.year}" if include_year else base


def build_explorer_url(chain_name: str | None, contract: str | None, *, chain_id: str | None = None) -> str | None:
    """Build verified explorer URL from fixed chain template table (never untrusted text)."""
    c = str(contract or "").strip()
    if not c or len(c) < 10 or " " in c:
        return None
    for key in (str(chain_name or "").strip().lower(), str(chain_id or "").strip().lower()):
        if key in CHAIN_EXPLORER_TEMPLATES:
            return CHAIN_EXPLORER_TEMPLATES[key].format(contract=c)
    return None


def resolve_coingecko_platform(chain_name: str | None, chain_id: str | None = None) -> str | None:
    for key in (str(chain_name or "").strip().lower(), str(chain_id or "").strip().lower()):
        if key in COINGECKO_PLATFORM_BY_CHAIN:
            return COINGECKO_PLATFORM_BY_CHAIN[key]
    return None


def verify_translation_preserves_numbers_and_urls(src_en: str, translated_bn: str) -> bool:
    """Reject Gemini translation if it alters/invents any number or URL (Section 7.12)."""
    if not translated_bn or not translated_bn.strip():
        return False
    # Normalize Bengali digits back to ASCII before comparing numeric tokens
    bn_to_ascii = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
    norm_bn = translated_bn.translate(bn_to_ascii)
    src_nums = sorted(n.replace(",", "") for n in _NUMBER_RE.findall(src_en))
    bn_nums = sorted(n.replace(",", "") for n in _NUMBER_RE.findall(norm_bn))
    if src_nums != bn_nums:
        return False
    src_urls = sorted(_URL_RE.findall(src_en))
    bn_urls = sorted(_URL_RE.findall(translated_bn))
    if src_urls != bn_urls:
        return False
    return True


# ------------------------------------------------------------------
# Structured Upstream HTTP Wrapper (Section 4.2 & Section 20)
# ------------------------------------------------------------------
@dataclass
class UpstreamResult:
    ok: bool
    status_code: int = 0
    data: Any = None
    error_class: str | None = None  # rate_limited | quota_exhausted | auth_failed | not_found | upstream_5xx | network | bad_payload
    retry_after: float | None = None


class UpstreamHttpClient:
    """Single shared HTTP client wrapper delegating Binance traffic through OfficialBinanceClient."""

    USER_AGENT = "BinanceMasterEventBot/2.1.6 (+https://t.me/BinanceMasterEventbot)"

    def __init__(self, http_client: Any | None = None, *, follow_redirects: bool = True) -> None:
        self._client = http_client
        self._owns_client = False
        self._follow_redirects = follow_redirects

    @staticmethod
    def _uses_official_binance_interface(client: Any) -> bool:
        return isinstance(client, OfficialBinanceClient) or (
            client is not None and hasattr(client, "get_json") and not hasattr(client, "get")
        )

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            try:
                if hasattr(self._client, "aclose"):
                    await self._client.aclose()
                elif hasattr(self._client, "close"):
                    await self._client.close()
            finally:
                self._client = None
                self._owns_client = False

    async def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=6.0, read=12.0, write=8.0, pool=6.0),
            headers={"User-Agent": self.USER_AGENT, "Accept": "application/json"},
            follow_redirects=self._follow_redirects,
        )
        self._owns_client = True
        return self._client

    @staticmethod
    async def _get_via_official_binance_client(
        client: Any,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        max_bytes: int | None = None,
    ) -> UpstreamResult:
        """Execute GET JSON via OfficialBinanceClient (preserving 418/429 backoff, headers & SSRF rules)."""
        try:
            extra_kw: dict[str, Any] = {}
            if max_bytes is not None:
                extra_kw["max_bytes"] = int(max_bytes)
            payload = await client.get_json(
                url,
                params=params,
                headers=headers,
                bypass_cache=True,
                raise_on_error=True,
                **extra_kw,
            )
        except FetchError as exc:
            sc = getattr(exc, "status_code", None)
            ra = getattr(exc, "retry_after", None)
            msg_low = str(exc).lower()
            if sc in (429, 418, 403, 202):
                return UpstreamResult(
                    ok=False,
                    status_code=int(sc),
                    error_class="rate_limited",
                    retry_after=float(ra) if ra is not None else None,
                )
            if sc == 401:
                return UpstreamResult(ok=False, status_code=401, error_class="auth_failed")
            if sc == 404:
                return UpstreamResult(ok=False, status_code=404, error_class="not_found")
            if sc is not None and sc >= 500:
                return UpstreamResult(ok=False, status_code=int(sc), error_class="upstream_5xx")
            if sc is None and (ra is not None or "backoff" in msg_low or "negative cache" in msg_low):
                return UpstreamResult(
                    ok=False,
                    status_code=0,
                    error_class="rate_limited",
                    retry_after=float(ra) if ra is not None else 60.0,
                )
            if "invalid json" in msg_low or "non-object json" in msg_low:
                return UpstreamResult(ok=False, status_code=int(sc or 0), error_class="bad_payload")
            return UpstreamResult(ok=False, status_code=int(sc or 0), error_class="network")
        except ValueError:
            return UpstreamResult(ok=False, status_code=0, error_class="auth_failed")
        except Exception as exc:  # noqa: BLE001
            logger.warning("OfficialBinanceClient unexpected failure: %s", type(exc).__name__)
            return UpstreamResult(ok=False, status_code=0, error_class="network")

        if not isinstance(payload, (dict, list)):
            return UpstreamResult(ok=False, status_code=200, error_class="bad_payload")
        return UpstreamResult(ok=True, status_code=200, data=payload)

    async def get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        retries: int = 1,
        max_bytes: int | None = None,
    ) -> UpstreamResult:
        client = await self._get_client()
        if self._uses_official_binance_interface(client):
            return await self._get_via_official_binance_client(
                client,
                url,
                params=params,
                headers=headers,
                max_bytes=max_bytes,
            )

        req_headers = {"User-Agent": self.USER_AGENT, "Accept": "application/json"}
        if headers:
            req_headers.update(headers)

        attempt = 0
        while True:
            attempt += 1
            try:
                resp = await client.get(url, params=params, headers=req_headers)
            except (httpx.TimeoutException, httpx.TransportError, OSError):
                if attempt <= retries:
                    await asyncio.sleep(0.4 * attempt)
                    continue
                return UpstreamResult(ok=False, error_class="network")

            sc = int(resp.status_code)
            if sc in (429, 418):
                ra_raw = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
                ra_val: float | None = None
                if ra_raw:
                    try:
                        ra_val = max(1.0, float(ra_raw))
                    except ValueError:
                        ra_val = None
                body_low = (resp.text or "").lower()
                if "monthly" in body_low or "quota" in body_low or "credit" in body_low:
                    return UpstreamResult(ok=False, status_code=sc, error_class="quota_exhausted", retry_after=ra_val)
                return UpstreamResult(ok=False, status_code=sc, error_class="rate_limited", retry_after=ra_val)

            if sc in (401, 403):
                body_low = (resp.text or "").lower()
                if "quota" in body_low or "limit exceeded" in body_low:
                    return UpstreamResult(ok=False, status_code=sc, error_class="quota_exhausted")
                return UpstreamResult(ok=False, status_code=sc, error_class="auth_failed")

            if sc == 404:
                return UpstreamResult(ok=False, status_code=sc, error_class="not_found")

            if sc >= 500:
                if attempt <= retries:
                    await asyncio.sleep(0.5 * attempt)
                    continue
                return UpstreamResult(ok=False, status_code=sc, error_class="upstream_5xx")

            if sc != 200:
                return UpstreamResult(ok=False, status_code=sc, error_class="bad_payload")

            raw_bytes = resp.content or b""
            if max_bytes is not None and len(raw_bytes) > int(max_bytes):
                return UpstreamResult(ok=False, status_code=sc, error_class="bad_payload")
            try:
                if len(raw_bytes) >= 32_768:
                    parsed = await asyncio.to_thread(lambda: json.loads(raw_bytes.decode("utf-8")))
                else:
                    parsed = resp.json()
            except ValueError:
                return UpstreamResult(ok=False, status_code=sc, error_class="bad_payload")
            return UpstreamResult(ok=True, status_code=200, data=parsed)


# ------------------------------------------------------------------
# CoinGecko 1-to-3 Key Rotation Pool (Section 5)
# ------------------------------------------------------------------
@dataclass
class KeySlotState:
    slot: int
    configured: bool
    status: str = "unknown"  # ok | rate_limited | quota_exhausted | auth_failed | unknown
    last_success_at: datetime | None = None
    last_error_at: datetime | None = None
    last_error_class: str | None = None
    cooldown_until: datetime | None = None
    credits_used: int = 0
    month_key: str = ""


class CoinGeckoKeyPool:
    """Manages 0 to 3 CoinGecko Demo API keys with automatic failover, 30/min throttle & budget tracking.

    Keys are held strictly in memory, sent ONLY in `x-cg-demo-api-key`, and NEVER logged or stored in DB.
    """

    def __init__(
        self,
        keys_by_slot: dict[int, str],
        http_client: UpstreamHttpClient,
        *,
        db: Any | None = None,
        max_calls_per_minute: int = COINGECKO_MAX_CALLS_PER_MINUTE,
    ) -> None:
        self._keys: dict[int, str] = {
            int(k): str(v).strip()
            for k, v in (keys_by_slot or {}).items()
            if int(k) in (1, 2, 3) and str(v or "").strip()
        }
        self._http = http_client
        self._db = db
        self._max_per_min = max(1, int(max_calls_per_minute))
        self._call_times: deque[float] = deque()
        self._slots: dict[int, KeySlotState] = {
            slot: KeySlotState(slot=slot, configured=(slot in self._keys))
            for slot in (1, 2, 3)
        }
        self._lock = asyncio.Lock()

    @property
    def has_any_key(self) -> bool:
        return bool(self._keys)

    def _current_month_key(self, now_dt: datetime) -> str:
        return ensure_utc(now_dt).strftime("%Y-%m")

    def _next_month_start(self, now_dt: datetime) -> datetime:
        u = ensure_utc(now_dt)
        if u.month == 12:
            return datetime(u.year + 1, 1, 1, tzinfo=timezone.utc)
        return datetime(u.year, u.month + 1, 1, tzinfo=timezone.utc)

    def _is_slot_available(self, slot: int, now_dt: datetime) -> bool:
        st = self._slots[slot]
        if not st.configured:
            return False
        if st.status == "auth_failed":
            return False
        if st.cooldown_until is not None and ensure_utc(st.cooldown_until) > now_dt:
            return False
        return True

    def _pick_healthy_slot(self, now_dt: datetime, *, exclude: set[int] | None = None) -> int | None:
        ex = exclude or set()
        for slot in (1, 2, 3):
            if slot in ex:
                continue
            if self._is_slot_available(slot, now_dt):
                return slot
        return None

    def budget_ttl_multiplier(self, now_utc: datetime | None = None) -> int:
        """Lengthen TTLs automatically once active key reaches 70% monthly credit budget (Section 5.5)."""
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        slot = self._pick_healthy_slot(now_dt)
        if slot is None:
            return 2
        st = self._slots[slot]
        if st.credits_used >= COINGECKO_WARN_90_CREDITS:
            return 4
        if st.credits_used >= COINGECKO_WARN_70_CREDITS:
            return 2
        return 1

    async def _persist_slot_health(self, st: KeySlotState) -> None:
        if self._db is not None and hasattr(self._db, "upsert_provider_key_health"):
            try:
                await self._db.upsert_provider_key_health(
                    st.slot,
                    status=st.status,
                    last_success_at=st.last_success_at,
                    last_error_at=st.last_error_at,
                    last_error_class=st.last_error_class,
                    cooldown_until=st.cooldown_until,
                    credits_used_estimate_this_month=st.credits_used,
                    month_key=st.month_key,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("provider_key_health persist skipped for slot=%d: %s", st.slot, type(exc).__name__)

    async def get_json(
        self,
        endpoint_path: str,
        *,
        params: dict[str, Any] | None = None,
        now_utc: datetime | None = None,
        max_bytes: int | None = None,
    ) -> UpstreamResult:
        """Execute one CoinGecko GET with global 30/min throttle and automatic slot rotation."""
        if not self._keys:
            return UpstreamResult(ok=False, error_class="not_configured")

        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        url = f"{COINGECKO_BASE_URL}/{endpoint_path.lstrip('/')}"
        tried: set[int] = set()

        # Up to 2 attempts: initial healthy slot + 1 rotation failover on 429/quota/auth
        for _ in range(3):
            async with self._lock:
                # Global 30 calls/min sliding window guard
                now_m = time.monotonic()
                while self._call_times and (now_m - self._call_times[0]) >= 60.0:
                    self._call_times.popleft()
                if len(self._call_times) >= self._max_per_min:
                    return UpstreamResult(ok=False, error_class="rate_limited", retry_after=15.0)
                slot = self._pick_healthy_slot(now_dt, exclude=tried)
                if slot is None:
                    return UpstreamResult(ok=False, error_class="rate_limited", retry_after=60.0)
                self._call_times.append(now_m)
                key_val = self._keys[slot]

            tried.add(slot)
            res = await self._http.get_json(
                url,
                params=params,
                headers={"x-cg-demo-api-key": key_val},
                retries=0,
                max_bytes=max_bytes,
            )
            st = self._slots[slot]
            cur_mk = self._current_month_key(now_dt)
            if st.month_key != cur_mk:
                st.month_key = cur_mk
                st.credits_used = 0

            if res.ok:
                st.status = "ok"
                st.last_success_at = now_dt
                st.cooldown_until = None
                st.credits_used += 1
                await self._persist_slot_health(st)
                return res

            st.last_error_at = now_dt
            st.last_error_class = res.error_class
            if res.error_class == "rate_limited":
                st.status = "rate_limited"
                cd_sec = res.retry_after if (res.retry_after and res.retry_after > 0) else 60.0
                st.cooldown_until = now_dt + timedelta(seconds=cd_sec)
                logger.warning("CoinGecko slot=%d rate_limited; rotating to next key slot", slot)
                await self._persist_slot_health(st)
                continue
            if res.error_class == "quota_exhausted":
                st.status = "quota_exhausted"
                st.cooldown_until = self._next_month_start(now_dt)
                logger.warning("CoinGecko slot=%d quota_exhausted until next month; rotating", slot)
                await self._persist_slot_health(st)
                continue
            if res.error_class == "auth_failed":
                st.status = "auth_failed"
                st.cooldown_until = None
                logger.warning("CoinGecko slot=%d auth_failed; rotating to next key slot", slot)
                await self._persist_slot_health(st)
                continue
            # not_found / 5xx / network: do not penalize key slot
            await self._persist_slot_health(st)
            return res

        return UpstreamResult(ok=False, error_class="rate_limited", retry_after=60.0)

    def health_summary(self) -> list[dict[str, Any]]:
        """Safe admin health summary — NEVER includes key material or fragments!"""
        out: list[dict[str, Any]] = []
        for slot in (1, 2, 3):
            st = self._slots[slot]
            warning = None
            if st.configured:
                if st.status == "auth_failed":
                    warning = f"key slot {slot} needs checking"
                elif st.credits_used >= COINGECKO_WARN_90_CREDITS:
                    warning = "90%+ monthly budget"
                elif st.credits_used >= COINGECKO_WARN_70_CREDITS:
                    warning = "70%+ monthly budget"
            out.append(
                {
                    "slot": slot,
                    "configured": st.configured,
                    "status": st.status if st.configured else "not_configured",
                    "last_success_at": st.last_success_at,
                    "last_error_at": st.last_error_at,
                    "last_error_class": st.last_error_class,
                    "credits_used_estimate": st.credits_used,
                    "warning": warning,
                }
            )
        return out


# ------------------------------------------------------------------
# Pure-Python Dark-Theme PNG Chart & Bar Renderer (Zero Extra Deps)
# ------------------------------------------------------------------
_FONT_5X7: dict[str, tuple[str, ...]] = {
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00110", "01000", "10000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("01110", "10000", "11110", "10001", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11100", "10010", "10001", "10001", "10001", "10010", "11100"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01110"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "10010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10001", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10001", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    "$": ("00100", "01111", "10100", "01110", "00101", "11110", "00100"),
    ".": ("00000", "00000", "00000", "00000", "00000", "01100", "01100"),
    ",": ("00000", "00000", "00000", "00000", "00000", "00100", "01000"),
    ":": ("00000", "00100", "00100", "00000", "00100", "00100", "00000"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    "+": ("00000", "00100", "00100", "11111", "00100", "00100", "00000"),
    "%": ("11001", "11010", "00100", "00100", "01011", "10011", "00000"),
    "/": ("00001", "00010", "00100", "00100", "01000", "10000", "00000"),
    "(": ("00010", "00100", "01000", "01000", "01000", "00100", "00010"),
    ")": ("01000", "00100", "00010", "00010", "00010", "00100", "01000"),
    " ": ("00000", "00000", "00000", "00000", "00000", "00000", "00000"),
}


class _SimpleCanvas:
    """Fast RGB pixel canvas that encodes directly to a valid PNG using stdlib zlib."""

    def __init__(self, width: int, height: int, bg: tuple[int, int, int] = (24, 26, 32)) -> None:
        self.w = int(width)
        self.h = int(height)
        r, g, b = bg
        self.buf = bytearray(bytes((r, g, b)) * (self.w * self.h))

    def fill_rect(self, x0: int, y0: int, x1: int, y1: int, color: tuple[int, int, int]) -> None:
        cx0 = max(0, min(self.w, int(x0)))
        cx1 = max(0, min(self.w, int(x1)))
        cy0 = max(0, min(self.h, int(y0)))
        cy1 = max(0, min(self.h, int(y1)))
        if cx1 <= cx0 or cy1 <= cy0:
            return
        row_bytes = bytes(color) * (cx1 - cx0)
        stride = self.w * 3
        for y in range(cy0, cy1):
            off = y * stride + cx0 * 3
            self.buf[off : off + len(row_bytes)] = row_bytes

    def hline_dashed(self, x0: int, x1: int, y: int, color: tuple[int, int, int], dash: int = 6) -> None:
        if y < 0 or y >= self.h:
            return
        for x in range(max(0, x0), min(self.w, x1), dash * 2):
            self.fill_rect(x, y, min(x1, x + dash), y + 1, color)

    def draw_text(self, x: int, y: int, text: str, color: tuple[int, int, int], scale: int = 2) -> None:
        cx = int(x)
        cy = int(y)
        for ch in str(text).upper():
            glyph = _FONT_5X7.get(ch, _FONT_5X7[" "])
            for gy, row in enumerate(glyph):
                for gx, bit in enumerate(row):
                    if bit == "1":
                        self.fill_rect(
                            cx + gx * scale,
                            cy + gy * scale,
                            cx + (gx + 1) * scale,
                            cy + (gy + 1) * scale,
                            color,
                        )
            cx += 6 * scale

    def to_png_bytes(self) -> bytes:
        stride = self.w * 3
        raw = bytearray()
        for y in range(self.h):
            raw.append(0)  # filter type 0 (None)
            start = y * stride
            raw.extend(self.buf[start : start + stride])
        comp = zlib.compress(bytes(raw), level=4)

        def _chunk(ctype: bytes, data: bytes) -> bytes:
            crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
            return struct.pack("!I", len(data)) + ctype + data + struct.pack("!I", crc)

        ihdr = struct.pack("!IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", comp) + _chunk(b"IEND", b"")


def render_candlestick_png(
    symbol: str,
    interval: str,
    klines: list[dict[str, Any]],
) -> bytes:
    """Render a crisp dark-theme Binance-style candlestick chart PNG in pure Python."""
    w, h = 800, 440
    bg = (24, 26, 32)
    panel = (30, 35, 41)
    grid = (46, 53, 63)
    green = (22, 199, 132)
    red = (234, 57, 67)
    yellow = (240, 185, 11)
    white = (234, 236, 239)
    muted = (132, 142, 156)

    c = _SimpleCanvas(w, h, bg)
    pl, pt, pr, pb = 24, 54, 676, 386
    c.fill_rect(pl, pt, pr, pb, panel)

    candles = klines[-80:] if len(klines) > 80 else list(klines)
    if not candles:
        c.draw_text(40, 200, f"{symbol} {interval} NO DATA", muted, scale=2)
        return c.to_png_bytes()

    highs = [float(k["high"]) for k in candles]
    lows = [float(k["low"]) for k in candles]
    p_max = max(highs)
    p_min = min(lows)
    span = p_max - p_min
    if span <= 0:
        span = max(abs(p_max) * 0.02, 1e-9)
        p_max += span / 2
        p_min -= span / 2
    else:
        p_max += span * 0.06
        p_min -= span * 0.06
        span = p_max - p_min

    def _y(price: float) -> int:
        ratio = (p_max - price) / span
        return int(pt + ratio * (pb - pt))

    # Horizontal grid + right-side price axis labels
    for i in range(5):
        gy = int(pt + i * (pb - pt) / 4)
        c.fill_rect(pl, gy, pr, gy + 1, grid)
        pval = p_max - (i * span / 4)
        lbl = format_token_price(Decimal(str(pval)))
        c.draw_text(pr + 8, gy - 5, lbl[:11], muted, scale=1)

    # Candlesticks
    n = len(candles)
    slot_w = (pr - pl - 16) / max(1, n)
    body_w = max(2, min(14, int(slot_w * 0.65)))
    for idx, k in enumerate(candles):
        cx = int(pl + 8 + (idx + 0.5) * slot_w)
        o_p = float(k["open"])
        c_p = float(k["close"])
        h_p = float(k["high"])
        l_p = float(k["low"])
        col = green if c_p >= o_p else red
        y_hi, y_lo = _y(h_p), _y(l_p)
        y_o, y_c = _y(o_p), _y(c_p)
        # Wick
        c.fill_rect(cx, min(y_hi, y_lo), cx + 1, max(y_hi, y_lo) + 1, col)
        # Body
        top_b = min(y_o, y_c)
        bot_b = max(y_o, y_c)
        if bot_b == top_b:
            bot_b += 1
        c.fill_rect(cx - body_w // 2, top_b, cx - body_w // 2 + body_w, bot_b + 1, col)

    # Dashed yellow last-price line
    last_close = float(candles[-1]["close"])
    y_last = _y(last_close)
    c.hline_dashed(pl, pr, y_last, yellow, dash=6)
    c.fill_rect(pr + 2, y_last - 7, w - 4, y_last + 8, yellow)
    c.draw_text(pr + 6, y_last - 3, format_token_price(Decimal(str(last_close)))[:11], (24, 26, 32), scale=1)

    # Dhaka time ticks on X-axis
    tick_indices = sorted({0, n // 3, (2 * n) // 3, n - 1})
    for idx in tick_indices:
        cx = int(pl + 8 + (idx + 0.5) * slot_w)
        c.fill_rect(cx, pb, cx + 1, pb + 5, muted)
        dt_u = candles[idx].get("open_time_dt")
        if isinstance(dt_u, datetime):
            loc = ensure_utc(dt_u).astimezone(DHAKA_TZ)
            t_lbl = loc.strftime("%d/%m %H:%M") if interval in ("4h", "1d") else loc.strftime("%H:%M")
            c.draw_text(max(pl, min(pr - 60, cx - 18)), pb + 12, t_lbl, muted, scale=1)

    # Title bar
    c.draw_text(24, 18, f"{symbol} {interval} (DHAKA)", white, scale=2)
    c.draw_text(pr - 150, 22, "BME ALPHA", yellow, scale=1)
    return c.to_png_bytes()


def render_hourly_volume_png(
    symbol: str,
    bars: list[dict[str, Any]],
    *,
    median_vol: Decimal | None = None,
) -> bytes:
    """Render 24h hourly volume bar chart PNG (yellow bar = current incomplete hour)."""
    w, h = 800, 420
    bg = (24, 26, 32)
    panel = (30, 35, 41)
    grid = (46, 53, 63)
    green = (22, 199, 132)
    yellow = (240, 185, 11)
    white = (234, 236, 239)
    muted = (132, 142, 156)

    c = _SimpleCanvas(w, h, bg)
    pl, pt, pr, pb = 24, 54, 684, 366
    c.fill_rect(pl, pt, pr, pb, panel)

    if not bars:
        c.draw_text(40, 190, f"{symbol} NO HOURLY VOLUME", muted, scale=2)
        return c.to_png_bytes()

    vols = [float(b["volume_usd"]) for b in bars]
    v_max = max(vols) if vols else 1.0
    if v_max <= 0:
        v_max = 1.0

    for i in range(4):
        gy = int(pt + i * (pb - pt) / 3)
        c.fill_rect(pl, gy, pr, gy + 1, grid)
        v_lbl = format_compact_usd(Decimal(str(v_max * (1 - i / 3))))
        c.draw_text(pr + 8, gy - 4, v_lbl[:11], muted, scale=1)

    if median_vol is not None and float(median_vol) > 0:
        my = int(pb - (float(median_vol) / v_max) * (pb - pt - 8))
        c.hline_dashed(pl, pr, max(pt, min(pb, my)), muted, dash=5)

    n = len(bars)
    slot_w = (pr - pl - 16) / max(1, n)
    bar_w = max(4, min(22, int(slot_w * 0.72)))
    for idx, b in enumerate(bars):
        cx = int(pl + 8 + (idx + 0.5) * slot_w)
        bh = int((float(b["volume_usd"]) / v_max) * (pb - pt - 10))
        col = yellow if b.get("is_current_incomplete") else green
        c.fill_rect(cx - bar_w // 2, pb - max(2, bh), cx - bar_w // 2 + bar_w, pb, col)
        if idx % 4 == 0 or idx == n - 1:
            dt_u = b.get("open_time_dt")
            if isinstance(dt_u, datetime):
                loc = ensure_utc(dt_u).astimezone(DHAKA_TZ)
                c.draw_text(max(pl, cx - 12), pb + 10, loc.strftime("%H:00"), muted, scale=1)

    c.draw_text(24, 18, f"{symbol} 24H HOURLY VOLUME (DHAKA)", white, scale=2)
    c.draw_text(24, 394, "GREEN: COMPLETE HOUR   YELLOW: CURRENT (INCOMPLETE)", muted, scale=1)
    return c.to_png_bytes()


# ------------------------------------------------------------------
# MarketDataService (Binance Alpha + Spot + CoinGecko + Charts)
# ------------------------------------------------------------------
@dataclass
class CachedFetchResult:
    data: Any
    fetched_at: datetime
    stale: bool = False
    error_class: str | None = None
    source: str = "binance_alpha"


def _lru_get(cache: OrderedDict[Any, Any], key: Any) -> Any | None:
    if key not in cache:
        return None
    cache.move_to_end(key)
    return cache[key]


def _lru_set(cache: OrderedDict[Any, Any], key: Any, value: Any, cap: int) -> None:
    if key in cache:
        cache.move_to_end(key)
    cache[key] = value
    while len(cache) > cap:
        cache.popitem(last=False)


def resolve_picker_support_class(feature: str) -> str:
    return FEATURE_SUPPORT_CLASS.get(str(feature or "").strip(), "class_a")


def build_spot_major_row(symbol: str) -> dict[str, Any]:
    """Synthetic honest Spot-served major descriptor (no fabricated Alpha/price fields)."""
    sym = str(symbol or "").strip().upper()
    name = HYPE_MAJOR_NAME_BY_SYM.get(sym, sym)
    cg_ids = CANONICAL_MAJORS_CG_IDS.get(sym) or ()
    return {
        "registry_id": f"spot:{sym}",
        "token_id": f"spot:{sym}",
        "coingecko_id": next(iter(cg_ids), None),
        "alpha_id": None,
        "spot_base": sym,
        "symbol": sym,
        "name": name,
        "chain_id": None,
        "chain_name": "Spot",
        "contract_address": None,
        "contracts": {},
        "chain_names": {},
        "icon_url": None,
        "decimals": None,
        "denomination": None,
        "mul_point": None,
        "offline": False,
        "offsell": False,
        "listing_time": None,
        "price": None,
        "percent_change_24h": None,
        "volume_24h": None,
        "market_cap": None,
        "fdv": None,
        "liquidity": None,
        "total_supply": None,
        "circulating_supply": None,
        "holders": None,
        "price_high_24h": None,
        "price_low_24h": None,
        "online_tge": False,
        "online_airdrop": False,
        "alpha_listed": False,
        "spot_listed": True,
        "is_spot_only": True,
        "is_copycat": False,
        "is_ambiguous_symbol": False,
        "source": "binance_spot",
    }


def damerau_levenshtein(a: str, b: str) -> int:
    """Optimal String Alignment distance (pure Python stdlib, transpositions cost 1)."""
    la, lb = len(a), len(b)
    if a == b:
        return 0
    if la == 0:
        return lb
    if lb == 0:
        return la
    d = [[0] * (lb + 1) for _ in range(la + 1)]
    for i in range(la + 1):
        d[i][0] = i
    for j in range(lb + 1):
        d[0][j] = j
    for i in range(1, la + 1):
        ai = a[i - 1]
        for j in range(1, lb + 1):
            cost = 0 if ai == b[j - 1] else 1
            best = min(
                d[i - 1][j] + 1,
                d[i][j - 1] + 1,
                d[i - 1][j - 1] + cost,
            )
            if i > 1 and j > 1 and ai == b[j - 2] and a[i - 2] == b[j - 1]:
                best = min(best, d[i - 2][j - 2] + 1)
            d[i][j] = best
    return d[la][lb]


def _sound_normalize_fuzzy(s: str) -> str:
    """Cheap sound-alike & double-letter normalizer for deterministic typo matching."""
    cleaned = re.sub(r"[^a-z0-9]", "", (s or "").lower())
    if not cleaned:
        return ""
    cleaned = cleaned.replace("ph", "f").replace("c", "k")
    return re.sub(r"(.)\1+", r"\1", cleaned)


def _common_prefix_len(a: str, b: str) -> int:
    n = min(len(a), len(b))
    for i in range(n):
        if a[i] != b[i]:
            return i
    return n


def normalize_picker_query(raw: str, known_symbols_upper: set[str] | frozenset[str]) -> tuple[str, str, bool]:
    """Normalize token search input (Section 8.2): trim, collapse spaces, strip $, strip USDT/USDC if base known."""
    collapsed = re.sub(r"\s+", " ", (raw or "").strip())
    if collapsed.startswith("$"):
        collapsed = collapsed[1:].strip()
    upper = collapsed.upper()
    if (
        len(upper) > 4
        and " " not in upper
        and (upper.endswith("USDT") or upper.endswith("USDC"))
        and upper not in known_symbols_upper
    ):
        cand_base = upper[:-4]
        if cand_base in known_symbols_upper:
            collapsed = cand_base
            upper = cand_base
    low = collapsed.lower()
    is_contract = (
        (low.startswith("0x") and len(low) >= 8 and all(c in "0123456789abcdefx" for c in low))
        or (len(low) >= 20 and " " not in low and low.isalnum())
    )
    return low, collapsed, is_contract


@dataclass(frozen=True)
class PickerSearchOutcome:
    kind: str  # exact_list | suggestions | no_match
    matches: tuple[dict[str, Any], ...] = ()
    suggestions: tuple[dict[str, Any], ...] = ()
    defaults: tuple[dict[str, Any], ...] = ()
    not_supported_symbol: str | None = None
    is_contract_query: bool = False
    fetched_at: datetime | None = None
    stale: bool = False


@dataclass(frozen=True)
class AlphaMarketSnapshot:
    """Immutable L1 Alpha market snapshot with precomputed O(1)/fast lookup, hype & fuzzy indexes."""

    fetched_at: datetime
    rows: tuple[dict[str, Any], ...]
    by_token_id: dict[str, dict[str, Any]]
    by_alpha_id: dict[str, dict[str, Any]]
    hot_tokens: tuple[dict[str, Any], ...]
    hype_alpha_live: tuple[dict[str, Any], ...]
    hype_alpha_feed: tuple[dict[str, Any], ...]
    live_symbols_upper: frozenset[str]
    all_symbols_upper: frozenset[str]
    gainers_default: tuple[dict[str, Any], ...]
    losers_default: tuple[dict[str, Any], ...]
    search_index: tuple[tuple[int, str, str, str, str, Decimal, Decimal, dict[str, Any]], ...]
    fuzzy_index: tuple[tuple[str, str, str, str, str, str, int, int, dict[str, Any]], ...]

    @classmethod
    def from_rows(cls, fetched_at: datetime, rows: list[dict[str, Any]]) -> "AlphaMarketSnapshot":
        frozen_rows = tuple(rows)
        by_id: dict[str, dict[str, Any]] = {}
        by_aid: dict[str, dict[str, Any]] = {}
        live_for_hot: list[tuple[Decimal, Decimal, str, str, dict[str, Any]]] = []
        eligible_movers: list[tuple[Decimal, Decimal, str, dict[str, Any]]] = []
        search_idx: list[tuple[int, str, str, str, str, Decimal, Decimal, dict[str, Any]]] = []
        live_syms: set[str] = set()
        all_syms: set[str] = {s for s, _ in HYPE_MAJORS}

        for tk in frozen_rows:
            tid = str(tk.get("token_id") or "")
            if tid:
                by_id[tid] = tk
            aid = str(tk.get("alpha_id") or "").strip().lower()
            if aid:
                by_aid[aid] = tk
            is_dead = 1 if (tk.get("offline") or tk.get("offsell")) else 0
            sym = str(tk.get("symbol") or "").strip()
            sym_u = sym.upper()
            if sym_u:
                all_syms.add(sym_u)
                if not is_dead:
                    live_syms.add(sym_u)
            name_l = str(tk.get("name") or "").lower()
            contract_l = str(tk.get("contract_address") or "").lower()
            vol = to_decimal(tk.get("volume_24h")) or Decimal("0")
            mcap = to_decimal(tk.get("market_cap")) or Decimal("0")
            search_idx.append((is_dead, sym.lower(), name_l, aid, contract_l, vol, mcap, tk))

            if is_dead:
                continue
            price = to_decimal(tk.get("price"))
            if price is not None and price > 0:
                live_for_hot.append((vol, mcap, sym_u, tid, tk))
            pct = to_decimal(tk.get("percent_change_24h"))
            vol_raw = to_decimal(tk.get("volume_24h"))
            if price is not None and price > 0 and pct is not None and vol_raw is not None and vol_raw >= TOP_LOSERS_MIN_VOLUME_USD:
                eligible_movers.append((pct, vol_raw, tid, tk))

        # Deterministic hype ranking: 24h volume desc -> market_cap desc -> symbol asc -> token_id asc
        live_for_hot.sort(key=lambda item: (-item[0], -item[1], item[2], item[3]))
        floored = tuple(item[4] for item in live_for_hot if item[0] >= HYPE_MIN_VOLUME_USD)
        if not floored:
            floored = tuple(item[4] for item in live_for_hot if item[0] > 0)
        hype_live = floored[:100]
        hype_feed = tuple(tk for tk in hype_live if tk.get("alpha_id"))

        # Precompute fuzzy candidate index once per snapshot (pure stdlib tuples)
        hype_pos = {str(tk.get("token_id") or ""): i for i, tk in enumerate(hype_live)}
        fuzzy_rows: list[tuple[str, str, str, str, str, str, int, int, dict[str, Any]]] = []
        for idx, (is_dead, sym_l, name_l, _aid, _cl, _vol, _mcap, tk) in enumerate(search_idx):
            if not sym_l:
                continue
            tid = str(tk.get("token_id") or "")
            h_rank = hype_pos.get(tid, 1000 + idx)
            s_clean = re.sub(r"[^a-z0-9]", "", sym_l)
            n_clean = re.sub(r"[^a-z0-9]", "", name_l)
            fuzzy_rows.append(
                (
                    sym_l,
                    s_clean,
                    _sound_normalize_fuzzy(sym_l),
                    name_l,
                    n_clean,
                    _sound_normalize_fuzzy(name_l),
                    is_dead,
                    h_rank,
                    tk,
                )
            )

        gainers_sorted = sorted(eligible_movers, key=lambda item: (-item[0], -item[1], item[2]))
        losers_sorted = sorted(eligible_movers, key=lambda item: (item[0], -item[1], item[2]))

        return cls(
            fetched_at=ensure_utc(fetched_at),
            rows=frozen_rows,
            by_token_id=by_id,
            by_alpha_id=by_aid,
            hot_tokens=tuple(item[4] for item in live_for_hot[:50]),
            hype_alpha_live=hype_live,
            hype_alpha_feed=hype_feed,
            live_symbols_upper=frozenset(live_syms),
            all_symbols_upper=frozenset(all_syms),
            gainers_default=tuple(item[3] for item in gainers_sorted[:50]),
            losers_default=tuple(item[3] for item in losers_sorted[:50]),
            search_index=tuple(search_idx),
            fuzzy_index=tuple(fuzzy_rows),
        )


class MarketDataService:
    """Unified cached market data service powering Tools, Alerts, and Details."""

    def __init__(
        self,
        *,
        db: Any,
        http_client: OfficialBinanceClient | httpx.AsyncClient | Any | None = None,
        coingecko_http_client: httpx.AsyncClient | None = None,
        coingecko_keys: dict[int, str] | None = None,
        price_service: Any | None = None,
        gemini: Any | None = None,
        backers_provider_key: str = "",
        unlocks_provider_key: str = "",
        upcoming_provider_key: str = "",
    ) -> None:
        self.db = db
        self.http = UpstreamHttpClient(http_client)
        # OfficialBinanceClient restricts hosts to *.binance.com, so CoinGecko uses a separate httpx client
        if coingecko_http_client is not None:
            cg_client = coingecko_http_client
        elif (
            http_client is not None
            and hasattr(http_client, "get")
            and not UpstreamHttpClient._uses_official_binance_interface(http_client)
        ):
            cg_client = http_client
        else:
            cg_client = None
        self._cg_http = UpstreamHttpClient(cg_client, follow_redirects=False)
        self.cg_pool = CoinGeckoKeyPool(coingecko_keys or {}, self._cg_http, db=db)
        self.price_service = price_service
        self.gemini = gemini
        # Optional future paid provider slots (never logged or exposed)
        self._backers_provider_configured = bool((backers_provider_key or "").strip())
        self._unlocks_provider_configured = bool((unlocks_provider_key or "").strip())
        self._upcoming_provider_configured = bool((upcoming_provider_key or "").strip())

        # Shared L1 immutable snapshot + singleflight locks + SWR background tasks
        self._alpha_list_lock = asyncio.Lock()
        self._alpha_snapshot: AlphaMarketSnapshot | None = None
        self._alpha_refresh_task: asyncio.Task[Any] | None = None
        self._alpha_db_task: asyncio.Task[Any] | None = None
        self._alpha_list_backoff_until: float = 0.0
        self._alpha_list_last_error: str | None = None

        self._ticker_locks: dict[str, asyncio.Lock] = {}
        self._ticker_refresh_tasks: dict[str, asyncio.Task[Any]] = {}
        self._klines_locks: dict[tuple[str, str, int], asyncio.Lock] = {}
        self._klines_refresh_tasks: dict[tuple[str, str, int], asyncio.Task[Any]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()

        self._ticker_cache: OrderedDict[str, tuple[datetime, dict[str, Any]]] = OrderedDict()
        self._klines_cache: OrderedDict[tuple[str, str, int], tuple[datetime, list[dict[str, Any]]]] = OrderedDict()
        self._exchange_info_cache: tuple[datetime, set[str]] | None = None
        self._chart_png_cache: OrderedDict[tuple[str, str, int], bytes] = OrderedDict()
        self._hourly_png_cache: OrderedDict[tuple[str, int], bytes] = OrderedDict()
        self._photo_file_id_cache: OrderedDict[tuple[str, str, str, int], str] = OrderedDict()
        self._cg_detail_cache: OrderedDict[str, tuple[datetime, dict[str, Any]]] = OrderedDict()
        self._cg_search_cache: OrderedDict[str, tuple[datetime, list[dict[str, Any]]]] = OrderedDict()
        self._bn_desc_cache: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._spot_price_cache: OrderedDict[str, tuple[datetime, Decimal | None]] = OrderedDict()

        # Universal Token Registry & Multi-Venue State (v2.1.4 + v2.1.5 SWR/off-loop build)
        self._registry_lock = asyncio.Lock()
        self._registry_snapshot: RegistrySnapshot | None = None
        self._registry_alpha_stamp: datetime | None = None
        self._registry_alpha_digest: str | None = None
        self._last_alpha_digest: str | None = None
        self._last_alpha_db_upsert_mono: float = 0.0
        self._registry_db_loaded: bool = False
        self._registry_ready: bool = False
        self.last_registry_build_ms: float = 0.0
        self._allow_bg_catalog_refresh: bool = False
        self._registry_refresh_task: asyncio.Task[Any] | None = None
        self._registry_rebuild_task: asyncio.Task[Any] | None = None
        self._catalog_backoff_until: dict[str, float] = {}
        self._cg_coin_list_cache: tuple[datetime, list[dict[str, Any]]] | None = None
        self._cg_markets_cache: tuple[datetime, list[dict[str, Any]]] | None = None
        self._spot_universe_cache: tuple[datetime, set[str]] | None = None
        self._venue_symbols_cache: tuple[datetime, dict[str, set[str]]] | None = None
        self._dex_tokens_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._dex_pool_cache: OrderedDict[tuple[str, str], tuple[datetime, dict[str, Any]]] = OrderedDict()
        self._venue_backoff_until: dict[str, float] = {}
        self._spot_24hr_cache: OrderedDict[str, tuple[datetime, dict[str, Any]]] = OrderedDict()
        self._universal_quote_cache: OrderedDict[str, tuple[datetime, dict[str, Any]]] = OrderedDict()
        self._universal_quote_locks: dict[str, asyncio.Lock] = {}
        self._search_cache: OrderedDict[tuple[str, str, int], tuple[datetime, Any]] = OrderedDict()
        self._capability_cache: OrderedDict[tuple[str, str], tuple[datetime, dict[str, Any]]] = OrderedDict()

        # Bounded off-loop executors for PNG rendering and 20k-entry RegistrySnapshot builds
        self._png_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bme_png")
        self._build_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bme_reg")

        # Health telemetry
        self.binance_last_list_ok: datetime | None = None
        self.binance_token_count: int = 0
        self.binance_last_ticker_ok: datetime | None = None
        self.binance_last_klines_ok: datetime | None = None
        self.binance_last_agg_ok: datetime | None = None
        self.spot_last_ok: datetime | None = None
        self.spot_symbol_count: int = 0
        self.cg_list_last_ok: datetime | None = None
        self.cg_markets_last_ok: datetime | None = None
        self.venues_last_ok: datetime | None = None
        self.dex_on_demand_hits: int = 0
        self.unit_discrepancy_count: int = 0
        self.upstream_calls: dict[str, int] = {
            "alpha_list": 0,
            "alpha_ticker": 0,
            "alpha_klines": 0,
            "alpha_agg_trades": 0,
            "binance_spot_catalog": 0,
            "binance_spot_klines": 0,
            "binance_spot_trades": 0,
            "cex_catalog": 0,
            "cex_klines": 0,
            "cex_trades": 0,
            "dex_lookup": 0,
            "coingecko": 0,
        }

    @property
    def _alpha_list_cache(self) -> tuple[datetime, list[dict[str, Any]]] | None:
        if self._alpha_snapshot is None:
            return None
        return (self._alpha_snapshot.fetched_at, list(self._alpha_snapshot.rows))

    @_alpha_list_cache.setter
    def _alpha_list_cache(self, val: tuple[datetime, list[dict[str, Any]]] | None) -> None:
        if val is None:
            self._alpha_snapshot = None
        else:
            fetched_at, rows = val
            self._alpha_snapshot = AlphaMarketSnapshot.from_rows(fetched_at, list(rows))

    def _track_bg_task(self, coro: Any, *, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def close(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()
        try:
            self._png_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:  # noqa: BLE001
            pass
        try:
            self._build_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:  # noqa: BLE001
            pass
        await self._cg_http.close()
        await self.http.close()

    # --- Token Normalization ---
    @staticmethod
    def _normalize_alpha_token_row(raw: dict[str, Any]) -> dict[str, Any] | None:
        tid = str(raw.get("tokenId") or raw.get("token_id") or "").strip()
        sym = str(raw.get("symbol") or "").strip()
        if not tid and sym:
            tid = f"{raw.get('chainId', '0')}:{raw.get('contractAddress', sym)}"
        if not tid or not sym:
            return None

        lt_raw = raw.get("listingTime") or raw.get("listing_time")
        listing_dt: datetime | None = None
        if isinstance(lt_raw, datetime):
            listing_dt = ensure_utc(lt_raw)
        elif lt_raw is not None:
            try:
                ms = int(lt_raw)
                if ms > 10_000_000_000:
                    listing_dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
                elif ms > 1_000_000_000:
                    listing_dt = datetime.fromtimestamp(float(ms), tz=timezone.utc)
            except (TypeError, ValueError):
                listing_dt = None

        holders_raw = raw.get("holders")
        holders_int: int | None = None
        if holders_raw is not None:
            try:
                holders_int = int(Decimal(str(holders_raw)))
            except (InvalidOperation, ValueError):
                holders_int = None

        dec_raw = raw.get("decimals")
        dec_int: int | None = None
        if dec_raw is not None:
            try:
                dec_int = int(dec_raw)
            except (TypeError, ValueError):
                dec_int = None

        return {
            "token_id": tid,
            "alpha_id": str(raw.get("alphaId") or raw.get("alpha_id") or "").strip() or None,
            "symbol": sym,
            "name": str(raw.get("name") or sym).strip(),
            "chain_id": str(raw.get("chainId") or raw.get("chain_id") or "").strip() or None,
            "chain_name": str(raw.get("chainName") or raw.get("chain_name") or "").strip() or None,
            "contract_address": str(raw.get("contractAddress") or raw.get("contract_address") or "").strip() or None,
            "icon_url": str(raw.get("iconUrl") or raw.get("icon_url") or "").strip() or None,
            "decimals": dec_int,
            "denomination": to_decimal(raw.get("denomination")),
            "mul_point": to_decimal(raw.get("mulPoint") if "mulPoint" in raw else raw.get("mul_point")),
            "offline": bool(raw.get("offline", False)),
            "offsell": bool(raw.get("offsell", False)),
            "listing_time": listing_dt,
            "price": to_decimal(raw.get("price")),
            "percent_change_24h": to_decimal(
                raw.get("percentChange24h") if "percentChange24h" in raw else raw.get("percent_change_24h")
            ),
            "volume_24h": to_decimal(
                raw.get("volume24h") if "volume24h" in raw else raw.get("volume_24h")
            ),
            "market_cap": to_decimal(
                raw.get("marketCap") if "marketCap" in raw else raw.get("market_cap")
            ),
            "fdv": to_decimal(raw.get("fdv")),
            "liquidity": to_decimal(raw.get("liquidity")),
            "total_supply": to_decimal(
                raw.get("totalSupply") if "totalSupply" in raw else raw.get("total_supply")
            ),
            "circulating_supply": to_decimal(
                raw.get("circulatingSupply") if "circulatingSupply" in raw else raw.get("circulating_supply")
            ),
            "holders": holders_int,
            "price_high_24h": to_decimal(
                raw.get("priceHigh24h") if "priceHigh24h" in raw else raw.get("price_high_24h")
            ),
            "price_low_24h": to_decimal(
                raw.get("priceLow24h") if "priceLow24h" in raw else raw.get("price_low_24h")
            ),
            "online_tge": bool(raw.get("onlineTge") if "onlineTge" in raw else raw.get("online_tge", False)),
            "online_airdrop": bool(
                raw.get("onlineAirdrop") if "onlineAirdrop" in raw else raw.get("online_airdrop", False)
            ),
        }

    def is_alpha_list_cold(self, *, now_utc: datetime | None = None) -> bool:
        """True when neither a fresh nor an SWR-servable L1 snapshot is present."""
        snap = self._alpha_snapshot
        if snap is None:
            return True
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        age_s = max(0.0, (now_dt - snap.fetched_at).total_seconds())
        return age_s >= ALPHA_LIST_SWR_GRACE_SECONDS and time.monotonic() >= self._alpha_list_backoff_until

    def is_klines_cold(self, token: dict[str, Any], interval: str, *, limit: int = 96, now_utc: datetime | None = None) -> bool:
        iv = VALID_CHART_INTERVALS.get(str(interval or "").strip().lower())
        if not iv:
            return False
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        rid = str(token.get("registry_id") or token.get("token_id") or "").strip()
        if rid:
            r_hit = self._klines_cache.get((rid, iv, int(limit), "routed"))
            if r_hit is not None:
                return max(0.0, (now_dt - r_hit[0]).total_seconds()) >= ALPHA_KLINES_SWR_GRACE_SECONDS
        pair = self.resolve_alpha_pair_symbol(token)
        if pair:
            hit = self._klines_cache.get((pair, iv, int(limit)))
            if hit is not None:
                return max(0.0, (now_dt - hit[0]).total_seconds()) >= ALPHA_KLINES_SWR_GRACE_SECONDS
        return True

    def get_cached_photo_file_id(self, kind: str, token_id: str, variant: str, bucket_ms: int) -> str | None:
        return _lru_get(self._photo_file_id_cache, (kind, str(token_id), str(variant), int(bucket_ms)))

    def cache_photo_file_id(self, kind: str, token_id: str, variant: str, bucket_ms: int, file_id: str) -> None:
        if file_id:
            _lru_set(
                self._photo_file_id_cache,
                (kind, str(token_id), str(variant), int(bucket_ms)),
                str(file_id),
                LRU_PHOTO_FILE_ID_CAP,
            )

    def _schedule_alpha_db_upsert(self, rows: list[dict[str, Any]], fetched_at: datetime) -> None:
        if self.db is None or not hasattr(self.db, "upsert_alpha_tokens"):
            return
        if self._alpha_db_task is not None and not self._alpha_db_task.done():
            return

        async def _persist() -> None:
            try:
                await self.db.upsert_alpha_tokens(rows, now_utc=fetched_at)
            except Exception as exc:  # noqa: BLE001
                logger.debug("alpha_tokens DB upsert skipped: %s", type(exc).__name__)

        self._alpha_db_task = self._track_bg_task(_persist(), name="alpha_db_upsert")

    def _schedule_alpha_refresh(self) -> None:
        if self._alpha_refresh_task is not None and not self._alpha_refresh_task.done():
            return
        if time.monotonic() < self._alpha_list_backoff_until:
            return

        async def _bg() -> None:
            try:
                await self.get_alpha_token_list(force_refresh=True)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Background Alpha SWR refresh skipped: %s", type(exc).__name__)

        self._alpha_refresh_task = self._track_bg_task(_bg(), name="alpha_swr_refresh")

    async def warmup(self, *, defer_network_refresh: bool = False) -> dict[str, Any]:
        """Startup / background prewarm: L2 DB -> off-loop L1 RAM build -> optional upstream refresh."""
        now_dt = datetime.now(timezone.utc)
        self._allow_bg_catalog_refresh = True
        if self._alpha_snapshot is None and self.db is not None and hasattr(self.db, "list_alpha_tokens"):
            try:
                db_rows = await self.db.list_alpha_tokens(include_offline=True)
                if db_rows:
                    fb_dt = ensure_utc(db_rows[0].get("raw_updated_at") or now_dt)
                    if len(db_rows) > 100:
                        self._alpha_snapshot = await asyncio.to_thread(
                            AlphaMarketSnapshot.from_rows, fb_dt, db_rows
                        )
                    else:
                        self._alpha_snapshot = AlphaMarketSnapshot.from_rows(fb_dt, db_rows)
                    self.binance_token_count = len(db_rows)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Alpha L2 DB prewarm skipped: %s", type(exc).__name__)
        await self.load_registry_from_db()
        # Build immediate off-loop snapshot from persisted L2 catalogs BEFORE network calls so taps are fast at t=0
        snap = await self._rebuild_registry_snapshot_async(now_utc=now_dt)
        if defer_network_refresh:
            # Defer CoinGecko/10-CEX/Alpha network refreshes past startup grace window so taps at t=0-90s have 0 contention
            res = (
                CachedFetchResult(data=list(self._alpha_snapshot.rows), fetched_at=self._alpha_snapshot.fetched_at, stale=False)
                if self._alpha_snapshot is not None
                else CachedFetchResult(data=[], fetched_at=now_dt, stale=True)
            )
            return {
                "count": len(res.data or []),
                "registry_count": len(snap.entries) if snap else 0,
                "build_ms": round(self.last_registry_build_ms, 1),
                "stale": res.stale,
                "deferred_network": True,
            }
        res = await self.get_alpha_token_list(force_refresh=True)
        try:
            snap = await self.ensure_registry(force_catalog_refresh=True, now_utc=now_dt)
        except Exception as exc:  # noqa: BLE001
            logger.debug("World registry warmup skipped: %s", type(exc).__name__)
            snap = await self._rebuild_registry_snapshot_async(now_utc=now_dt)
        if self._alpha_db_task is not None and not self._alpha_db_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._alpha_db_task), timeout=5.0)
            except Exception:  # noqa: BLE001
                pass
        return {
            "count": len(res.data or []),
            "registry_count": len(snap.entries) if snap else 0,
            "build_ms": round(self.last_registry_build_ms, 1),
            "stale": res.stale,
        }

    # --- Universal Registry & Multi-Venue Catalog Loaders (v2.1.4) ---
    _ALLOWLISTED_DIRECT_HOSTS: frozenset[str] = frozenset(
        ALLOWED_EXTERNAL_PRICE_HOSTS
        | {"api-gcp.binance.com", "data-api.binance.vision", "www.binance.com", "api.binance.com"}
    )

    def _is_venue_cooling_down(self, venue: str) -> bool:
        until = self._venue_backoff_until.get(venue, 0.0)
        return until > time.monotonic()

    def _mark_venue_backoff(self, venue: str, retry_after: float | None, *, default_seconds: float = 600.0) -> None:
        wait = float(retry_after) if (retry_after is not None and retry_after > 0) else float(default_seconds)
        self._venue_backoff_until[venue] = time.monotonic() + min(max(wait, 60.0), 3600.0)

    async def _allowlisted_get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        timeout: float = CEX_KL_TRADES_TIMEOUT_SECONDS,
        max_bytes: int | None = None,
        source: str = "public",
    ) -> UpstreamResult:
        host = (urlparse(url).hostname or "").lower()
        if host not in self._ALLOWLISTED_DIRECT_HOSTS:
            return UpstreamResult(ok=False, error_class="auth_failed")
        if self._is_venue_cooling_down(source):
            return UpstreamResult(ok=False, error_class="rate_limited")
        use_binance = host.endswith(".binance.com") or host.endswith(".binance.vision")
        client = self.http if use_binance else self._cg_http
        try:
            res = await asyncio.wait_for(
                client.get_json(url, params=params, retries=0, max_bytes=max_bytes),
                timeout=max(0.2, float(timeout)),
            )
        except asyncio.TimeoutError:
            return UpstreamResult(ok=False, error_class="network")
        except Exception as exc:  # noqa: BLE001
            logger.debug("Allowlisted GET failed for %s: %s", source, type(exc).__name__)
            return UpstreamResult(ok=False, error_class="network")
        if res.error_class in ("rate_limited", "quota_exhausted"):
            self._mark_venue_backoff(source, res.retry_after)
        return res

    async def load_registry_from_db(self) -> None:
        if self._registry_db_loaded:
            return
        self._registry_db_loaded = True
        if self.db is None or not hasattr(self.db, "load_market_snapshot"):
            return
        try:
            spot_snap, cg_list_snap, cg_mkt_snap, venue_snap = await asyncio.gather(
                self.db.load_market_snapshot("binance_spot_universe"),
                self.db.load_market_snapshot("cg_coin_list"),
                self.db.load_market_snapshot("cg_markets"),
                self.db.load_market_snapshot("venue_symbols"),
                return_exceptions=True,
            )
            def _extract_payload(row: Any, expected_type: type | tuple[type, ...]) -> Any:
                if not isinstance(row, dict):
                    return None
                val = row.get("payload_json") if row.get("payload_json") is not None else row.get("payload")
                return val if isinstance(val, expected_type) else None

            if (p_spot := _extract_payload(spot_snap, list)) is not None:
                dt = ensure_utc(spot_snap.get("fetched_at") or datetime.now(timezone.utc))
                syms = {str(s).strip().upper() for s in p_spot if s}
                if syms:
                    self._spot_universe_cache = (dt, syms)
                    self.spot_last_ok = dt
                    self.spot_symbol_count = len(syms)
            if (p_list := _extract_payload(cg_list_snap, list)) is not None:
                dt = ensure_utc(cg_list_snap.get("fetched_at") or datetime.now(timezone.utc))
                rows = [r for r in p_list if isinstance(r, dict)]
                if rows:
                    self._cg_coin_list_cache = (dt, rows)
                    self.cg_list_last_ok = dt
            if (p_mkts := _extract_payload(cg_mkt_snap, list)) is not None:
                dt = ensure_utc(cg_mkt_snap.get("fetched_at") or datetime.now(timezone.utc))
                rows = [r for r in p_mkts if isinstance(r, dict)]
                if rows:
                    self._cg_markets_cache = (dt, rows)
                    self.cg_markets_last_ok = dt
            if (p_ven := _extract_payload(venue_snap, dict)) is not None:
                dt = ensure_utc(venue_snap.get("fetched_at") or datetime.now(timezone.utc))
                vs = {
                    str(k): {str(s).strip().upper() for s in v if s}
                    for k, v in p_ven.items()
                    if isinstance(v, (list, set, tuple))
                }
                if vs:
                    self._venue_symbols_cache = (dt, vs)
                    self.venues_last_ok = dt
        except Exception as exc:  # noqa: BLE001
            logger.debug("L2 market_snapshot_cache hydrate skipped: %s", type(exc).__name__)

    def _rebuild_registry_snapshot(self, *, now_utc: datetime | None = None) -> RegistrySnapshot:
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        t_b0 = time.monotonic()
        alpha_snap = self._alpha_snapshot
        alpha_rows = list(alpha_snap.rows) if alpha_snap is not None else []
        alpha_fetched_at = alpha_snap.fetched_at if alpha_snap is not None else None
        cg_list = list(self._cg_coin_list_cache[1]) if self._cg_coin_list_cache is not None else []
        cg_list_dt = self._cg_coin_list_cache[0] if self._cg_coin_list_cache is not None else None
        cg_mkts = list(self._cg_markets_cache[1]) if self._cg_markets_cache is not None else []
        cg_mkts_dt = self._cg_markets_cache[0] if self._cg_markets_cache is not None else None
        spot_bases = set(self._spot_universe_cache[1]) if self._spot_universe_cache is not None else set()
        spot_dt = self._spot_universe_cache[0] if self._spot_universe_cache is not None else None
        venue_syms = dict(self._venue_symbols_cache[1]) if self._venue_symbols_cache is not None else {}

        snap = RegistrySnapshot.build(
            alpha_rows=alpha_rows,
            alpha_fetched_at=alpha_fetched_at,
            cg_coin_list=cg_list,
            cg_list_fetched_at=cg_list_dt,
            cg_markets=cg_mkts,
            cg_markets_fetched_at=cg_mkts_dt,
            spot_bases=spot_bases,
            spot_fetched_at=spot_dt,
            venue_symbols=venue_syms,
            dex_tokens=dict(self._dex_tokens_cache),
            now_utc=now_dt,
        )
        self.last_registry_build_ms = max(0.0, (time.monotonic() - t_b0) * 1000.0)
        self._registry_snapshot = snap
        self._registry_alpha_stamp = alpha_fetched_at
        self._registry_alpha_digest = self._last_alpha_digest
        self._registry_ready = True
        self._global_movers_cache = None
        return snap

    async def _rebuild_registry_snapshot_async(self, *, now_utc: datetime | None = None) -> RegistrySnapshot:
        """Build 20k-entry RegistrySnapshot off the asyncio event loop and swap atomically."""
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        alpha_snap = self._alpha_snapshot
        alpha_rows = list(alpha_snap.rows) if alpha_snap is not None else []
        alpha_fetched_at = alpha_snap.fetched_at if alpha_snap is not None else None
        cg_list = list(self._cg_coin_list_cache[1]) if self._cg_coin_list_cache is not None else []
        cg_list_dt = self._cg_coin_list_cache[0] if self._cg_coin_list_cache is not None else None
        cg_mkts = list(self._cg_markets_cache[1]) if self._cg_markets_cache is not None else []
        cg_mkts_dt = self._cg_markets_cache[0] if self._cg_markets_cache is not None else None
        spot_bases = set(self._spot_universe_cache[1]) if self._spot_universe_cache is not None else set()
        spot_dt = self._spot_universe_cache[0] if self._spot_universe_cache is not None else None
        venue_syms = dict(self._venue_symbols_cache[1]) if self._venue_symbols_cache is not None else {}
        dex_tokens = dict(self._dex_tokens_cache)

        total_est = len(cg_list) + len(alpha_rows)
        t_b0 = time.monotonic()
        if total_est > 200:
            loop = asyncio.get_running_loop()
            snap = await loop.run_in_executor(
                self._build_executor,
                lambda: RegistrySnapshot.build(
                    alpha_rows=alpha_rows,
                    alpha_fetched_at=alpha_fetched_at,
                    cg_coin_list=cg_list,
                    cg_list_fetched_at=cg_list_dt,
                    cg_markets=cg_mkts,
                    cg_markets_fetched_at=cg_mkts_dt,
                    spot_bases=spot_bases,
                    spot_fetched_at=spot_dt,
                    venue_symbols=venue_syms,
                    dex_tokens=dex_tokens,
                    now_utc=now_dt,
                ),
            )
        else:
            snap = RegistrySnapshot.build(
                alpha_rows=alpha_rows,
                alpha_fetched_at=alpha_fetched_at,
                cg_coin_list=cg_list,
                cg_list_fetched_at=cg_list_dt,
                cg_markets=cg_mkts,
                cg_markets_fetched_at=cg_mkts_dt,
                spot_bases=spot_bases,
                spot_fetched_at=spot_dt,
                venue_symbols=venue_syms,
                dex_tokens=dex_tokens,
                now_utc=now_dt,
            )
        self.last_registry_build_ms = max(0.0, (time.monotonic() - t_b0) * 1000.0)
        self._registry_snapshot = snap
        self._registry_alpha_stamp = alpha_fetched_at
        self._registry_alpha_digest = self._last_alpha_digest
        self._registry_ready = True
        self._global_movers_cache = None
        return snap

    def _schedule_registry_rebuild(self) -> None:
        if self._registry_rebuild_task is not None and not self._registry_rebuild_task.done():
            return

        async def _bg() -> None:
            try:
                await self._rebuild_registry_snapshot_async()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Background registry rebuild skipped: %s", type(exc).__name__)

        self._registry_rebuild_task = self._track_bg_task(_bg(), name="registry_offloop_rebuild")

    async def _save_snapshot_async(self, key: str, payload: Any, source: str, fetched_at: datetime) -> None:
        if self.db is not None and hasattr(self.db, "save_market_snapshot"):
            try:
                cnt = len(payload) if isinstance(payload, (list, dict, set, tuple)) else 0
                await self.db.save_market_snapshot(key, payload, item_count=cnt, fetched_at=fetched_at)
            except Exception as exc:  # noqa: BLE001
                logger.debug("save_market_snapshot %s skipped: %s", key, type(exc).__name__)

    async def _refresh_spot_universe(self, now_dt: datetime) -> bool:
        self.upstream_calls["binance_spot_catalog"] += 1
        for url in (BINANCE_SPOT_EXCHANGE_INFO_PRIMARY, BINANCE_SPOT_EXCHANGE_INFO_FALLBACK):
            res = await self._allowlisted_get_json(
                url,
                params={"permissions": "SPOT"},
                timeout=12.0,
                max_bytes=SPOT_EXCHANGE_INFO_MAX_BYTES,
                source="binance_spot_catalog",
            )
            if res.ok and isinstance(res.data, dict) and isinstance(res.data.get("symbols"), list):
                bases: set[str] = set()
                for s in res.data["symbols"]:
                    if not isinstance(s, dict):
                        continue
                    status_u = str(s.get("status") or "TRADING").upper()
                    if status_u != "TRADING":
                        continue
                    b = str(s.get("baseAsset") or "").strip().upper()
                    q_a = str(s.get("quoteAsset") or "").strip().upper()
                    if b and (not q_a or q_a in ("USDT", "USDC", "FDUSD", "BUSD", "BTC", "BNB", "ETH")):
                        bases.add(b)
                if bases:
                    self._spot_universe_cache = (now_dt, bases)
                    self.spot_last_ok = now_dt
                    self.spot_symbol_count = len(bases)
                    await self._save_snapshot_async("binance_spot_universe", sorted(bases), "binance_spot", now_dt)
                    return True
        return False

    async def _cg_catalog_get_json(
        self,
        endpoint_path: str,
        *,
        params: dict[str, Any] | None,
        now_dt: datetime,
        max_bytes: int | None = None,
        timeout: float = 10.0,
    ) -> UpstreamResult:
        self.upstream_calls["coingecko"] += 1
        if self.cg_pool.has_any_key:
            try:
                return await asyncio.wait_for(
                    self.cg_pool.get_json(endpoint_path, params=params, now_utc=now_dt, max_bytes=max_bytes),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                return UpstreamResult(ok=False, error_class="network")
        return await self._allowlisted_get_json(
            f"{COINGECKO_BASE_URL}/{endpoint_path.lstrip('/')}",
            params=params,
            timeout=timeout,
            max_bytes=max_bytes,
            source="coingecko_public",
        )

    async def _refresh_cg_coin_list(self, now_dt: datetime) -> bool:
        res = await self._cg_catalog_get_json(
            "coins/list",
            params={"include_platform": "true"},
            now_dt=now_dt,
            max_bytes=CATALOG_MAX_BYTES,
            timeout=12.0,
        )
        if res.ok and isinstance(res.data, list) and res.data:
            compact: list[dict[str, Any]] = []
            for item in res.data:
                if not isinstance(item, dict) or not item.get("id") or not item.get("symbol"):
                    continue
                plat = item.get("platforms")
                compact.append(
                    {
                        "id": str(item["id"]).strip(),
                        "symbol": str(item["symbol"]).strip(),
                        "name": str(item.get("name") or item["symbol"]).strip(),
                        "platforms": plat if isinstance(plat, dict) else {},
                    }
                )
            if compact:
                self._cg_coin_list_cache = (now_dt, compact)
                self.cg_list_last_ok = now_dt
                await self._save_snapshot_async("cg_coin_list", compact, "coingecko", now_dt)
                return True
        return False

    async def _refresh_cg_markets(self, now_dt: datetime) -> bool:
        all_rows: list[dict[str, Any]] = []
        for page_num in (1, 2):
            res = await self._cg_catalog_get_json(
                "coins/markets",
                params={
                    "vs_currency": "usd",
                    "order": "market_cap_desc",
                    "per_page": 250,
                    "page": page_num,
                    "sparkline": "false",
                    "price_change_percentage": "24h",
                },
                now_dt=now_dt,
                max_bytes=CATALOG_MAX_BYTES,
                timeout=8.0,
            )
            if not res.ok or not isinstance(res.data, list):
                if page_num == 1:
                    return False
                break
            for item in res.data:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                all_rows.append(
                    {
                        "id": str(item["id"]).strip(),
                        "symbol": str(item.get("symbol") or "").strip(),
                        "name": str(item.get("name") or "").strip(),
                        "current_price": item.get("current_price"),
                        "market_cap": item.get("market_cap"),
                        "market_cap_rank": item.get("market_cap_rank"),
                        "total_volume": item.get("total_volume"),
                        "price_change_percentage_24h": item.get("price_change_percentage_24h"),
                        "high_24h": item.get("high_24h"),
                        "low_24h": item.get("low_24h"),
                        "circulating_supply": item.get("circulating_supply"),
                        "total_supply": item.get("total_supply"),
                        "image": item.get("image"),
                    }
                )
        if all_rows:
            self._cg_markets_cache = (now_dt, all_rows)
            self.cg_markets_last_ok = now_dt
            await self._save_snapshot_async("cg_markets", all_rows, "coingecko", now_dt)
            return True
        return False

    async def _refresh_venue_symbols(self, now_dt: datetime) -> bool:
        self.upstream_calls["cex_catalog"] += 1

        async def _load_one(venue: str, url: str, params: dict[str, Any] | None = None) -> tuple[str, set[str]]:
            res = await self._allowlisted_get_json(
                url, params=params, timeout=5.0, max_bytes=CATALOG_MAX_BYTES, source=f"cex_cat:{venue}"
            )
            out: set[str] = set()
            if not res.ok or res.data is None:
                return venue, out
            data = res.data
            if venue == "okx" and isinstance(data, dict):
                for row in data.get("data") or []:
                    if isinstance(row, dict) and str(row.get("state") or "").lower() == "live":
                        q_c = str(row.get("quoteCcy") or "").upper()
                        b_c = str(row.get("baseCcy") or "").strip().upper()
                        if b_c and q_c in ("USDT", "USDC", "USD"):
                            out.add(b_c)
            elif venue == "bybit" and isinstance(data, dict):
                rows = ((data.get("result") or {}) if isinstance(data.get("result"), dict) else {}).get("list") or []
                for row in rows:
                    if isinstance(row, dict) and str(row.get("status") or "") == "Trading":
                        q_c = str(row.get("quoteCoin") or "").upper()
                        b_c = str(row.get("baseCoin") or "").strip().upper()
                        if b_c and q_c in ("USDT", "USDC"):
                            out.add(b_c)
            elif venue == "mexc" and isinstance(data, dict):
                for sym_s in data.get("data") or []:
                    s_u = str(sym_s or "").strip().upper()
                    for suffix in ("USDT", "USDC"):
                        if s_u.endswith(suffix) and len(s_u) > len(suffix):
                            out.add(s_u[: -len(suffix)])
                            break
            elif venue == "gateio" and isinstance(data, list):
                for row in data:
                    if isinstance(row, dict) and str(row.get("trade_status") or "").lower() == "tradable":
                        q_c = str(row.get("quote") or "").upper()
                        b_c = str(row.get("base") or "").strip().upper()
                        if b_c and q_c in ("USDT", "USDC"):
                            out.add(b_c)
            elif venue == "kucoin" and isinstance(data, dict):
                for row in data.get("data") or []:
                    if isinstance(row, dict) and row.get("enableTrading", True):
                        q_c = str(row.get("quoteCurrency") or "").upper()
                        b_c = str(row.get("baseCurrency") or "").strip().upper()
                        if b_c and q_c in ("USDT", "USDC"):
                            out.add(b_c)
            elif venue == "bitget" and isinstance(data, dict):
                for row in data.get("data") or []:
                    if isinstance(row, dict) and str(row.get("status") or "").lower() == "online":
                        q_c = str(row.get("quoteCoin") or "").upper()
                        b_c = str(row.get("baseCoin") or "").strip().upper()
                        if b_c and q_c in ("USDT", "USDC"):
                            out.add(b_c)
            elif venue == "bingx" and isinstance(data, dict):
                rows = ((data.get("data") or {}) if isinstance(data.get("data"), dict) else {}).get("symbols") or []
                for row in rows:
                    if isinstance(row, dict) and int(row.get("status", 1) or 0) == 1:
                        parts = str(row.get("symbol") or "").upper().split("-")
                        if len(parts) == 2 and parts[1] in ("USDT", "USDC") and parts[0]:
                            out.add(parts[0])
            elif venue == "htx" and isinstance(data, dict):
                for row in data.get("data") or []:
                    if isinstance(row, dict) and str(row.get("state") or "").lower() == "online":
                        q_c = str(row.get("quote-currency") or "").lower()
                        b_c = str(row.get("base-currency") or "").strip().upper()
                        if b_c and q_c in ("usdt", "usdc"):
                            out.add(b_c)
            elif venue == "coinbase" and isinstance(data, list):
                for row in data:
                    if isinstance(row, dict) and str(row.get("status") or "").lower() == "online":
                        q_c = str(row.get("quote_currency") or "").upper()
                        b_c = str(row.get("base_currency") or "").strip().upper()
                        if b_c and q_c in ("USDT", "USD"):
                            out.add(b_c)
            elif venue == "kraken" and isinstance(data, dict):
                res_d = data.get("result") or {}
                if isinstance(res_d, dict):
                    for row in res_d.values():
                        if isinstance(row, dict) and str(row.get("status") or "online") == "online":
                            b_raw = str(row.get("wsname") or row.get("base") or "").upper().split("/")[0]
                            b_norm = {"XBT": "BTC", "XDG": "DOGE"}.get(b_raw, b_raw)
                            if b_norm:
                                out.add(b_norm)
            return venue, out

        jobs = [
            _load_one("okx", OKX_INSTRUMENTS_URL, {"instType": "SPOT"}),
            _load_one("bybit", BYBIT_INSTRUMENTS_URL, {"category": "spot"}),
            _load_one("mexc", MEXC_SYMBOLS_URL, None),
            _load_one("gateio", GATEIO_PAIRS_URL, None),
            _load_one("kucoin", KUCOIN_SYMBOLS_URL, None),
            _load_one("bitget", BITGET_SYMBOLS_URL, None),
            _load_one("bingx", BINGX_SYMBOLS_URL, None),
            _load_one("htx", HTX_SYMBOLS_URL, None),
            _load_one("coinbase", COINBASE_PRODUCTS_URL, None),
            _load_one("kraken", KRAKEN_ASSETS_URL, None),
        ]
        results = await asyncio.gather(*jobs, return_exceptions=True)
        merged: dict[str, set[str]] = dict(self._venue_symbols_cache[1]) if self._venue_symbols_cache else {}
        updated_any = False
        for item in results:
            if isinstance(item, tuple):
                v_name, v_set = item
                if v_set:
                    merged[v_name] = v_set
                    updated_any = True
        if updated_any:
            self._venue_symbols_cache = (now_dt, merged)
            self.venues_last_ok = now_dt
            await self._save_snapshot_async(
                "venue_symbols",
                {k: sorted(v) for k, v in merged.items()},
                "multi_cex",
                now_dt,
            )
        return updated_any

    def _schedule_catalog_refresh(self) -> None:
        if self._registry_refresh_task is not None and not self._registry_refresh_task.done():
            return

        async def _bg() -> None:
            try:
                await self.refresh_world_catalogs()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Background world catalog refresh skipped: %s", type(exc).__name__)

        self._registry_refresh_task = self._track_bg_task(_bg(), name="world_catalog_refresh")

    async def refresh_world_catalogs(self, *, now_utc: datetime | None = None) -> RegistrySnapshot:
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        now_m = time.monotonic()
        self._allow_bg_catalog_refresh = True
        async with self._registry_lock:
            tasks: list[tuple[str, Any]] = []
            if now_m >= self._catalog_backoff_until.get("spot", 0.0) and (
                self._spot_universe_cache is None
                or (now_dt - self._spot_universe_cache[0]).total_seconds() >= BINANCE_SPOT_UNIVERSE_TTL_SECONDS
            ):
                tasks.append(("spot", self._refresh_spot_universe(now_dt)))
            if now_m >= self._catalog_backoff_until.get("cg_markets", 0.0) and (
                self._cg_markets_cache is None
                or (now_dt - self._cg_markets_cache[0]).total_seconds() >= CG_MARKETS_TTL_SECONDS
            ):
                tasks.append(("cg_markets", self._refresh_cg_markets(now_dt)))
            if now_m >= self._catalog_backoff_until.get("cg_list", 0.0) and (
                self._cg_coin_list_cache is None
                or (now_dt - self._cg_coin_list_cache[0]).total_seconds() >= CG_COIN_LIST_TTL_SECONDS
            ):
                tasks.append(("cg_list", self._refresh_cg_coin_list(now_dt)))
            if now_m >= self._catalog_backoff_until.get("venues", 0.0) and (
                self._venue_symbols_cache is None
                or (now_dt - self._venue_symbols_cache[0]).total_seconds() >= CEX_UNIVERSE_TTL_SECONDS
            ):
                tasks.append(("venues", self._refresh_venue_symbols(now_dt)))
            changed_any = False
            if tasks:
                results = await asyncio.gather(*(coro for _, coro in tasks), return_exceptions=True)
                for (ckey, _), res_ok in zip(tasks, results):
                    if res_ok is True:
                        self._catalog_backoff_until.pop(ckey, None)
                        changed_any = True
                    else:
                        # Cooldown failed/418 catalog for 15 minutes so ensure_registry never spins in a rebuild storm
                        self._catalog_backoff_until[ckey] = time.monotonic() + 900.0
            if changed_any or self._registry_snapshot is None:
                return await self._rebuild_registry_snapshot_async(now_utc=now_dt)
            return self._registry_snapshot

    async def ensure_registry(
        self, *, force_catalog_refresh: bool = False, now_utc: datetime | None = None
    ) -> RegistrySnapshot:
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        now_m = time.monotonic()
        if not self._registry_db_loaded:
            await self.load_registry_from_db()
        if force_catalog_refresh:
            return await self.refresh_world_catalogs(now_utc=now_dt)

        alpha_stamp = self._alpha_snapshot.fetched_at if self._alpha_snapshot is not None else None
        if self._registry_snapshot is None:
            await self._rebuild_registry_snapshot_async(now_utc=now_dt)
        elif self._registry_alpha_digest != self._last_alpha_digest and (
            self._last_alpha_digest is not None or self._registry_alpha_stamp != alpha_stamp
        ):
            # Only rebuild if Alpha membership/prices actually changed (never burn CPU on identical 55s prewarms)
            total_est = (
                len(self._cg_coin_list_cache[1]) if self._cg_coin_list_cache is not None else 0
            ) + (len(self._alpha_snapshot.rows) if self._alpha_snapshot is not None else 0)
            if total_est < SMALL_REGISTRY_SYNC_THRESHOLD and len(self._registry_snapshot.entries) < SMALL_REGISTRY_SYNC_THRESHOLD:
                self._rebuild_registry_snapshot(now_utc=now_dt)
            elif self._allow_bg_catalog_refresh:
                self._schedule_registry_rebuild()
            else:
                await self._rebuild_registry_snapshot_async(now_utc=now_dt)

        # Schedule non-blocking refresh ONLY if needed AND that specific sub-catalog isn't cooling down (418/error)
        if self._allow_bg_catalog_refresh:
            need_bg = (
                (
                    now_m >= self._catalog_backoff_until.get("spot", 0.0)
                    and (
                        self._spot_universe_cache is None
                        or (now_dt - self._spot_universe_cache[0]).total_seconds() >= BINANCE_SPOT_UNIVERSE_TTL_SECONDS
                    )
                )
                or (
                    now_m >= self._catalog_backoff_until.get("cg_markets", 0.0)
                    and (
                        self._cg_markets_cache is None
                        or (now_dt - self._cg_markets_cache[0]).total_seconds() >= CG_MARKETS_TTL_SECONDS
                    )
                )
                or (
                    now_m >= self._catalog_backoff_until.get("cg_list", 0.0)
                    and (
                        self._cg_coin_list_cache is None
                        or (now_dt - self._cg_coin_list_cache[0]).total_seconds() >= CG_COIN_LIST_TTL_SECONDS
                    )
                )
                or (
                    now_m >= self._catalog_backoff_until.get("venues", 0.0)
                    and (
                        self._venue_symbols_cache is None
                        or (now_dt - self._venue_symbols_cache[0]).total_seconds() >= CEX_UNIVERSE_TTL_SECONDS
                    )
                )
            )
            if need_bg:
                self._schedule_catalog_refresh()

        assert self._registry_snapshot is not None
        return self._registry_snapshot

    async def resolve_contract_on_demand(
        self, contract_query: str, *, now_utc: datetime | None = None
    ) -> dict[str, Any] | None:
        """Look up an arbitrary on-chain contract missing from local L1 catalogs via DexScreener."""
        raw_ca = (contract_query or "").strip()
        if not raw_ca:
            return None
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        self.upstream_calls["dex_lookup"] += 1
        res = await self._allowlisted_get_json(
            f"{DEXSCREENER_TOKENS_URL}/{raw_ca}",
            timeout=2.2,
            max_bytes=2 * 1024 * 1024,
            source="dexscreener_search",
        )
        if not res.ok or not isinstance(res.data, dict):
            return None
        pairs = res.data.get("pairs")
        if not isinstance(pairs, list) or not pairs:
            return None

        target_l = raw_ca.lower()
        best_pair: dict[str, Any] | None = None
        best_liq = Decimal("-1")
        for pair in pairs:
            if not isinstance(pair, dict):
                continue
            bt = pair.get("baseToken") if isinstance(pair.get("baseToken"), dict) else {}
            addr = str(bt.get("address") or "").strip()
            if addr.lower() != target_l:
                continue
            liq = to_decimal(((pair.get("liquidity") or {}) if isinstance(pair.get("liquidity"), dict) else {}).get("usd")) or Decimal("0")
            if best_pair is None or liq > best_liq:
                best_liq = liq
                best_pair = pair
        if best_pair is None:
            return None

        bt = best_pair.get("baseToken") if isinstance(best_pair.get("baseToken"), dict) else {}
        ch_canon, ch_disp = normalize_chain_key(best_pair.get("chainId"))
        sym_u = str(bt.get("symbol") or "TOKEN").strip().upper()
        name_s = str(bt.get("name") or sym_u).strip()
        ca_real = str(bt.get("address") or raw_ca).strip()
        reg_id = f"dex:{ch_canon or 'unknown'}:{ca_real.lower()}"
        gt_net = {
            "1": "eth",
            "56": "bsc",
            "ct_501": "solana",
            "8453": "base",
            "42161": "arbitrum",
            "137": "polygon_pos",
            "43114": "avax",
            "10": "optimism",
        }.get(ch_canon or "", str(best_pair.get("chainId") or "").lower())
        pool_addr = str(best_pair.get("pairAddress") or "").strip()
        if gt_net and pool_addr:
            _lru_set(
                self._dex_pool_cache,
                (gt_net, ca_real.lower()),
                (now_dt, {"network": gt_net, "pool_address": pool_addr, "dex_name": str(best_pair.get("dexId") or "DEX")}),
                500,
            )

        vol_obj = best_pair.get("volume") if isinstance(best_pair.get("volume"), dict) else {}
        pc_obj = best_pair.get("priceChange") if isinstance(best_pair.get("priceChange"), dict) else {}
        entry = {
            "registry_id": reg_id,
            "token_id": reg_id,
            "coingecko_id": None,
            "alpha_id": None,
            "spot_base": None,
            "symbol": sym_u,
            "name": name_s,
            "chain_id": ch_canon or str(best_pair.get("chainId") or ""),
            "chain_name": ch_disp or str(best_pair.get("chainId") or ""),
            "contract_address": ca_real,
            "contracts": {ch_canon: ca_real} if ch_canon else {},
            "chain_names": {ch_canon: ch_disp} if ch_canon else {},
            "price": to_decimal(best_pair.get("priceUsd")),
            "percent_change_24h": to_decimal(pc_obj.get("h24")),
            "volume_24h": to_decimal(vol_obj.get("h24")),
            "market_cap": to_decimal(best_pair.get("marketCap")),
            "fdv": to_decimal(best_pair.get("fdv")),
            "liquidity": best_liq if best_liq > 0 else None,
            "offline": False,
            "offsell": False,
            "alpha_listed": False if self._alpha_snapshot is not None else "unknown",
            "spot_listed": False if self._spot_universe_cache is not None else "unknown",
            "is_copycat": False,
            "is_ambiguous_symbol": False,
            "cex_venues": (),
            "dex_pool_address": pool_addr or None,
            "gt_network": gt_net or None,
            "source": "dexscreener",
        }
        _lru_set(self._dex_tokens_cache, reg_id, entry, 500)
        self.dex_on_demand_hits += 1
        snap = self._rebuild_registry_snapshot(now_utc=now_dt)
        return snap.lookup(reg_id) or entry

    async def _fetch_alpha_list_upstream(self, now_dt: datetime) -> UpstreamResult:
        self.upstream_calls["alpha_list"] += 1
        t_up0 = time.monotonic()
        try:
            res = await asyncio.wait_for(
                self.http.get_json(ALPHA_TOKEN_LIST_URL, retries=1),
                timeout=ALPHA_COLD_WAIT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            res = UpstreamResult(ok=False, error_class="network")
        GLOBAL_PERF.record_upstream("alpha_token_list", (time.monotonic() - t_up0) * 1000.0)
        return res

    # --- 1. Shared Alpha Token List (60s fresh, 300s SWR + singleflight + stale-while-error) ---
    async def get_alpha_token_list(
        self, *, force_refresh: bool = False, now_utc: datetime | None = None
    ) -> CachedFetchResult:
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        snap = self._alpha_snapshot
        if not force_refresh and snap is not None:
            age_s = max(0.0, (now_dt - snap.fetched_at).total_seconds())
            if age_s < ALPHA_LIST_TTL_SECONDS:
                GLOBAL_PERF.record_cache("memory_hit", age_s=int(age_s))
                return CachedFetchResult(data=list(snap.rows), fetched_at=snap.fetched_at, stale=False)
            if age_s < ALPHA_LIST_SWR_GRACE_SECONDS or time.monotonic() < self._alpha_list_backoff_until:
                GLOBAL_PERF.record_cache("stale_hit", age_s=int(age_s))
                self._schedule_alpha_refresh()
                err_cls = "rate_limited" if time.monotonic() < self._alpha_list_backoff_until else None
                return CachedFetchResult(data=list(snap.rows), fetched_at=snap.fetched_at, stale=True, error_class=err_cls)

        async with self._alpha_list_lock:
            now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
            snap = self._alpha_snapshot
            if not force_refresh and snap is not None:
                age_s = max(0.0, (now_dt - snap.fetched_at).total_seconds())
                if age_s < ALPHA_LIST_TTL_SECONDS:
                    GLOBAL_PERF.record_cache("memory_hit", age_s=int(age_s))
                    return CachedFetchResult(data=list(snap.rows), fetched_at=snap.fetched_at, stale=False)
                if age_s < ALPHA_LIST_SWR_GRACE_SECONDS or time.monotonic() < self._alpha_list_backoff_until:
                    GLOBAL_PERF.record_cache("stale_hit", age_s=int(age_s))
                    self._schedule_alpha_refresh()
                    err_cls = "rate_limited" if time.monotonic() < self._alpha_list_backoff_until else None
                    return CachedFetchResult(data=list(snap.rows), fetched_at=snap.fetched_at, stale=True, error_class=err_cls)

            if time.monotonic() < self._alpha_list_backoff_until and snap is not None:
                age_s = max(0.0, (now_dt - snap.fetched_at).total_seconds())
                GLOBAL_PERF.record_cache("stale_hit", age_s=int(age_s))
                return CachedFetchResult(
                    data=list(snap.rows),
                    fetched_at=snap.fetched_at,
                    stale=True,
                    error_class="rate_limited",
                )

            GLOBAL_PERF.record_cache("cold_miss")
            res = await self._fetch_alpha_list_upstream(now_dt)
            if res.ok and isinstance(res.data, dict) and isinstance(res.data.get("data"), list):
                t_parse0 = time.monotonic()
                norm_rows: list[dict[str, Any]] = []
                raw_items = res.data["data"]
                for idx, item in enumerate(raw_items):
                    if idx > 0 and idx % 200 == 0:
                        await asyncio.sleep(0)
                    if isinstance(item, dict):
                        nr = self._normalize_alpha_token_row(item)
                        if nr is not None:
                            norm_rows.append(nr)
                if norm_rows:
                    new_snap = AlphaMarketSnapshot.from_rows(now_dt, norm_rows)
                    self._alpha_snapshot = new_snap
                    self.binance_last_list_ok = now_dt
                    self.binance_token_count = len(norm_rows)
                    self._alpha_list_last_error = None
                    # Digest structural membership + key movers so identical 55s prewarms skip 20.8k registry rebuilds!
                    h_d = hashlib.sha256()
                    for nr in norm_rows:
                        h_d.update(
                            f"{nr.get('token_id')}|{nr.get('symbol')}|{nr.get('offline')}|{nr.get('price')}|".encode("utf-8")
                        )
                    alpha_digest = h_d.hexdigest()
                    digest_changed = alpha_digest != self._last_alpha_digest
                    self._last_alpha_digest = alpha_digest
                    if (tm := get_current_tap()) is not None:
                        tm.parse_ms += max(0.0, (time.monotonic() - t_parse0) * 1000.0)
                    now_m_up = time.monotonic()
                    if digest_changed or (now_m_up - self._last_alpha_db_upsert_mono) >= 600.0:
                        self._last_alpha_db_upsert_mono = now_m_up
                        self._schedule_alpha_db_upsert(norm_rows, now_dt)
                    if self._allow_bg_catalog_refresh and (digest_changed or self._registry_snapshot is None):
                        self._schedule_registry_rebuild()
                    return CachedFetchResult(data=norm_rows, fetched_at=now_dt, stale=False)
                err_cls = "bad_payload"
            else:
                err_cls = res.error_class or "bad_payload"

            self._alpha_list_last_error = err_cls
            if err_cls == "rate_limited":
                wait_s = res.retry_after if (res.retry_after and res.retry_after > 0) else 60.0
                self._alpha_list_backoff_until = time.monotonic() + min(wait_s, 300.0)

            # Stale-while-error fallback (RAM cache -> DB alpha_tokens)
            if self._alpha_snapshot is not None:
                fb_snap = self._alpha_snapshot
                return CachedFetchResult(data=list(fb_snap.rows), fetched_at=fb_snap.fetched_at, stale=True, error_class=err_cls)
            if self.db is not None and hasattr(self.db, "list_alpha_tokens"):
                db_rows = await self.db.list_alpha_tokens(include_offline=True)
                if db_rows:
                    fb_dt = ensure_utc(db_rows[0].get("raw_updated_at") or now_dt)
                    self._alpha_snapshot = AlphaMarketSnapshot.from_rows(fb_dt, db_rows)
                    return CachedFetchResult(data=db_rows, fetched_at=fb_dt, stale=True, error_class=err_cls)
            return CachedFetchResult(data=[], fetched_at=now_dt, stale=True, error_class=err_cls)

    async def get_token_by_id(self, token_id: str) -> tuple[dict[str, Any] | None, datetime, bool]:
        res = await self.get_alpha_token_list()
        snap = await self.ensure_registry()
        tid = str(token_id or "").strip()
        if not tid:
            return None, res.fetched_at, res.stale

        found = snap.lookup(tid)
        if found is not None:
            return found, snap.built_at, res.stale

        if tid.upper().startswith("SPOT:"):
            sym_u = tid.split(":", 1)[1].strip().upper()
            if sym_u in HYPE_MAJOR_NAME_BY_SYM or (
                self._spot_universe_cache and sym_u in self._spot_universe_cache[1]
            ):
                return build_spot_major_row(sym_u), res.fetched_at, res.stale

        alpha_snap = self._alpha_snapshot
        if alpha_snap is not None:
            row = alpha_snap.by_token_id.get(tid) or alpha_snap.by_alpha_id.get(tid.lower())
            if row is not None:
                return row, res.fetched_at, res.stale
        for row in res.data:
            if str(row.get("token_id")) == tid:
                return row, res.fetched_at, res.stale
        if self.db is not None and hasattr(self.db, "get_alpha_token"):
            db_row = await self.db.get_alpha_token(tid)
            if db_row:
                return db_row, ensure_utc(db_row.get("raw_updated_at") or res.fetched_at), True
        return None, res.fetched_at, res.stale

    @staticmethod
    def _resolve_major_for_class(
        snap: AlphaMarketSnapshot | None,
        sym: str,
        support_class: str = "universal",
    ) -> dict[str, Any] | None:
        sym_u = sym.upper()
        if snap is not None:
            for tk in snap.hype_alpha_live:
                if str(tk.get("symbol") or "").strip().upper() != sym_u:
                    continue
                vol = to_decimal(tk.get("volume_24h")) or Decimal("0")
                if vol >= Decimal("100000"):
                    return tk
        return build_spot_major_row(sym_u)

    async def get_hype_picker_defaults(
        self,
        feature: str = "tools_price",
        *,
        page: int = 0,
        page_size: int = HYPE_PICKER_FIRST_SCREEN_COUNT,
    ) -> tuple[list[dict[str, Any]], int, datetime, bool]:
        """Return precomputed universal hype default tokens across ALL features (O(1) slice, zero sync rebuild on tap)."""
        res = await self.get_alpha_token_list()
        reg_snap = await self.ensure_registry()
        t0 = time.monotonic()
        full_list = reg_snap.hype_universal_defaults
        if not full_list:
            alpha_snap = self._alpha_snapshot
            majors_resolved: list[dict[str, Any]] = []
            for m_sym, _ in HYPE_MAJORS:
                m_row = self._resolve_major_for_class(alpha_snap, m_sym)
                if m_row is not None:
                    majors_resolved.append(m_row)
            full_list = tuple(majors_resolved)

        total_pages = max(1, (len(full_list) + page_size - 1) // page_size)
        p = max(0, min(int(page), total_pages - 1))
        chunk = list(full_list[p * page_size : (p + 1) * page_size])
        # O(10) live Alpha price overlay if alpha_market_prewarm updated newer than registry build
        alpha_snap = self._alpha_snapshot
        if alpha_snap is not None and alpha_snap.by_token_id:
            for idx_c, item_c in enumerate(chunk):
                aid = str(item_c.get("token_id") or "")
                live_r = alpha_snap.by_token_id.get(aid)
                if live_r is not None and live_r.get("price") is not None:
                    chunk[idx_c] = {**item_c, "price": live_r["price"], "percent_change_24h": live_r.get("percent_change_24h")}
        if (tm := get_current_tap()) is not None:
            tm.parse_ms += max(0.0, (time.monotonic() - t0) * 1000.0)
        return chunk, total_pages, res.fetched_at, res.stale

    async def search_tokens_unified(
        self,
        raw_query: str,
        *,
        feature: str = "tools_price",
        limit: int = 10,
    ) -> PickerSearchOutcome:
        """World-wide deterministic search + O(1) prefix & SymSpell typo suggestions (LRU cached)."""
        res = await self.get_alpha_token_list()
        reg_snap = await self.ensure_registry()
        defaults_page, _, _, _ = await self.get_hype_picker_defaults(feature, page=0)
        now_dt = datetime.now(timezone.utc)
        norm_q = (raw_query or "").strip().lower()
        reg_gen = reg_snap.built_at.isoformat() if isinstance(reg_snap.built_at, datetime) else ""
        ck = (norm_q, reg_gen, int(limit))
        c_hit = _lru_get(self._search_cache, ck)
        if c_hit is not None and (now_dt - c_hit[0]).total_seconds() < SEARCH_LRU_TTL_SECONDS:
            cached_out = c_hit[1]
            GLOBAL_PERF.record_cache("memory_hit", age_s=int((now_dt - c_hit[0]).total_seconds()), namespace="search")
            return PickerSearchOutcome(
                kind=cached_out.kind,
                matches=cached_out.matches,
                suggestions=cached_out.suggestions,
                defaults=tuple(defaults_page),
                not_supported_symbol=None,
                is_contract_query=cached_out.is_contract_query,
                fetched_at=res.fetched_at,
                stale=res.stale,
            )

        t0 = time.monotonic()
        outcome = reg_snap.search(
            raw_query,
            limit=limit,
            page_defaults=tuple(defaults_page),
            stale=res.stale,
        )
        if (tm := get_current_tap()) is not None:
            tm.parse_ms += max(0.0, (time.monotonic() - t0) * 1000.0)
        if outcome.kind == "no_match" and outcome.is_contract_query:
            _q, q_disp, _is_c = normalize_picker_query(raw_query, reg_snap.known_symbols_upper)
            dex_tok = await self.resolve_contract_on_demand(q_disp)
            if dex_tok is not None:
                res_out = PickerSearchOutcome(
                    kind="exact_list",
                    matches=(dex_tok,),
                    defaults=tuple(defaults_page),
                    is_contract_query=True,
                    fetched_at=datetime.now(timezone.utc),
                    stale=res.stale,
                )
                _lru_set(self._search_cache, ck, (now_dt, res_out), LRU_SEARCH_CAP)
                return res_out
        res_out = PickerSearchOutcome(
            kind=outcome.kind,
            matches=outcome.matches,
            suggestions=outcome.suggestions,
            defaults=outcome.defaults or tuple(defaults_page),
            not_supported_symbol=None,
            is_contract_query=outcome.is_contract_query,
            fetched_at=res.fetched_at,
            stale=res.stale,
        )
        _lru_set(self._search_cache, ck, (now_dt, res_out), LRU_SEARCH_CAP)
        return res_out

    # --- 2. Global Token Search Helper ---
    async def search_alpha_tokens(self, query: str, *, limit: int = 10) -> tuple[list[dict[str, Any]], datetime, bool]:
        outcome = await self.search_tokens_unified(query, feature="alerts_price", limit=limit)
        return list(outcome.matches), ensure_utc(outcome.fetched_at) if outcome.fetched_at else datetime.now(timezone.utc), outcome.stale

    async def get_hot_tokens(self, *, limit: int = 8) -> tuple[list[dict[str, Any]], datetime, bool]:
        res = await self.get_alpha_token_list()
        snap = self._alpha_snapshot
        if snap is not None and snap.fetched_at == res.fetched_at and limit <= len(snap.hype_alpha_live):
            return list(snap.hype_alpha_live[:limit]), res.fetched_at, res.stale
        live = [
            tk
            for tk in res.data
            if not tk.get("offline") and not tk.get("offsell") and to_decimal(tk.get("price")) is not None
        ]
        live.sort(
            key=lambda tk: (
                -(to_decimal(tk.get("volume_24h")) or Decimal("0")),
                -(to_decimal(tk.get("market_cap")) or Decimal("0")),
                str(tk.get("symbol") or ""),
            ),
        )
        return live[:limit], res.fetched_at, res.stale

    # --- 3. Top 5 Gainers & Top 5 Losers (Global Eligible Universe >= $5M mcap & $100k vol + Alpha) ---
    async def get_top_gainers_losers(
        self,
        *,
        min_volume_usd: Decimal = TOP_LOSERS_MIN_VOLUME_USD,
        top_n: int = 5,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], datetime, bool]:
        res = await self.get_alpha_token_list()
        reg_snap = await self.ensure_registry()
        if (
            reg_snap.global_gainers
            and reg_snap.global_losers
            and min_volume_usd == TOP_LOSERS_MIN_VOLUME_USD
            and top_n <= 50
        ):
            return (
                list(reg_snap.global_gainers[:top_n]),
                list(reg_snap.global_losers[:top_n]),
                res.fetched_at,
                res.stale,
            )

        eligible: list[dict[str, Any]] = []
        seen_rids: set[str] = set()
        for tk in reg_snap.entries or res.data:
            if tk.get("offline") or tk.get("offsell"):
                continue
            price = to_decimal(tk.get("price"))
            pct = to_decimal(tk.get("percent_change_24h"))
            vol = to_decimal(tk.get("volume_24h"))
            if price is None or price <= 0 or pct is None or vol is None:
                continue
            if vol < min_volume_usd:
                continue
            mcap = to_decimal(tk.get("market_cap")) or Decimal("0")
            is_alpha_or_spot = bool(tk.get("alpha_id")) or (tk.get("spot_listed") is True)
            if not is_alpha_or_spot and mcap < GLOBAL_MOVERS_MIN_MARKET_CAP_USD:
                continue
            rid = str(tk.get("registry_id") or tk.get("token_id") or "")
            if rid and rid in seen_rids:
                continue
            if rid:
                seen_rids.add(rid)
            eligible.append(tk)

        gainers = sorted(
            eligible,
            key=lambda tk: (
                -(to_decimal(tk["percent_change_24h"]) or Decimal("0")),
                -(to_decimal(tk["volume_24h"]) or Decimal("0")),
                str(tk.get("registry_id") or tk.get("token_id") or ""),
            ),
        )[:top_n]
        losers = sorted(
            eligible,
            key=lambda tk: (
                (to_decimal(tk["percent_change_24h"]) or Decimal("0")),
                -(to_decimal(tk["volume_24h"]) or Decimal("0")),
                str(tk.get("registry_id") or tk.get("token_id") or ""),
            ),
        )[:top_n]
        return gainers, losers, res.fetched_at, res.stale

    # --- 4. Optional Separate Spot Price Lookup (Bounded + Resting-Source Skip, Never Mixed With Alpha) ---
    @staticmethod
    def _extract_spot_quote_decimal(quote: Any) -> Decimal | None:
        if quote and getattr(quote, "price_usdt", None) is not None and not getattr(quote, "is_stale", False):
            src = str(getattr(quote, "source", "") or "").lower()
            if src and src != SOURCE_STABLECOIN and src != "alpha_list":
                return to_decimal(quote.price_usdt)
        return None

    async def get_spot_price_if_available(
        self,
        symbol: str,
        *,
        token: dict[str, Any] | None = None,
    ) -> Decimal | None:
        sym = str(symbol or "").strip().upper()
        if not sym or self.price_service is None:
            return None
        if token is not None and (token.get("is_copycat") or token.get("is_ambiguous_symbol")):
            # Anti-copycat guard: NEVER resolve impostor/ambiguous token prices via symbol-only CEX cache
            return None
        now_dt = datetime.now(timezone.utc)
        hit = _lru_get(self._spot_price_cache, sym)
        if hit is not None and (now_dt - hit[0]).total_seconds() < 60:
            return hit[1]

        try:
            if hasattr(self.price_service, "get_cached_quote"):
                cached_q = self.price_service.get_cached_quote(sym, now_utc=now_dt)
                val = self._extract_spot_quote_decimal(cached_q)
                if val is not None:
                    _lru_set(self._spot_price_cache, sym, (now_dt, val), LRU_SPOT_PRICE_CAP)
                    return val

            if hasattr(self.price_service, "source_block_remaining"):
                if all(self.price_service.source_block_remaining(s, now_utc=now_dt) > 0 for s in ALL_PUBLIC_SOURCES):
                    _lru_set(self._spot_price_cache, sym, (now_dt, None), LRU_SPOT_PRICE_CAP)
                    return None

            ca = str((token or {}).get("contract_address") or "").strip() or None
            ch = str((token or {}).get("chain_id") or (token or {}).get("chain_name") or "").strip() or None
            if hasattr(self.price_service, "resolve_reward_quote"):
                resolved_q = await asyncio.wait_for(
                    self.price_service.resolve_reward_quote(
                        sym,
                        contract_address=ca,
                        chain_id=ch,
                        surface="tools_spot_price",
                        timeout_seconds=SPOT_PRICE_TIMEOUT_SECONDS,
                        now_utc=now_dt,
                        market_data=self,
                    ),
                    timeout=SPOT_PRICE_TIMEOUT_SECONDS + 0.1,
                )
                val = self._extract_spot_quote_decimal(resolved_q)
                if val is not None:
                    _lru_set(self._spot_price_cache, sym, (now_dt, val), LRU_SPOT_PRICE_CAP)
                    return val
            elif hasattr(self.price_service, "refresh_tokens"):
                await asyncio.wait_for(
                    self.price_service.refresh_tokens([sym]),
                    timeout=SPOT_PRICE_TIMEOUT_SECONDS,
                )
                refreshed_q = (
                    self.price_service.get_cached_quote(sym, now_utc=now_dt)
                    if hasattr(self.price_service, "get_cached_quote")
                    else None
                )
                val = self._extract_spot_quote_decimal(refreshed_q)
                if val is not None:
                    _lru_set(self._spot_price_cache, sym, (now_dt, val), LRU_SPOT_PRICE_CAP)
                    return val
            elif hasattr(self.price_service, "get_token_usdt_price"):
                quote = await asyncio.wait_for(
                    self.price_service.get_token_usdt_price(sym),
                    timeout=SPOT_PRICE_TIMEOUT_SECONDS,
                )
                val = self._extract_spot_quote_decimal(quote)
                if val is not None:
                    _lru_set(self._spot_price_cache, sym, (now_dt, val), LRU_SPOT_PRICE_CAP)
                    return val
        except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
            logger.debug("Optional Spot price lookup skipped for %s: %s", sym, type(exc).__name__)
        _lru_set(self._spot_price_cache, sym, (now_dt, None), LRU_SPOT_PRICE_CAP)
        return None

    async def _get_binance_spot_24hr(self, sym: str, *, now_utc: datetime | None = None) -> dict[str, Any] | None:
        sym_u = str(sym or "").strip().upper()
        if not sym_u:
            return None
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        hit = _lru_get(self._spot_24hr_cache, sym_u)
        if hit is not None and (now_dt - hit[0]).total_seconds() < 60:
            return hit[1]
        for pair in (f"{sym_u}USDT", f"{sym_u}USDC"):
            for base_url in (BINANCE_SPOT_24HR_PRIMARY, BINANCE_SPOT_24HR_FALLBACK):
                res = await self._allowlisted_get_json(
                    base_url,
                    params={"symbol": pair},
                    timeout=1.2,
                    source="binance_spot_24hr",
                )
                if res.ok and isinstance(res.data, dict) and res.data.get("lastPrice"):
                    stats = {
                        "price": to_decimal(res.data.get("lastPrice")),
                        "percent_change_24h": to_decimal(res.data.get("priceChangePercent")),
                        "volume_24h": to_decimal(res.data.get("quoteVolume")),
                        "price_high_24h": to_decimal(res.data.get("highPrice")),
                        "price_low_24h": to_decimal(res.data.get("lowPrice")),
                        "source": "binance_spot",
                    }
                    _lru_set(self._spot_24hr_cache, sym_u, (now_dt, stats), 300)
                    return stats
        return None

    async def get_universal_quote(
        self,
        token: dict[str, Any],
        *,
        now_utc: datetime | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        """Resolve verified live price + 24h metrics for ANY token worldwide (L1 LRU + SWR + single-flight + 10s neg cache)."""
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        q_key = str(
            token.get("registry_id")
            or token.get("token_id")
            or f"{token.get('chain_id') or 'none'}:{token.get('contract_address') or token.get('symbol') or ''}"
        ).strip()
        if not force_refresh and q_key:
            q_hit = _lru_get(self._universal_quote_cache, q_key)
            if q_hit is not None:
                cached_dt, cached_val = q_hit
                age_s = max(0.0, (now_dt - cached_dt).total_seconds())
                has_p = cached_val.get("price") is not None
                ttl = UNIVERSAL_QUOTE_FRESH_TTL_SECONDS if has_p else UNIVERSAL_QUOTE_NEGATIVE_TTL_SECONDS
                if age_s < ttl:
                    GLOBAL_PERF.record_cache("memory_hit", age_s=int(age_s), namespace="quote")
                    return dict(cached_val)
                if has_p and age_s < UNIVERSAL_QUOTE_SWR_GRACE_SECONDS:
                    GLOBAL_PERF.record_cache("stale_hit", age_s=int(age_s), namespace="quote")
                    out_stale = dict(cached_val)
                    out_stale["stale"] = True
                    return out_stale

        lock = self._universal_quote_locks.setdefault(q_key or "_anon", asyncio.Lock())
        if len(self._universal_quote_locks) > LRU_QUOTE_CAP:
            unlocked = [k for k, lk in self._universal_quote_locks.items() if not lk.locked()]
            for k in unlocked[: len(unlocked) // 2 + 1]:
                self._universal_quote_locks.pop(k, None)

        async with lock:
            now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
            if not force_refresh and q_key:
                q_hit = _lru_get(self._universal_quote_cache, q_key)
                if q_hit is not None:
                    cached_dt, cached_val = q_hit
                    age_s = max(0.0, (now_dt - cached_dt).total_seconds())
                    has_p = cached_val.get("price") is not None
                    ttl = UNIVERSAL_QUOTE_FRESH_TTL_SECONDS if has_p else UNIVERSAL_QUOTE_NEGATIVE_TTL_SECONDS
                    if age_s < ttl:
                        GLOBAL_PERF.record_cache("memory_hit", age_s=int(age_s), namespace="quote")
                        return dict(cached_val)

            sym = str(token.get("symbol") or "").strip().upper()
            is_copycat = bool(token.get("is_copycat"))
            is_ambig = bool(token.get("is_ambiguous_symbol"))
            ca = str(token.get("contract_address") or "").strip()
            ch = str(token.get("chain_id") or token.get("chain_name") or "").strip()

            price = to_decimal(token.get("price"))
            pct_24h = to_decimal(token.get("percent_change_24h"))
            vol_24h = to_decimal(token.get("volume_24h"))
            mcap = to_decimal(token.get("market_cap"))
            fdv = to_decimal(token.get("fdv"))
            liq = to_decimal(token.get("liquidity"))
            hi_24h = to_decimal(token.get("price_high_24h"))
            lo_24h = to_decimal(token.get("price_low_24h"))
            src = str(token.get("source") or "coingecko")
            fetched_at = now_dt
            stale = False

            # 1. Alpha live ticker override when Alpha-listed
            if token.get("alpha_id"):
                alpha_t = await self.get_alpha_ticker(token)
                if isinstance(alpha_t.data, dict):
                    t_p = to_decimal(alpha_t.data.get("lastPrice"))
                    if t_p is not None and t_p > 0:
                        price = t_p
                        src = "binance_alpha"
                        fetched_at = alpha_t.fetched_at
                        stale = alpha_t.stale
                    pct_24h = to_decimal(alpha_t.data.get("priceChangePercent")) or pct_24h
                    vol_24h = to_decimal(alpha_t.data.get("volume")) or vol_24h
                    hi_24h = to_decimal(alpha_t.data.get("highPrice")) or hi_24h
                    lo_24h = to_decimal(alpha_t.data.get("lowPrice")) or lo_24h

            # 2. Contract-exact DEX quote when copycat/ambiguous OR lacking CEX price
            if (is_copycat or is_ambig) and ca:
                if price is None and self.price_service is not None and hasattr(self.price_service, "_try_dex_contract_fallback"):
                    try:
                        q_dex, _ = await self.price_service._try_dex_contract_fallback(
                            sym, ca, ch, now_dt, deadline_mono=time.monotonic() + 1.5, per_source_timeout=1.2
                        )
                        if q_dex is not None and q_dex.price_usdt > 0:
                            price = q_dex.price_usdt
                            src = str(q_dex.source or "dexscreener")
                            fetched_at = q_dex.fetched_at
                            stale = bool(q_dex.is_stale)
                    except Exception:  # noqa: BLE001
                        pass
                res_copy = {
                    "price": price,
                    "percent_change_24h": pct_24h,
                    "volume_24h": vol_24h,
                    "market_cap": mcap,
                    "fdv": fdv,
                    "liquidity": liq,
                    "price_high_24h": hi_24h,
                    "price_low_24h": lo_24h,
                    "source": src if price is not None else None,
                    "spot_price": None,
                    "fetched_at": fetched_at,
                    "stale": stale,
                }
                if q_key:
                    _lru_set(self._universal_quote_cache, q_key, (now_dt, res_copy), LRU_QUOTE_CAP)
                return dict(res_copy)

            # 3. Binance Spot 24hr stats when Spot-listed and missing 24h stats/price
            spot_price: Decimal | None = None
            if token.get("spot_listed") is True and sym:
                if price is None or vol_24h is None or pct_24h is None or hi_24h is None:
                    s24 = await self._get_binance_spot_24hr(sym, now_utc=now_dt)
                    if s24 is not None:
                        if s24.get("price") is not None:
                            spot_price = s24["price"]
                            if price is None or not token.get("alpha_id"):
                                price = s24["price"]
                                src = "binance_spot"
                        if pct_24h is None:
                            pct_24h = s24.get("percent_change_24h")
                        if vol_24h is None:
                            vol_24h = s24.get("volume_24h")
                        if hi_24h is None:
                            hi_24h = s24.get("price_high_24h")
                        if lo_24h is None:
                            lo_24h = s24.get("price_low_24h")

            # 4. Shared TokenPriceService fallback (Spot/OKX/Bybit/MEXC/Gate/DEX/CG)
            if price is None or (token.get("spot_listed") is True and spot_price is None):
                if self.price_service is not None and hasattr(self.price_service, "resolve_reward_quote"):
                    try:
                        rq = await asyncio.wait_for(
                            self.price_service.resolve_reward_quote(
                                sym,
                                contract_address=ca or None,
                                chain_id=ch or None,
                                surface="tools_universal_quote",
                                timeout_seconds=SPOT_PRICE_TIMEOUT_SECONDS,
                                now_utc=now_dt,
                                market_data=self,
                            ),
                            timeout=SPOT_PRICE_TIMEOUT_SECONDS + 0.15,
                        )
                        if rq is not None and rq.price_usdt > 0 and not rq.is_stale:
                            if token.get("spot_listed") is True:
                                spot_price = rq.price_usdt
                            if price is None:
                                price = rq.price_usdt
                                src = str(rq.source or "price_service")
                                fetched_at = rq.fetched_at
                    except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                        pass
                elif price is None:
                    resolved_p = await self.get_spot_price_if_available(sym, token=token)
                    if resolved_p is not None:
                        price = resolved_p
                        src = "binance_spot" if token.get("spot_listed") is True else "cex"

            result_q = {
                "price": price,
                "percent_change_24h": pct_24h,
                "volume_24h": vol_24h,
                "market_cap": mcap,
                "fdv": fdv,
                "liquidity": liq,
                "price_high_24h": hi_24h,
                "price_low_24h": lo_24h,
                "source": src if price is not None else None,
                "spot_price": spot_price,
                "fetched_at": fetched_at,
                "stale": stale,
            }
            if q_key:
                _lru_set(self._universal_quote_cache, q_key, (now_dt, result_q), LRU_QUOTE_CAP)
            return dict(result_q)

    # --- 5. Alpha Ticker, Klines & Agg-Trades ---
    @staticmethod
    def resolve_alpha_pair_symbol(token: dict[str, Any]) -> str | None:
        aid = str(token.get("alpha_id") or "").strip()
        if not aid:
            return None
        return f"{aid}USDT"

    def _schedule_ticker_refresh(self, token: dict[str, Any], pair: str) -> None:
        t = self._ticker_refresh_tasks.get(pair)
        if t is not None and not t.done():
            return

        async def _bg() -> None:
            try:
                await self.get_alpha_ticker(token, force_refresh=True)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Background ticker SWR skipped for %s: %s", pair, type(exc).__name__)

        self._ticker_refresh_tasks[pair] = self._track_bg_task(_bg(), name=f"alpha_ticker_swr:{pair}")

    async def get_alpha_ticker(self, token: dict[str, Any], *, force_refresh: bool = False) -> CachedFetchResult:
        pair = self.resolve_alpha_pair_symbol(token)
        now_dt = datetime.now(timezone.utc)
        if not pair:
            return CachedFetchResult(data=None, fetched_at=now_dt, stale=True, error_class="not_found")
        hit = _lru_get(self._ticker_cache, pair)
        if not force_refresh and hit is not None:
            age_s = max(0.0, (now_dt - hit[0]).total_seconds())
            if age_s < ALPHA_TICKER_TTL_SECONDS:
                GLOBAL_PERF.record_cache("memory_hit", age_s=int(age_s))
                return CachedFetchResult(data=hit[1], fetched_at=hit[0], stale=False)
            if age_s < ALPHA_TICKER_SWR_GRACE_SECONDS:
                GLOBAL_PERF.record_cache("stale_hit", age_s=int(age_s))
                self._schedule_ticker_refresh(token, pair)
                return CachedFetchResult(data=hit[1], fetched_at=hit[0], stale=True)

        lock = self._ticker_locks.setdefault(pair, asyncio.Lock())
        async with lock:
            now_dt = datetime.now(timezone.utc)
            hit = _lru_get(self._ticker_cache, pair)
            if not force_refresh and hit is not None:
                age_s = max(0.0, (now_dt - hit[0]).total_seconds())
                if age_s < ALPHA_TICKER_TTL_SECONDS:
                    GLOBAL_PERF.record_cache("memory_hit", age_s=int(age_s))
                    return CachedFetchResult(data=hit[1], fetched_at=hit[0], stale=False)

            GLOBAL_PERF.record_cache("cold_miss")
            self.upstream_calls["alpha_ticker"] += 1
            t_up0 = time.monotonic()
            res = await self.http.get_json(ALPHA_TICKER_URL, params={"symbol": pair}, retries=1)
            GLOBAL_PERF.record_upstream("alpha_ticker", (time.monotonic() - t_up0) * 1000.0)
            if res.ok and isinstance(res.data, dict) and isinstance(res.data.get("data"), dict):
                d = res.data["data"]
                _lru_set(self._ticker_cache, pair, (now_dt, d), LRU_TICKER_CAP)
                self.binance_last_ticker_ok = now_dt
                return CachedFetchResult(data=d, fetched_at=now_dt, stale=False)
            if hit is not None:
                return CachedFetchResult(data=hit[1], fetched_at=hit[0], stale=True, error_class=res.error_class)
            return CachedFetchResult(data=None, fetched_at=now_dt, stale=True, error_class=res.error_class)

    def _schedule_klines_refresh(self, token: dict[str, Any], interval: str, limit: int, ck: tuple[str, str, int]) -> None:
        t = self._klines_refresh_tasks.get(ck)
        if t is not None and not t.done():
            return

        async def _bg() -> None:
            try:
                await self.get_alpha_klines(token, interval, limit=limit, force_refresh=True)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Background klines SWR skipped for %s: %s", ck, type(exc).__name__)

        self._klines_refresh_tasks[ck] = self._track_bg_task(_bg(), name=f"alpha_klines_swr:{ck[0]}:{ck[1]}")

    async def get_alpha_klines(
        self,
        token: dict[str, Any],
        interval: str,
        *,
        limit: int = 96,
        now_utc: datetime | None = None,
        force_refresh: bool = False,
    ) -> CachedFetchResult:
        iv = VALID_CHART_INTERVALS.get(str(interval or "").strip().lower())
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        if not iv:
            return CachedFetchResult(data=[], fetched_at=now_dt, stale=True, error_class="bad_payload")
        pair = self.resolve_alpha_pair_symbol(token)
        if not pair:
            return CachedFetchResult(data=[], fetched_at=now_dt, stale=True, error_class="not_found")
        ttl = ALPHA_KLINES_SHORT_TTL_SECONDS if iv in ("15m", "1h") else ALPHA_KLINES_LONG_TTL_SECONDS
        ck = (pair, iv, int(limit))
        hit = _lru_get(self._klines_cache, ck)
        if not force_refresh and hit is not None:
            age_s = max(0.0, (now_dt - hit[0]).total_seconds())
            if age_s < ttl:
                GLOBAL_PERF.record_cache("memory_hit", age_s=int(age_s))
                return CachedFetchResult(data=hit[1], fetched_at=hit[0], stale=False)
            if age_s < ALPHA_KLINES_SWR_GRACE_SECONDS:
                GLOBAL_PERF.record_cache("stale_hit", age_s=int(age_s))
                self._schedule_klines_refresh(token, iv, limit, ck)
                return CachedFetchResult(data=hit[1], fetched_at=hit[0], stale=True)

        lock = self._klines_locks.setdefault(ck, asyncio.Lock())
        async with lock:
            now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
            hit = _lru_get(self._klines_cache, ck)
            if not force_refresh and hit is not None:
                age_s = max(0.0, (now_dt - hit[0]).total_seconds())
                if age_s < ttl:
                    GLOBAL_PERF.record_cache("memory_hit", age_s=int(age_s))
                    return CachedFetchResult(data=hit[1], fetched_at=hit[0], stale=False)

            GLOBAL_PERF.record_cache("cold_miss")
            self.upstream_calls["alpha_klines"] += 1
            t_up0 = time.monotonic()
            res = await self.http.get_json(
                ALPHA_KLINES_URL,
                params={"symbol": pair, "interval": iv, "limit": int(limit)},
                retries=1,
            )
            GLOBAL_PERF.record_upstream("alpha_klines", (time.monotonic() - t_up0) * 1000.0)
            if res.ok and isinstance(res.data, dict) and isinstance(res.data.get("data"), list):
                t_parse0 = time.monotonic()
                parsed: list[dict[str, Any]] = []
                for row in res.data["data"]:
                    if not isinstance(row, (list, tuple)) or len(row) < 8:
                        continue
                    o_p = to_decimal(row[1])
                    h_p = to_decimal(row[2])
                    l_p = to_decimal(row[3])
                    c_p = to_decimal(row[4])
                    v_base = to_decimal(row[5]) or Decimal("0")
                    v_quote = to_decimal(row[7]) or Decimal("0")
                    if None in (o_p, h_p, l_p, c_p):
                        continue
                    try:
                        ot_ms = int(row[0])
                        ct_ms = int(row[6])
                    except (TypeError, ValueError):
                        continue
                    parsed.append(
                        {
                            "open_time_ms": ot_ms,
                            "close_time_ms": ct_ms,
                            "open_time_dt": datetime.fromtimestamp(ot_ms / 1000.0, tz=timezone.utc),
                            "close_time_dt": datetime.fromtimestamp(ct_ms / 1000.0, tz=timezone.utc),
                            "open": o_p,
                            "high": h_p,
                            "low": l_p,
                            "close": c_p,
                            "volume": v_base,
                            "quote_volume": v_quote,
                        }
                    )
                if (tm := get_current_tap()) is not None:
                    tm.parse_ms += max(0.0, (time.monotonic() - t_parse0) * 1000.0)
                _lru_set(self._klines_cache, ck, (now_dt, parsed), LRU_KLINES_CAP)
                self.binance_last_klines_ok = now_dt
                return CachedFetchResult(data=parsed, fetched_at=now_dt, stale=False)

            if hit is not None:
                return CachedFetchResult(data=hit[1], fetched_at=hit[0], stale=True, error_class=res.error_class)
            return CachedFetchResult(data=[], fetched_at=now_dt, stale=True, error_class=res.error_class)

    async def get_alpha_agg_trades(
        self, token: dict[str, Any], *, from_id: int | None = None, limit: int = 50
    ) -> UpstreamResult:
        pair = self.resolve_alpha_pair_symbol(token)
        if not pair:
            return UpstreamResult(ok=False, error_class="not_found")
        params: dict[str, Any] = {"symbol": pair, "limit": int(limit)}
        if from_id is not None:
            params["fromId"] = int(from_id)
        self.upstream_calls["alpha_agg_trades"] += 1
        res = await self.http.get_json(ALPHA_AGG_TRADES_URL, params=params, retries=1)
        if res.ok and isinstance(res.data, dict) and isinstance(res.data.get("data"), list):
            self.binance_last_agg_ok = datetime.now(timezone.utc)
            return UpstreamResult(ok=True, status_code=200, data=res.data["data"])
        return UpstreamResult(ok=False, status_code=res.status_code, error_class=res.error_class or "bad_payload")

    # --- 6. Verified Multi-Venue Klines & Trades Routers (v2.1.4) ---
    @staticmethod
    def _interval_ms(iv: str) -> int:
        return {"15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}.get(iv, 3_600_000)

    @staticmethod
    def _gt_network_for_token(token: dict[str, Any]) -> tuple[str | None, str | None]:
        gt_net = str(token.get("gt_network") or "").strip().lower() or None
        ch_canon, _ = normalize_chain_key(token.get("chain_id") or token.get("chain_name"))
        ca = str(token.get("contract_address") or "").strip()
        if not ca and isinstance(token.get("contracts"), dict):
            for k_c, v_c in token["contracts"].items():
                if v_c:
                    ch_canon = k_c
                    ca = str(v_c).strip()
                    break
        if not gt_net and ch_canon:
            gt_net = {
                "1": "eth",
                "56": "bsc",
                "ct_501": "solana",
                "8453": "base",
                "42161": "arbitrum",
                "137": "polygon_pos",
                "43114": "avax",
                "10": "optimism",
            }.get(ch_canon)
        return gt_net, ca or None

    async def _resolve_dex_pool(
        self, token: dict[str, Any], *, now_utc: datetime | None = None
    ) -> tuple[str, str] | None:
        """Return (geckoterminal_network, top_pool_address) cached 30m."""
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        gt_net, ca = self._gt_network_for_token(token)
        if not gt_net:
            return None
        pool_direct = str(token.get("dex_pool_address") or "").strip()
        if pool_direct:
            return gt_net, pool_direct
        if not ca:
            return None
        ck = (gt_net, ca.lower())
        hit = _lru_get(self._dex_pool_cache, ck)
        if hit is not None and (now_dt - hit[0]).total_seconds() < DEX_POOL_CACHE_TTL_SECONDS:
            d = hit[1]
            if d.get("pool_address"):
                return str(d.get("network") or gt_net), str(d["pool_address"])

        # Prefer DexScreener token endpoint first (157ms) to find highest-liquidity pool, else GT pools
        ds_res = await self._allowlisted_get_json(
            f"{DEXSCREENER_TOKENS_URL}/{ca}",
            timeout=2.0,
            max_bytes=2 * 1024 * 1024,
            source="dexscreener_pool",
        )
        if ds_res.ok and isinstance(ds_res.data, dict) and isinstance(ds_res.data.get("pairs"), list):
            best_p: dict[str, Any] | None = None
            best_liq = Decimal("-1")
            for pair in ds_res.data["pairs"]:
                if not isinstance(pair, dict):
                    continue
                bt = pair.get("baseToken") if isinstance(pair.get("baseToken"), dict) else {}
                if str(bt.get("address") or "").lower() != ca.lower():
                    continue
                p_ch, _ = normalize_chain_key(pair.get("chainId"))
                p_net = {
                    "1": "eth",
                    "56": "bsc",
                    "ct_501": "solana",
                    "8453": "base",
                    "42161": "arbitrum",
                    "137": "polygon_pos",
                    "43114": "avax",
                    "10": "optimism",
                }.get(p_ch or "", gt_net)
                if p_net != gt_net:
                    continue
                liq = to_decimal(((pair.get("liquidity") or {}) if isinstance(pair.get("liquidity"), dict) else {}).get("usd")) or Decimal("0")
                if best_p is None or liq > best_liq:
                    best_liq = liq
                    best_p = pair
            if best_p and best_p.get("pairAddress"):
                p_addr = str(best_p["pairAddress"]).strip()
                _lru_set(
                    self._dex_pool_cache,
                    ck,
                    (now_dt, {"network": gt_net, "pool_address": p_addr}),
                    500,
                )
                return gt_net, p_addr

        # Fallback: GeckoTerminal token pools endpoint
        gt_res = await self._allowlisted_get_json(
            f"{GECKOTERMINAL_NETWORKS_URL}/{gt_net}/tokens/{ca}/pools",
            params={"page": 1},
            timeout=2.5,
            max_bytes=2 * 1024 * 1024,
            source="geckoterminal",
        )
        if gt_res.ok and isinstance(gt_res.data, dict) and isinstance(gt_res.data.get("data"), list):
            for row in gt_res.data["data"]:
                if not isinstance(row, dict):
                    continue
                attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
                p_addr = str(attrs.get("address") or "").strip()
                if not p_addr and ":" in str(row.get("id") or ""):
                    p_addr = str(row["id"]).split(":", 1)[1].strip()
                if p_addr:
                    _lru_set(
                        self._dex_pool_cache,
                        ck,
                        (now_dt, {"network": gt_net, "pool_address": p_addr}),
                        500,
                    )
                    return gt_net, p_addr
        return None

    def _candidate_venues_for_token(
        self,
        token: dict[str, Any],
        kind: str = "klines",
    ) -> tuple[str, ...]:
        """Return ordered venue keys honoring anti-copycat isolation."""
        is_copycat = bool(token.get("is_copycat"))
        is_ambig = bool(token.get("is_ambiguous_symbol"))
        out: list[str] = []
        if is_copycat:
            if token.get("alpha_id"):
                out.append("binance_alpha")
            gt_net, ca = self._gt_network_for_token(token)
            if gt_net and (ca or token.get("dex_pool_address")):
                out.append("geckoterminal")
            return tuple(out)

        if token.get("spot_listed") is True:
            out.append("binance_spot")
        if token.get("alpha_id"):
            out.append("binance_alpha")

        key_field = "candle_venues" if kind == "klines" else "trade_venues"
        explicit = [str(v) for v in (token.get(key_field) or ()) if v]
        if explicit:
            for v in explicit:
                if v not in out and v != "kraken":
                    out.append(v)
        elif self._venue_symbols_cache is None and not is_ambig:
            # Cold catalog fallback for majors / CEX tokens before first 6h venue scan finishes
            for v in ("okx", "bybit", "mexc", "gateio", "kucoin", "coinbase"):
                if v not in out:
                    out.append(v)

        gt_net, ca = self._gt_network_for_token(token)
        if (gt_net and (ca or token.get("dex_pool_address"))) and "geckoterminal" not in out:
            out.append("geckoterminal")
        return tuple(out)

    def get_token_capabilities(self, token: dict[str, Any], *, now_utc: datetime | None = None) -> dict[str, bool]:
        """Return conservative capability flags with 60s negative cache on confirmed no-feed."""
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        rid = str(token.get("registry_id") or token.get("token_id") or "").strip()
        snap_gen = (
            self._registry_snapshot.built_at.isoformat()
            if self._registry_snapshot is not None and isinstance(self._registry_snapshot.built_at, datetime)
            else "none"
        )
        ck = (rid, snap_gen) if rid else None
        if ck is not None:
            c_hit = _lru_get(self._capability_cache, ck)
            if c_hit is not None:
                age_s = (now_dt - c_hit[0]).total_seconds()
                ttl = 300 if c_hit[1].get("has_trades") else CAPABILITY_NEGATIVE_TTL_SECONDS
                if age_s < ttl:
                    return dict(c_hit[1])

        c_venues = self._candidate_venues_for_token(token, "klines")
        t_venues = self._candidate_venues_for_token(token, "trades")
        has_p = bool(
            to_decimal(token.get("price")) is not None
            or token.get("spot_listed") is True
            or token.get("alpha_id")
            or token.get("coingecko_id")
            or token.get("contract_address")
            or c_venues
        )
        caps = {
            "has_price": has_p,
            "has_klines": bool(c_venues),
            "has_trades": bool(t_venues),
        }
        if ck is not None:
            _lru_set(self._capability_cache, ck, (now_dt, caps), LRU_CAPABILITY_CAP)
        return caps

    def _candle_dict(
        self,
        ot_ms: int,
        ct_ms: int,
        o_p: Decimal,
        h_p: Decimal,
        l_p: Decimal,
        c_p: Decimal,
        v_base: Decimal,
        v_quote: Decimal,
        venue: str,
    ) -> dict[str, Any]:
        return {
            "open_time_ms": int(ot_ms),
            "close_time_ms": int(ct_ms),
            "open_time_dt": datetime.fromtimestamp(ot_ms / 1000.0, tz=timezone.utc),
            "close_time_dt": datetime.fromtimestamp(ct_ms / 1000.0, tz=timezone.utc),
            "open": o_p,
            "high": h_p,
            "low": l_p,
            "close": c_p,
            "volume": v_base,
            "quote_volume": v_quote,
            "venue": venue,
        }

    async def _fetch_klines_from_venue(
        self,
        venue: str,
        token: dict[str, Any],
        iv: str,
        limit: int,
        now_dt: datetime,
    ) -> list[dict[str, Any]]:
        sym = str(token.get("spot_base") or token.get("symbol") or "").strip().upper()
        iv_ms = self._interval_ms(iv)
        out: list[dict[str, Any]] = []

        if venue == "binance_spot":
            if not sym:
                return []
            self.upstream_calls["binance_spot_klines"] += 1
            for pair in (f"{sym}USDT", f"{sym}USDC"):
                for base_url in (BINANCE_SPOT_KLINES_PRIMARY, BINANCE_SPOT_KLINES_FALLBACK):
                    res = await self._allowlisted_get_json(
                        base_url,
                        params={"symbol": pair, "interval": iv, "limit": int(limit)},
                        timeout=CEX_KL_TRADES_TIMEOUT_SECONDS,
                        source="binance_spot_klines",
                    )
                    if res.ok and isinstance(res.data, list) and res.data:
                        for row in res.data:
                            if not isinstance(row, (list, tuple)) or len(row) < 8:
                                continue
                            o_p, h_p, l_p, c_p = to_decimal(row[1]), to_decimal(row[2]), to_decimal(row[3]), to_decimal(row[4])
                            if None in (o_p, h_p, l_p, c_p):
                                continue
                            ot_ms, ct_ms = int(row[0]), int(row[6])
                            v_b = to_decimal(row[5]) or Decimal("0")
                            v_q = to_decimal(row[7]) or Decimal("0")
                            out.append(self._candle_dict(ot_ms, ct_ms, o_p, h_p, l_p, c_p, v_b, v_q, venue))
                        if out:
                            return sorted(out, key=lambda c: c["open_time_ms"])
            return []

        if venue == "binance_alpha":
            res_a = await self.get_alpha_klines(token, iv, limit=limit, now_utc=now_dt)
            rows_a = res_a.data or []
            if rows_a:
                for r in rows_a:
                    if isinstance(r, dict) and "venue" not in r:
                        r["venue"] = "binance_alpha"
                return list(rows_a)
            return []

        if venue == "geckoterminal":
            pool_info = await self._resolve_dex_pool(token, now_utc=now_dt)
            if pool_info is None:
                return []
            gt_net, pool_addr = pool_info
            tf, agg = {"15m": ("minute", 15), "1h": ("hour", 1), "4h": ("hour", 4), "1d": ("day", 1)}[iv]
            self.upstream_calls["cex_klines"] += 1
            res = await self._allowlisted_get_json(
                f"{GECKOTERMINAL_NETWORKS_URL}/{gt_net}/pools/{pool_addr}/ohlcv/{tf}",
                params={"aggregate": agg, "limit": min(int(limit), 100)},
                timeout=CEX_KL_TRADES_TIMEOUT_SECONDS,
                source="geckoterminal",
            )
            if res.ok and isinstance(res.data, dict):
                attrs = ((res.data.get("data") or {}) if isinstance(res.data.get("data"), dict) else {}).get("attributes") or {}
                olist = attrs.get("ohlcv_list") or []
                for row in olist:
                    if not isinstance(row, (list, tuple)) or len(row) < 6:
                        continue
                    ot_ms = int(row[0]) * 1000
                    o_p, h_p, l_p, c_p = to_decimal(row[1]), to_decimal(row[2]), to_decimal(row[3]), to_decimal(row[4])
                    v_usd = to_decimal(row[5]) or Decimal("0")
                    if None in (o_p, h_p, l_p, c_p):
                        continue
                    v_base = (v_usd / c_p) if (c_p and c_p > 0) else Decimal("0")
                    out.append(self._candle_dict(ot_ms, ot_ms + iv_ms - 1, o_p, h_p, l_p, c_p, v_base, v_usd, venue))
            return sorted(out, key=lambda c: c["open_time_ms"])

        if not sym:
            return []
        self.upstream_calls["cex_klines"] += 1

        if venue == "okx":
            bar = {"15m": "15m", "1h": "1H", "4h": "4H", "1d": "1D"}[iv]
            res = await self._allowlisted_get_json(
                OKX_KLINES_URL,
                params={"instId": f"{sym}-USDT", "bar": bar, "limit": min(int(limit), 100)},
                timeout=CEX_KL_TRADES_TIMEOUT_SECONDS,
                source="okx",
            )
            if res.ok and isinstance(res.data, dict):
                for row in res.data.get("data") or []:
                    if not isinstance(row, (list, tuple)) or len(row) < 8:
                        continue
                    ot_ms = int(row[0])
                    o_p, h_p, l_p, c_p = to_decimal(row[1]), to_decimal(row[2]), to_decimal(row[3]), to_decimal(row[4])
                    if None in (o_p, h_p, l_p, c_p):
                        continue
                    v_b = to_decimal(row[5]) or Decimal("0")
                    v_q = to_decimal(row[7]) or (v_b * c_p)
                    out.append(self._candle_dict(ot_ms, ot_ms + iv_ms - 1, o_p, h_p, l_p, c_p, v_b, v_q, venue))

        elif venue == "bybit":
            b_iv = {"15m": "15", "1h": "60", "4h": "240", "1d": "D"}[iv]
            res = await self._allowlisted_get_json(
                BYBIT_KLINES_URL,
                params={"category": "spot", "symbol": f"{sym}USDT", "interval": b_iv, "limit": min(int(limit), 200)},
                timeout=CEX_KL_TRADES_TIMEOUT_SECONDS,
                source="bybit",
            )
            rows = (((res.data or {}).get("result") or {}) if isinstance(res.data, dict) else {}).get("list") or []
            for row in rows:
                if not isinstance(row, (list, tuple)) or len(row) < 7:
                    continue
                ot_ms = int(row[0])
                o_p, h_p, l_p, c_p = to_decimal(row[1]), to_decimal(row[2]), to_decimal(row[3]), to_decimal(row[4])
                if None in (o_p, h_p, l_p, c_p):
                    continue
                v_b = to_decimal(row[5]) or Decimal("0")
                v_q = to_decimal(row[6]) or (v_b * c_p)
                out.append(self._candle_dict(ot_ms, ot_ms + iv_ms - 1, o_p, h_p, l_p, c_p, v_b, v_q, venue))

        elif venue == "mexc":
            m_iv = {"15m": "15m", "1h": "60m", "4h": "4h", "1d": "1d"}[iv]
            res = await self._allowlisted_get_json(
                MEXC_KLINES_URL,
                params={"symbol": f"{sym}USDT", "interval": m_iv, "limit": min(int(limit), 200)},
                timeout=CEX_KL_TRADES_TIMEOUT_SECONDS,
                source="mexc",
            )
            if res.ok and isinstance(res.data, list):
                for row in res.data:
                    if not isinstance(row, (list, tuple)) or len(row) < 8:
                        continue
                    o_p, h_p, l_p, c_p = to_decimal(row[1]), to_decimal(row[2]), to_decimal(row[3]), to_decimal(row[4])
                    if None in (o_p, h_p, l_p, c_p):
                        continue
                    ot_ms, ct_ms = int(row[0]), int(row[6])
                    v_b = to_decimal(row[5]) or Decimal("0")
                    v_q = to_decimal(row[7]) or (v_b * c_p)
                    out.append(self._candle_dict(ot_ms, ct_ms, o_p, h_p, l_p, c_p, v_b, v_q, venue))

        elif venue == "gateio":
            res = await self._allowlisted_get_json(
                GATEIO_KLINES_URL,
                params={"currency_pair": f"{sym}_USDT", "interval": iv, "limit": min(int(limit), 200)},
                timeout=CEX_KL_TRADES_TIMEOUT_SECONDS,
                source="gateio",
            )
            if res.ok and isinstance(res.data, list):
                for row in res.data:
                    if not isinstance(row, (list, tuple)) or len(row) < 7:
                        continue
                    ot_ms = int(row[0]) * 1000
                    # Live verified Gate.io order: [ts_sec, quoteVol, close, high, low, open, baseVol, ...]
                    v_q = to_decimal(row[1]) or Decimal("0")
                    c_p, h_p, l_p, o_p = to_decimal(row[2]), to_decimal(row[3]), to_decimal(row[4]), to_decimal(row[5])
                    v_b = to_decimal(row[6]) or Decimal("0")
                    if None in (o_p, h_p, l_p, c_p):
                        continue
                    out.append(self._candle_dict(ot_ms, ot_ms + iv_ms - 1, o_p, h_p, l_p, c_p, v_b, v_q, venue))

        elif venue == "kucoin":
            k_iv = {"15m": "15min", "1h": "1hour", "4h": "4hour", "1d": "1day"}[iv]
            res = await self._allowlisted_get_json(
                KUCOIN_KLINES_URL,
                params={"symbol": f"{sym}-USDT", "type": k_iv},
                timeout=CEX_KL_TRADES_TIMEOUT_SECONDS,
                source="kucoin",
            )
            if res.ok and isinstance(res.data, dict):
                for row in (res.data.get("data") or [])[: int(limit)]:
                    if not isinstance(row, (list, tuple)) or len(row) < 7:
                        continue
                    ot_ms = int(row[0]) * 1000
                    # Live verified KuCoin order: [ts_sec, open, close, high, low, baseVol, quoteVol]
                    o_p, c_p, h_p, l_p = to_decimal(row[1]), to_decimal(row[2]), to_decimal(row[3]), to_decimal(row[4])
                    v_b = to_decimal(row[5]) or Decimal("0")
                    v_q = to_decimal(row[6]) or (v_b * (c_p or Decimal("0")))
                    if None in (o_p, h_p, l_p, c_p):
                        continue
                    out.append(self._candle_dict(ot_ms, ot_ms + iv_ms - 1, o_p, h_p, l_p, c_p, v_b, v_q, venue))

        elif venue == "bitget":
            bg_iv = {"15m": "15min", "1h": "1h", "4h": "4h", "1d": "1day"}[iv]
            res = await self._allowlisted_get_json(
                BITGET_KLINES_URL,
                params={"symbol": f"{sym}USDT", "granularity": bg_iv, "limit": min(int(limit), 200)},
                timeout=CEX_KL_TRADES_TIMEOUT_SECONDS,
                source="bitget",
            )
            if res.ok and isinstance(res.data, dict):
                for row in res.data.get("data") or []:
                    if not isinstance(row, (list, tuple)) or len(row) < 7:
                        continue
                    ot_ms = int(row[0])
                    o_p, h_p, l_p, c_p = to_decimal(row[1]), to_decimal(row[2]), to_decimal(row[3]), to_decimal(row[4])
                    if None in (o_p, h_p, l_p, c_p):
                        continue
                    v_b = to_decimal(row[5]) or Decimal("0")
                    v_q = to_decimal(row[6]) or (v_b * c_p)
                    out.append(self._candle_dict(ot_ms, ot_ms + iv_ms - 1, o_p, h_p, l_p, c_p, v_b, v_q, venue))

        elif venue == "bingx":
            res = await self._allowlisted_get_json(
                BINGX_KLINES_URL,
                params={"symbol": f"{sym}-USDT", "interval": iv, "limit": min(int(limit), 200)},
                timeout=CEX_KL_TRADES_TIMEOUT_SECONDS,
                source="bingx",
            )
            if res.ok and isinstance(res.data, dict):
                for row in res.data.get("data") or []:
                    if not isinstance(row, (list, tuple)) or len(row) < 8:
                        continue
                    o_p, h_p, l_p, c_p = to_decimal(row[1]), to_decimal(row[2]), to_decimal(row[3]), to_decimal(row[4])
                    if None in (o_p, h_p, l_p, c_p):
                        continue
                    ot_ms, ct_ms = int(row[0]), int(row[6])
                    v_b = to_decimal(row[5]) or Decimal("0")
                    v_q = to_decimal(row[7]) or (v_b * c_p)
                    out.append(self._candle_dict(ot_ms, ct_ms, o_p, h_p, l_p, c_p, v_b, v_q, venue))

        elif venue == "htx":
            h_iv = {"15m": "15min", "1h": "60min", "4h": "4hour", "1d": "1day"}[iv]
            res = await self._allowlisted_get_json(
                HTX_KLINES_URL,
                params={"symbol": f"{sym.lower()}usdt", "period": h_iv, "size": min(int(limit), 200)},
                timeout=CEX_KL_TRADES_TIMEOUT_SECONDS,
                source="htx",
            )
            if res.ok and isinstance(res.data, dict):
                for row in res.data.get("data") or []:
                    if not isinstance(row, dict):
                        continue
                    ot_ms = int(row["id"]) * 1000
                    o_p, c_p, l_p, h_p = to_decimal(row.get("open")), to_decimal(row.get("close")), to_decimal(row.get("low")), to_decimal(row.get("high"))
                    if None in (o_p, h_p, l_p, c_p):
                        continue
                    v_b = to_decimal(row.get("amount")) or Decimal("0")
                    v_q = to_decimal(row.get("vol")) or (v_b * c_p)
                    out.append(self._candle_dict(ot_ms, ot_ms + iv_ms - 1, o_p, h_p, l_p, c_p, v_b, v_q, venue))

        elif venue == "coinbase":
            # Coinbase supports 60, 300, 900, 3600, 21600, 86400 ONLY (4h/14400 returns HTTP 400 -> skip strictly!)
            gran = {"15m": 900, "1h": 3600, "1d": 86400}.get(iv)
            if gran is None:
                return []
            for quote_ccy in ("USDT", "USD"):
                res = await self._allowlisted_get_json(
                    f"{COINBASE_PRODUCTS_URL}/{sym}-{quote_ccy}/candles",
                    params={"granularity": gran},
                    timeout=CEX_KL_TRADES_TIMEOUT_SECONDS,
                    source="coinbase",
                )
                if res.ok and isinstance(res.data, list) and res.data:
                    for row in res.data[: int(limit)]:
                        if not isinstance(row, (list, tuple)) or len(row) < 6:
                            continue
                        ot_ms = int(row[0]) * 1000
                        l_p, h_p, o_p, c_p = to_decimal(row[1]), to_decimal(row[2]), to_decimal(row[3]), to_decimal(row[4])
                        v_b = to_decimal(row[5]) or Decimal("0")
                        if None in (o_p, h_p, l_p, c_p):
                            continue
                        out.append(self._candle_dict(ot_ms, ot_ms + iv_ms - 1, o_p, h_p, l_p, c_p, v_b, v_b * c_p, venue))
                    if out:
                        break

        return sorted(out, key=lambda c: c["open_time_ms"])

    async def get_routed_klines(
        self,
        token: dict[str, Any],
        interval: str,
        *,
        limit: int = 96,
        now_utc: datetime | None = None,
        force_refresh: bool = False,
    ) -> CachedFetchResult:
        """Multi-venue klines router: Spot -> Alpha -> Verified CEX -> GeckoTerminal DEX (cross-check safe)."""
        iv = VALID_CHART_INTERVALS.get(str(interval or "").strip().lower())
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        if not iv:
            return CachedFetchResult(data=[], fetched_at=now_dt, stale=True, error_class="bad_payload")

        rid = str(token.get("registry_id") or token.get("token_id") or token.get("symbol") or "").strip()
        ttl = ALPHA_KLINES_SHORT_TTL_SECONDS if iv in ("15m", "1h") else ALPHA_KLINES_LONG_TTL_SECONDS
        ck = (rid, iv, int(limit), "routed")
        hit = _lru_get(self._klines_cache, ck)
        if not force_refresh and hit is not None:
            age_s = max(0.0, (now_dt - hit[0]).total_seconds())
            if age_s < ttl:
                GLOBAL_PERF.record_cache("memory_hit", age_s=int(age_s))
                src_v = str(hit[1][0].get("venue") or "binance_alpha") if hit[1] else "binance_alpha"
                return CachedFetchResult(data=hit[1], fetched_at=hit[0], stale=False, source=src_v)
            if age_s < ALPHA_KLINES_SWR_GRACE_SECONDS:
                GLOBAL_PERF.record_cache("stale_hit", age_s=int(age_s))
                src_v = str(hit[1][0].get("venue") or "binance_alpha") if hit[1] else "binance_alpha"
                return CachedFetchResult(data=hit[1], fetched_at=hit[0], stale=True, source=src_v)

        ref_price = to_decimal(token.get("price"))
        candidates = self._candidate_venues_for_token(token, "klines")
        for venue in candidates:
            candles = await self._fetch_klines_from_venue(venue, token, iv, limit, now_dt)
            if not candles:
                continue
            # Symbol-only CEX collision guard against verified reference price (5.3c)
            if venue not in ("binance_spot", "binance_alpha", "geckoterminal") and ref_price and ref_price > 0:
                last_c = to_decimal(candles[-1].get("close"))
                if last_c is not None and last_c > 0:
                    if abs(last_c - ref_price) / ref_price > CROSS_CHECK_MAX_DEVIATION_RATIO:
                        logger.warning(
                            "Rejected %s symbol collision candles for %s (close=%s vs ref=%s)",
                            venue,
                            token.get("symbol"),
                            last_c,
                            ref_price,
                        )
                        continue
            _lru_set(self._klines_cache, ck, (now_dt, candles), LRU_KLINES_CAP)
            return CachedFetchResult(data=candles, fetched_at=now_dt, stale=False, source=venue)

        if hit is not None:
            src_v = str(hit[1][0].get("venue") or "binance_alpha") if hit[1] else "binance_alpha"
            return CachedFetchResult(data=hit[1], fetched_at=hit[0], stale=True, error_class="not_found", source=src_v)
        return CachedFetchResult(data=[], fetched_at=now_dt, stale=True, error_class="not_found", source="none")

    @staticmethod
    def _parse_iso_ms(raw: Any) -> int:
        if isinstance(raw, (int, float)):
            v = int(raw)
            return v if v > 10_000_000_000 else v * 1000
        s = str(raw or "").strip()
        if not s:
            return 0
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return int(dt.timestamp() * 1000)
        except ValueError:
            return 0

    async def get_routed_trades(
        self,
        token: dict[str, Any],
        *,
        from_id: int | None = None,
        limit: int = 50,
        now_utc: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], str, str | None]:
        """Multi-venue recent trades router: returns (normalized_trades, winning_venue, error_class)."""
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        sym = str(token.get("spot_base") or token.get("symbol") or "").strip().upper()
        ref_price = to_decimal(token.get("price"))
        candidates = self._candidate_venues_for_token(token, "trades")
        last_err: str | None = None

        for venue in candidates:
            trades: list[dict[str, Any]] = []
            if venue == "binance_spot" and sym:
                self.upstream_calls["binance_spot_trades"] += 1
                for pair in (f"{sym}USDT", f"{sym}USDC"):
                    for url in (BINANCE_SPOT_AGG_TRADES_PRIMARY, BINANCE_SPOT_AGG_TRADES_FALLBACK):
                        params: dict[str, Any] = {"symbol": pair, "limit": min(int(limit), 100)}
                        if from_id is not None:
                            params["fromId"] = int(from_id)
                        res = await self._allowlisted_get_json(url, params=params, timeout=CEX_KL_TRADES_TIMEOUT_SECONDS, source="binance_spot_trades")
                        if res.ok and isinstance(res.data, list) and res.data:
                            for tr in res.data:
                                if not isinstance(tr, dict):
                                    continue
                                p, q = to_decimal(tr.get("p")), to_decimal(tr.get("q"))
                                if p is None or q is None or p <= 0 or q <= 0:
                                    continue
                                tid_i = tr.get("a")
                                side = "sell" if tr.get("m") else "buy"
                                trades.append({
                                    "trade_key": f"spot:{pair}:{tid_i}" if tid_i is not None else f"spot:{pair}:{tr.get('T')}:{p}:{q}",
                                    "legacy_agg_id": int(tid_i) if str(tid_i or "").isdigit() else None,
                                    "side": side,
                                    "price": p,
                                    "quantity": q,
                                    "value_usd": p * q,
                                    "ts_ms": int(tr.get("T") or 0),
                                    "venue": "binance_spot",
                                })
                            if trades:
                                return trades, "binance_spot", None
                        elif res.error_class:
                            last_err = res.error_class

            elif venue == "binance_alpha" and token.get("alpha_id"):
                aid = str(token["alpha_id"]).strip()
                res_a = await self.get_alpha_agg_trades(token, from_id=from_id, limit=limit)
                if res_a.ok and isinstance(res_a.data, list) and res_a.data:
                    for tr in res_a.data:
                        if not isinstance(tr, dict):
                            continue
                        p, q = to_decimal(tr.get("p")), to_decimal(tr.get("q"))
                        if p is None or q is None or p <= 0 or q <= 0:
                            continue
                        tid_i = tr.get("a")
                        side = "sell" if tr.get("m") else "buy"
                        trades.append({
                            "trade_key": f"alpha:{aid}:{tid_i}" if tid_i is not None else f"alpha:{aid}:{tr.get('T')}:{p}:{q}",
                            "legacy_agg_id": int(tid_i) if str(tid_i or "").isdigit() else None,
                            "side": side,
                            "price": p,
                            "quantity": q,
                            "value_usd": p * q,
                            "ts_ms": int(tr.get("T") or 0),
                            "venue": "binance_alpha",
                        })
                    if trades:
                        return trades, "binance_alpha", None
                elif res_a.error_class:
                    last_err = res_a.error_class

            elif venue == "geckoterminal":
                pool_info = await self._resolve_dex_pool(token, now_utc=now_dt)
                if pool_info is not None:
                    gt_net, pool_addr = pool_info
                    self.upstream_calls["cex_trades"] += 1
                    res = await self._allowlisted_get_json(
                        f"{GECKOTERMINAL_NETWORKS_URL}/{gt_net}/pools/{pool_addr}/trades",
                        timeout=CEX_KL_TRADES_TIMEOUT_SECONDS,
                        source="geckoterminal",
                    )
                    if res.ok and isinstance(res.data, dict) and isinstance(res.data.get("data"), list):
                        for idx_t, row in enumerate(res.data["data"][: int(limit)]):
                            if not isinstance(row, dict):
                                continue
                            attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
                            kind_raw = str(attrs.get("kind") or "").strip().lower()
                            if kind_raw not in ("buy", "sell"):
                                continue
                            v_usd = to_decimal(attrs.get("volume_in_usd"))
                            if v_usd is None or v_usd <= 0:
                                continue
                            px = to_decimal(attrs.get("price_to_in_usd")) if kind_raw == "buy" else to_decimal(attrs.get("price_from_in_usd"))
                            if px is None or px <= 0:
                                px = ref_price or Decimal("1")
                            qty = v_usd / px if px > 0 else Decimal("0")
                            tx_h = str(attrs.get("tx_hash") or row.get("id") or idx_t)
                            trades.append({
                                "trade_key": f"gt:{gt_net}:{tx_h}:{idx_t}",
                                "legacy_agg_id": None,
                                "side": kind_raw,
                                "price": px,
                                "quantity": qty,
                                "value_usd": v_usd,
                                "ts_ms": self._parse_iso_ms(attrs.get("block_timestamp")),
                                "venue": "geckoterminal",
                            })
                        if trades:
                            return trades, "geckoterminal", None
                    elif res.error_class:
                        last_err = res.error_class

            elif sym:
                self.upstream_calls["cex_trades"] += 1
                raw_rows: list[dict[str, Any]] = []
                if venue == "okx":
                    res = await self._allowlisted_get_json(OKX_TRADES_URL, params={"instId": f"{sym}-USDT", "limit": min(int(limit), 100)}, source="okx")
                    for tr in ((res.data or {}).get("data") if isinstance(res.data, dict) else []) or []:
                        raw_rows.append({"id": tr.get("tradeId"), "p": tr.get("px"), "q": tr.get("sz"), "s": str(tr.get("side") or "").lower(), "ts": int(tr.get("ts") or 0)})
                elif venue == "bybit":
                    res = await self._allowlisted_get_json(BYBIT_TRADES_URL, params={"category": "spot", "symbol": f"{sym}USDT", "limit": min(int(limit), 60)}, source="bybit")
                    for tr in ((((res.data or {}).get("result") or {}) if isinstance(res.data, dict) else {}).get("list")) or []:
                        raw_rows.append({"id": tr.get("execId"), "p": tr.get("price"), "q": tr.get("size"), "s": str(tr.get("side") or "").lower(), "ts": int(tr.get("time") or 0)})
                elif venue == "mexc":
                    res = await self._allowlisted_get_json(MEXC_TRADES_URL, params={"symbol": f"{sym}USDT", "limit": min(int(limit), 100)}, source="mexc")
                    for tr in (res.data if isinstance(res.data, list) else []) or []:
                        sd = "sell" if tr.get("isBuyerMaker") else "buy"
                        raw_rows.append({"id": tr.get("id") or f"{tr.get('time')}:{tr.get('price')}:{tr.get('qty')}:{sd}", "p": tr.get("price"), "q": tr.get("qty"), "s": sd, "ts": int(tr.get("time") or 0)})
                elif venue == "gateio":
                    res = await self._allowlisted_get_json(GATEIO_TRADES_URL, params={"currency_pair": f"{sym}_USDT", "limit": min(int(limit), 100)}, source="gateio")
                    for tr in (res.data if isinstance(res.data, list) else []) or []:
                        raw_rows.append({"id": tr.get("id"), "p": tr.get("price"), "q": tr.get("amount"), "s": str(tr.get("side") or "").lower(), "ts": int(float(tr.get("create_time_ms") or 0))})
                elif venue == "kucoin":
                    res = await self._allowlisted_get_json(KUCOIN_TRADES_URL, params={"symbol": f"{sym}-USDT"}, source="kucoin")
                    for tr in ((res.data or {}).get("data") if isinstance(res.data, dict) else []) or []:
                        raw_rows.append({"id": tr.get("sequence"), "p": tr.get("price"), "q": tr.get("size"), "s": str(tr.get("side") or "").lower(), "ts": int(tr.get("time") or 0) // 1_000_000})
                elif venue == "bitget":
                    res = await self._allowlisted_get_json(BITGET_TRADES_URL, params={"symbol": f"{sym}USDT", "limit": min(int(limit), 100)}, source="bitget")
                    for tr in ((res.data or {}).get("data") if isinstance(res.data, dict) else []) or []:
                        raw_rows.append({"id": tr.get("tradeId"), "p": tr.get("price"), "q": tr.get("size"), "s": str(tr.get("side") or "").lower(), "ts": int(tr.get("ts") or 0)})
                elif venue == "bingx":
                    res = await self._allowlisted_get_json(BINGX_TRADES_URL, params={"symbol": f"{sym}-USDT", "limit": min(int(limit), 100)}, source="bingx")
                    for tr in ((res.data or {}).get("data") if isinstance(res.data, dict) else []) or []:
                        sd = "sell" if tr.get("buyerMaker") else "buy"
                        raw_rows.append({"id": tr.get("id"), "p": tr.get("price"), "q": tr.get("qty"), "s": sd, "ts": int(tr.get("time") or 0)})
                elif venue == "htx":
                    res = await self._allowlisted_get_json(HTX_TRADES_URL, params={"symbol": f"{sym.lower()}usdt", "size": min(int(limit), 50)}, source="htx")
                    for grp in ((res.data or {}).get("data") if isinstance(res.data, dict) else []) or []:
                        for tr in (grp.get("data") if isinstance(grp, dict) else []) or []:
                            raw_rows.append({"id": tr.get("trade-id") or tr.get("id"), "p": tr.get("price"), "q": tr.get("amount"), "s": str(tr.get("direction") or "").lower(), "ts": int(tr.get("ts") or 0)})
                elif venue == "coinbase":
                    for q_c in ("USDT", "USD"):
                        res = await self._allowlisted_get_json(f"{COINBASE_PRODUCTS_URL}/{sym}-{q_c}/trades", params={"limit": min(int(limit), 100)}, source="coinbase")
                        if res.ok and isinstance(res.data, list) and res.data:
                            for tr in res.data:
                                raw_rows.append({"id": tr.get("trade_id"), "p": tr.get("price"), "q": tr.get("size"), "s": str(tr.get("side") or "").lower(), "ts": self._parse_iso_ms(tr.get("time"))})
                            break

                # Apply price collision guard against reference price before trusting symbol-only CEX trades
                for rr in raw_rows:
                    p, q = to_decimal(rr.get("p")), to_decimal(rr.get("q"))
                    sd = str(rr.get("s") or "").lower()
                    if p is None or q is None or p <= 0 or q <= 0 or sd not in ("buy", "sell"):
                        continue
                    if ref_price and ref_price > 0 and abs(p - ref_price) / ref_price > CROSS_CHECK_MAX_DEVIATION_RATIO:
                        trades.clear()
                        break
                    tkey_id = rr.get("id") or f"{rr.get('ts')}:{p}:{q}:{sd}"
                    trades.append({
                        "trade_key": f"{venue}:{sym}:{tkey_id}",
                        "legacy_agg_id": None,
                        "side": sd,
                        "price": p,
                        "quantity": q,
                        "value_usd": p * q,
                        "ts_ms": int(rr.get("ts") or 0),
                        "venue": venue,
                    })
                if trades:
                    return trades, venue, None

        return [], "none", last_err or "not_found"

    # --- 7. Chart PNG (Off-loop ThreadPoolExecutor + LRU cached per token+interval+last-candle-time) ---
    async def get_chart_png(
        self, token: dict[str, Any], interval: str
    ) -> tuple[bytes | None, list[dict[str, Any]], datetime, bool]:
        iv = VALID_CHART_INTERVALS.get(str(interval or "").strip().lower(), "1h")
        limit = 96 if iv in ("15m", "1h") else 90
        kl_res = await self.get_routed_klines(token, iv, limit=limit)
        klines = kl_res.data or []
        if not klines:
            return None, [], kl_res.fetched_at, kl_res.stale
        last_ot = int(klines[-1]["open_time_ms"])
        ck = (str(token.get("registry_id") or token["token_id"]), iv, last_ot)
        cached_png = _lru_get(self._chart_png_cache, ck)
        if cached_png is not None:
            return cached_png, klines, kl_res.fetched_at, kl_res.stale
        t_ren0 = time.monotonic()
        loop = asyncio.get_running_loop()
        png = await loop.run_in_executor(self._png_executor, render_candlestick_png, str(token["symbol"]), iv, klines)
        if (tm := get_current_tap()) is not None:
            tm.render_ms += max(0.0, (time.monotonic() - t_ren0) * 1000.0)
        _lru_set(self._chart_png_cache, ck, png, LRU_PNG_CAP)
        return png, klines, kl_res.fetched_at, kl_res.stale

    # --- 7. Hourly Volume Summary + Unit-Mismatch Guard + Bar PNG (Section 7.3) ---
    def compute_hourly_volume_metrics(
        self,
        token: dict[str, Any],
        klines: list[dict[str, Any]],
        *,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Compute 24h hourly bars, busiest hour, latest complete hour, median multiple & unit check."""
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        now_ms = int(now_dt.timestamp() * 1000)
        ordered = sorted(klines, key=lambda k: int(k["open_time_ms"]))[-25:]
        if not ordered:
            return {"bars": [], "complete_count": 0, "unit_adjusted": False}

        # Unit-mismatch guard (Section 3.8 & 7.3): compare sum of 1h quoteVolume vs token_list volume24h
        raw_vols = [to_decimal(k.get("quote_volume")) or Decimal("0") for k in ordered[-24:]]
        sum_24 = sum(raw_vols, Decimal("0"))
        ref_vol_24 = to_decimal(token.get("volume_24h"))
        scale_factor = Decimal("1")
        unit_adjusted = False
        if ref_vol_24 is not None and ref_vol_24 > 0 and sum_24 > 0:
            ratio = sum_24 / ref_vol_24
            if ratio > Decimal("10") or ratio < Decimal("0.1"):
                scale_factor = ref_vol_24 / sum_24
                unit_adjusted = True
                self.unit_discrepancy_count += 1
                logger.warning(
                    "Alpha kline quoteVolume unit mismatch for %s (ratio=%s); scaling to token-list volume24h",
                    token.get("symbol"),
                    ratio.quantize(Decimal("0.01")),
                )

        bars: list[dict[str, Any]] = []
        for idx, k in enumerate(ordered):
            ct_ms = int(k.get("close_time_ms") or 0)
            is_incomplete = (idx == len(ordered) - 1) and (ct_ms > now_ms)
            scaled_v = (to_decimal(k.get("quote_volume")) or Decimal("0")) * scale_factor
            bars.append(
                {
                    "open_time_ms": int(k["open_time_ms"]),
                    "open_time_dt": k["open_time_dt"],
                    "volume_usd": scaled_v,
                    "is_current_incomplete": is_incomplete,
                }
            )
        # Keep up to 24 bars (latest 24 including current incomplete hour if present)
        if len(bars) > 24:
            bars = bars[-24:]

        complete_bars = [b for b in bars if not b["is_current_incomplete"]]
        current_bar = next((b for b in bars if b["is_current_incomplete"]), None)
        busiest = max(complete_bars, key=lambda b: b["volume_usd"]) if complete_bars else None
        quietest = min(complete_bars, key=lambda b: b["volume_usd"]) if complete_bars else None
        latest_complete = complete_bars[-1] if complete_bars else None

        median_prev: Decimal | None = None
        multiple: Decimal | None = None
        if len(complete_bars) >= 6 and latest_complete is not None:
            prev_vals = [b["volume_usd"] for b in complete_bars[:-1]]
            med_val = Decimal(str(statistics.median(prev_vals)))
            median_prev = med_val
            if med_val > 0:
                multiple = (latest_complete["volume_usd"] / med_val).quantize(
                    Decimal("0.1"), rounding=ROUND_HALF_UP
                )

        return {
            "bars": bars,
            "complete_count": len(complete_bars),
            "busiest": busiest,
            "quietest": quietest,
            "latest_complete": latest_complete,
            "current_incomplete": current_bar,
            "median_prev": median_prev,
            "multiple": multiple,
            "unit_adjusted": unit_adjusted,
            "venue": str(ordered[0].get("venue") or "binance_alpha") if ordered else None,
        }

    async def get_hourly_volume_package(
        self, token: dict[str, Any], *, now_utc: datetime | None = None
    ) -> tuple[bytes | None, dict[str, Any], datetime, bool]:
        kl_res = await self.get_routed_klines(token, "1h", limit=25, now_utc=now_utc)
        metrics = self.compute_hourly_volume_metrics(token, kl_res.data or [], now_utc=now_utc)
        if kl_res.source and not metrics.get("venue"):
            metrics["venue"] = kl_res.source
        bars = metrics.get("bars") or []
        if not bars:
            return None, metrics, kl_res.fetched_at, kl_res.stale
        last_ot = int(bars[-1]["open_time_ms"])
        ck = (str(token.get("registry_id") or token["token_id"]), last_ot)
        cached_png = _lru_get(self._hourly_png_cache, ck)
        if cached_png is not None:
            return cached_png, metrics, kl_res.fetched_at, kl_res.stale
        t_ren0 = time.monotonic()
        loop = asyncio.get_running_loop()
        sym = str(token["symbol"])
        med = metrics.get("median_prev")
        png = await loop.run_in_executor(
            self._png_executor,
            lambda: render_hourly_volume_png(sym, bars, median_vol=med),
        )
        if (tm := get_current_tap()) is not None:
            tm.render_ms += max(0.0, (time.monotonic() - t_ren0) * 1000.0)
        _lru_set(self._hourly_png_cache, ck, png, LRU_PNG_CAP)
        return png, metrics, kl_res.fetched_at, kl_res.stale

    # --- 8. Verified CoinGecko Project Enrichment (24h Cache, Contract-Exact Match Only!) ---
    async def get_verified_coingecko_detail(
        self, token: dict[str, Any], *, now_utc: datetime | None = None
    ) -> dict[str, Any] | None:
        """Return CoinGecko project detail ONLY for a verified contract_exact or manual mapping.

        Unverified symbol-only matches MUST return None (never attach wrong project's description/links!).
        """
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        tid = str(token.get("token_id") or "")
        if not tid:
            return None

        mapping = (
            await self.db.get_coingecko_id_map(tid)
            if self.db is not None and hasattr(self.db, "get_coingecko_id_map")
            else None
        )
        ttl_mult = self.cg_pool.budget_ttl_multiplier(now_dt)

        if mapping is not None:
            method = str(mapping.get("match_method") or "unmatched")
            verified_at = mapping.get("verified_at")
            if method == "unmatched":
                if isinstance(verified_at, datetime) and (now_dt - ensure_utc(verified_at)).total_seconds() < COINGECKO_UNMATCHED_TTL_SECONDS * ttl_mult:
                    return None
            elif method not in ("contract_exact", "manual"):
                # Symbol-only unverified match MUST NOT attach project description/links (Section 7.5 & 7.12)!
                return None

        cg_id = str((mapping or {}).get("coingecko_id") or "").strip() if mapping and mapping.get("match_method") in ("contract_exact", "manual") else ""
        if (
            not cg_id
            and token.get("coingecko_id")
            and not token.get("is_copycat")
            and not token.get("is_ambiguous_symbol")
            and not (mapping and mapping.get("match_method") == "unmatched")
        ):
            cg_id = str(token["coingecko_id"]).strip()
        if not cg_id:
            # Resolve strictly via contract-exact CoinGecko lookup if keys are configured
            platform = resolve_coingecko_platform(token.get("chain_name"), token.get("chain_id"))
            contract = str(token.get("contract_address") or "").strip()
            if not platform or not contract or not self.cg_pool.has_any_key:
                return None
            self.upstream_calls["coingecko"] += 1
            try:
                res = await asyncio.wait_for(
                    self.cg_pool.get_json(
                        f"coins/{platform}/contract/{contract.lower()}",
                        params={"localization": "false", "tickers": "false", "community_data": "false", "developer_data": "false"},
                        now_utc=now_dt,
                    ),
                    timeout=PROJECT_ENRICH_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                res = UpstreamResult(ok=False, error_class="network")
            if res.ok and isinstance(res.data, dict) and res.data.get("id"):
                cg_id = str(res.data["id"]).strip()
                if self.db is not None and hasattr(self.db, "upsert_coingecko_id_map"):
                    await self.db.upsert_coingecko_id_map(
                        token_id=tid,
                        symbol=str(token.get("symbol") or ""),
                        contract_address=contract,
                        coingecko_id=cg_id,
                        match_method="contract_exact",
                        now_utc=now_dt,
                    )
                detail = self._extract_cg_detail(res.data, now_dt)
                _lru_set(self._cg_detail_cache, cg_id, (now_dt, detail), LRU_CG_DETAIL_CAP)
                return detail
            if res.error_class == "not_found" and self.db is not None and hasattr(self.db, "upsert_coingecko_id_map"):
                await self.db.upsert_coingecko_id_map(
                    token_id=tid,
                    symbol=str(token.get("symbol") or ""),
                    contract_address=contract,
                    coingecko_id=None,
                    match_method="unmatched",
                    now_utc=now_dt,
                )
            return None

        # Fetch /coins/{id} from 24h RAM/DB cache or upstream
        hit = _lru_get(self._cg_detail_cache, cg_id)
        if hit is not None and (now_dt - hit[0]).total_seconds() < COINGECKO_DETAIL_TTL_SECONDS * ttl_mult:
            GLOBAL_PERF.record_cache("memory_hit", age_s=int((now_dt - hit[0]).total_seconds()))
            return hit[1]

        cache_key = f"cg:coin:{cg_id}"
        if self.db is not None and hasattr(self.db, "get_market_cache"):
            mc = await self.db.get_market_cache(cache_key)
            if mc and isinstance(mc.get("expires_at"), datetime) and ensure_utc(mc["expires_at"]) > now_dt:
                detail = dict(mc["payload"])
                detail["fetched_at"] = ensure_utc(mc["fetched_at"])
                detail["stale"] = False
                _lru_set(self._cg_detail_cache, cg_id, (detail["fetched_at"], detail), LRU_CG_DETAIL_CAP)
                GLOBAL_PERF.record_cache("db_hit", age_s=int(max(0, (now_dt - detail["fetched_at"]).total_seconds())))
                return detail

        if not self.cg_pool.has_any_key:
            if hit is not None:
                stale_copy = dict(hit[1])
                stale_copy["stale"] = True
                return stale_copy
            return None

        self.upstream_calls["coingecko"] += 1
        try:
            res = await asyncio.wait_for(
                self.cg_pool.get_json(
                    f"coins/{cg_id}",
                    params={
                        "localization": "false",
                        "tickers": "false",
                        "market_data": "false",
                        "community_data": "false",
                        "developer_data": "false",
                    },
                    now_utc=now_dt,
                ),
                timeout=PROJECT_ENRICH_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            res = UpstreamResult(ok=False, error_class="network")
        if res.ok and isinstance(res.data, dict):
            detail = self._extract_cg_detail(res.data, now_dt)
            _lru_set(self._cg_detail_cache, cg_id, (now_dt, detail), LRU_CG_DETAIL_CAP)
            if self.db is not None and hasattr(self.db, "set_market_cache"):
                await self.db.set_market_cache(
                    cache_key,
                    {k: v for k, v in detail.items() if k != "fetched_at"},
                    source="coingecko",
                    ttl_seconds=COINGECKO_DETAIL_TTL_SECONDS * ttl_mult,
                    now_utc=now_dt,
                )
            return detail

        # Stale-while-error fallback if keys down/cooling
        if hit is not None:
            stale_copy = dict(hit[1])
            stale_copy["stale"] = True
            return stale_copy
        if self.db is not None and hasattr(self.db, "get_market_cache"):
            mc = await self.db.get_market_cache(cache_key)
            if mc and isinstance(mc.get("payload"), dict):
                detail = dict(mc["payload"])
                detail["fetched_at"] = ensure_utc(mc["fetched_at"])
                detail["stale"] = True
                return detail
        return None

    @staticmethod
    def _extract_cg_detail(raw: dict[str, Any], fetched_at: datetime) -> dict[str, Any]:
        desc_obj = raw.get("description") if isinstance(raw.get("description"), dict) else {}
        desc_raw = re.sub(r"<[^>]+>", "", str(desc_obj.get("en") or "")).strip()
        desc_short = desc_raw[:380].rsplit(" ", 1)[0] + "…" if len(desc_raw) > 380 else desc_raw
        cats = [str(c).strip() for c in (raw.get("categories") or []) if str(c or "").strip()][:4]
        links_obj = raw.get("links") if isinstance(raw.get("links"), dict) else {}
        homepages = [u for u in (links_obj.get("homepage") or []) if isinstance(u, str) and u.startswith("https://")]
        tw = str(links_obj.get("twitter_screen_name") or "").strip().lstrip("@")
        tg = str(links_obj.get("telegram_channel_identifier") or "").strip().lstrip("@")
        return {
            "coingecko_id": str(raw.get("id") or ""),
            "name": str(raw.get("name") or ""),
            "description_en": desc_short,
            "categories": cats,
            "website": homepages[0] if homepages else None,
            "twitter_url": f"https://x.com/{tw}" if tw else None,
            "telegram_url": f"https://t.me/{tg}" if tg else None,
            "fetched_at": fetched_at,
            "stale": False,
        }

    async def search_coingecko_wider(
        self, query: str, *, now_utc: datetime | None = None
    ) -> list[dict[str, Any]]:
        """Explicit user-tapped wider CoinGecko search, cached 24h per query."""
        q = (query or "").strip().lower()
        if not q or not self.cg_pool.has_any_key:
            return []
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        hit = _lru_get(self._cg_search_cache, q)
        if hit is not None and (now_dt - hit[0]).total_seconds() < COINGECKO_SEARCH_TTL_SECONDS:
            return hit[1]
        self.upstream_calls["coingecko"] += 1
        try:
            res = await asyncio.wait_for(
                self.cg_pool.get_json("search", params={"query": q}, now_utc=now_dt),
                timeout=PROJECT_ENRICH_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            res = UpstreamResult(ok=False, error_class="network")
        if res.ok and isinstance(res.data, dict) and isinstance(res.data.get("coins"), list):
            coins = [
                {
                    "id": str(c.get("id") or ""),
                    "symbol": str(c.get("symbol") or "").upper(),
                    "name": str(c.get("name") or ""),
                }
                for c in res.data["coins"][:8]
                if c.get("id") and c.get("symbol")
            ]
            _lru_set(self._cg_search_cache, q, (now_dt, coins), LRU_CG_SEARCH_CAP)
            return coins
        return hit[1] if hit is not None else []

    async def get_project_description_for_lang(
        self, coingecko_id: str, desc_en: str, lang: str
    ) -> tuple[str, bool]:
        """Return (description_text, fallback_english_note) with cached BN Gemini translation & numeric guard."""
        if not desc_en or normalize_lang(lang) != "bn":
            return desc_en, False
        d_hash = hashlib.sha256(desc_en.encode("utf-8")).hexdigest()[:16]
        ck = (str(coingecko_id), d_hash)
        cached_bn = _lru_get(self._bn_desc_cache, ck)
        if cached_bn is not None:
            return cached_bn, False
        if self.gemini is None:
            return desc_en, True
        try:
            translated = None
            if hasattr(self.gemini, "translate_text_bn"):
                translated = await asyncio.wait_for(
                    self.gemini.translate_text_bn(desc_en),
                    timeout=PROJECT_ENRICH_TIMEOUT_SECONDS,
                )
            elif hasattr(self.gemini, "generate_text"):
                prompt = (
                    "Translate this crypto project description into natural concise Bengali. "
                    "Keep ALL numbers, percentages, token symbols, names and URLs EXACTLY unchanged:\n\n"
                    + desc_en
                )
                translated = await asyncio.wait_for(
                    self.gemini.generate_text(prompt),
                    timeout=PROJECT_ENRICH_TIMEOUT_SECONDS,
                )
            if isinstance(translated, str) and verify_translation_preserves_numbers_and_urls(desc_en, translated):
                clean_bn = translated.strip()
                _lru_set(self._bn_desc_cache, ck, clean_bn, LRU_BN_DESC_CAP)
                return clean_bn, False
            logger.warning("Discarded BN project translation for %s (number/URL integrity check failed)", coingecko_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("BN project translation failed for %s: %s", coingecko_id, type(exc).__name__)
        return desc_en, True

    def source_health_snapshot(self) -> dict[str, Any]:
        """Secret-free source health summary for Admin Panel (Section 10.2 & v2.1.4)."""
        now_dt = datetime.now(timezone.utc)
        reg = self._registry_snapshot
        venue_counts = {
            k: len(v)
            for k, v in (self._venue_symbols_cache[1].items() if self._venue_symbols_cache else ())
        }
        return {
            "binance_alpha": {
                "last_list_ok": self.binance_last_list_ok,
                "token_count": self.binance_token_count,
                "last_ticker_ok": self.binance_last_ticker_ok,
                "last_klines_ok": self.binance_last_klines_ok,
                "last_agg_ok": self.binance_last_agg_ok,
                "last_error": self._alpha_list_last_error,
                "unit_discrepancies": self.unit_discrepancy_count,
            },
            "universal_registry": {
                "ready": self._registry_ready,
                "last_build_ms": round(self.last_registry_build_ms, 1),
                "total_tokens": len(reg.entries) if reg else 0,
                "alpha_age_s": int((now_dt - self._alpha_snapshot.fetched_at).total_seconds()) if self._alpha_snapshot else None,
                "spot_symbol_count": self.spot_symbol_count,
                "spot_age_s": int((now_dt - self._spot_universe_cache[0]).total_seconds()) if self._spot_universe_cache else None,
                "cg_coin_list_count": len(self._cg_coin_list_cache[1]) if self._cg_coin_list_cache else 0,
                "cg_list_age_s": int((now_dt - self._cg_coin_list_cache[0]).total_seconds()) if self._cg_coin_list_cache else None,
                "cg_markets_count": len(self._cg_markets_cache[1]) if self._cg_markets_cache else 0,
                "cg_markets_age_s": int((now_dt - self._cg_markets_cache[0]).total_seconds()) if self._cg_markets_cache else None,
                "venue_counts": venue_counts,
                "dex_cached_count": len(self._dex_tokens_cache),
                "dex_on_demand_hits": self.dex_on_demand_hits,
            },
            "cache_sizes": {
                "quotes": len(self._universal_quote_cache),
                "tickers": len(self._ticker_cache),
                "klines": len(self._klines_cache),
                "charts": len(self._chart_png_cache),
                "hourly": len(self._hourly_png_cache),
                "file_ids": len(self._photo_file_id_cache),
                "cg_details": len(self._cg_detail_cache),
                "search": len(self._search_cache),
                "capabilities": len(self._capability_cache),
            },
            "coingecko_slots": self.cg_pool.health_summary(),
            "optional_providers": {
                "backers": self._backers_provider_configured,
                "unlocks": self._unlocks_provider_configured,
                "upcoming": self._upcoming_provider_configured,
            },
            "upstream_calls": dict(self.upstream_calls),
        }
