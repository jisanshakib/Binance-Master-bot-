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

import httpx

from bot.checkers.http_client import FetchError, OfficialBinanceClient
from bot.formatting import DHAKA_TZ, ensure_utc, escape
from bot.i18n import normalize_lang, to_bn_digits
from bot.perf import GLOBAL_PERF, get_current_tap
from bot.services.prices import ALL_PUBLIC_SOURCES, SOURCE_STABLECOIN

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
    "tools_price": "class_a",
    "tools_info": "class_a",
    "tools_chart": "class_b_feed",
    "tools_hourly": "class_b_feed",
    "alerts_price": "class_b_alpha",
    "alerts_whale": "class_b_feed",
    "alerts_spike": "class_b_feed",
    "details_project": "class_c",
    "details_backers": "class_c",
    "details_unlocks": "class_c",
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

    USER_AGENT = "BinanceMasterEventBot/2.1.3 (+https://t.me/BinanceMasterEventbot)"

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
    ) -> UpstreamResult:
        """Execute GET JSON via OfficialBinanceClient (preserving 418/429 backoff, headers & SSRF rules)."""
        try:
            payload = await client.get_json(
                url,
                params=params,
                headers=headers,
                bypass_cache=True,
                raise_on_error=True,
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
    ) -> UpstreamResult:
        client = await self._get_client()
        if self._uses_official_binance_interface(client):
            return await self._get_via_official_binance_client(
                client,
                url,
                params=params,
                headers=headers,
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

            try:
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
        comp = zlib.compress(bytes(raw), level=6)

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
    return {
        "token_id": f"spot:{sym}",
        "alpha_id": None,
        "symbol": sym,
        "name": name,
        "chain_id": None,
        "chain_name": "Spot",
        "contract_address": None,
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
        "is_spot_only": True,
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
    kind: str  # exact_list | suggestions | no_match | not_supported_here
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

        # Bounded off-loop executor for pure-Python PNG chart rendering
        self._png_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bme_png")

        # Health telemetry
        self.binance_last_list_ok: datetime | None = None
        self.binance_token_count: int = 0
        self.binance_last_ticker_ok: datetime | None = None
        self.binance_last_klines_ok: datetime | None = None
        self.binance_last_agg_ok: datetime | None = None
        self.unit_discrepancy_count: int = 0
        self.upstream_calls: dict[str, int] = {
            "alpha_list": 0,
            "alpha_ticker": 0,
            "alpha_klines": 0,
            "alpha_agg_trades": 0,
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
        pair = self.resolve_alpha_pair_symbol(token)
        if not iv or not pair:
            return False
        ck = (pair, iv, int(limit))
        hit = self._klines_cache.get(ck)
        if hit is None:
            return True
        now_dt = ensure_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        return max(0.0, (now_dt - hit[0]).total_seconds()) >= ALPHA_KLINES_SWR_GRACE_SECONDS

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

    async def warmup(self) -> dict[str, Any]:
        """Startup / background prewarm: L2 DB -> L1 RAM immediately, then upstream refresh."""
        now_dt = datetime.now(timezone.utc)
        if self._alpha_snapshot is None and self.db is not None and hasattr(self.db, "list_alpha_tokens"):
            try:
                db_rows = await self.db.list_alpha_tokens(include_offline=True)
                if db_rows:
                    fb_dt = ensure_utc(db_rows[0].get("raw_updated_at") or now_dt)
                    self._alpha_snapshot = AlphaMarketSnapshot.from_rows(fb_dt, db_rows)
                    self.binance_token_count = len(db_rows)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Alpha L2 DB prewarm skipped: %s", type(exc).__name__)
        res = await self.get_alpha_token_list(force_refresh=True)
        if self._alpha_db_task is not None and not self._alpha_db_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._alpha_db_task), timeout=5.0)
            except Exception:  # noqa: BLE001
                pass
        return {"count": len(res.data or []), "stale": res.stale}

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
                for item in res.data["data"]:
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
                    if (tm := get_current_tap()) is not None:
                        tm.parse_ms += max(0.0, (time.monotonic() - t_parse0) * 1000.0)
                    # Persist L2 asynchronously so cold/refreshing taps never wait on DB write RTT
                    self._schedule_alpha_db_upsert(norm_rows, now_dt)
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
        tid = str(token_id or "").strip()
        if tid.upper().startswith("SPOT:"):
            sym_u = tid.split(":", 1)[1].strip().upper()
            if sym_u in HYPE_MAJOR_NAME_BY_SYM:
                return build_spot_major_row(sym_u), res.fetched_at, res.stale
        snap = self._alpha_snapshot
        if snap is not None and snap.fetched_at == res.fetched_at:
            row = snap.by_token_id.get(tid)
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
        support_class: str,
    ) -> dict[str, Any] | None:
        sym_u = sym.upper()
        # Look for a genuinely liquid, live Alpha row matching sym
        if snap is not None:
            for tk in snap.hype_alpha_live:
                if str(tk.get("symbol") or "").strip().upper() != sym_u:
                    continue
                if support_class == "class_b_feed" and not tk.get("alpha_id"):
                    continue
                vol = to_decimal(tk.get("volume_24h")) or Decimal("0")
                if vol >= Decimal("100000"):
                    return tk
        if support_class in ("class_a", "class_c"):
            return build_spot_major_row(sym_u)
        return None

    async def get_hype_picker_defaults(
        self,
        feature: str = "tools_price",
        *,
        page: int = 0,
        page_size: int = HYPE_PICKER_FIRST_SCREEN_COUNT,
    ) -> tuple[list[dict[str, Any]], int, datetime, bool]:
        """Return precomputed hype default tokens for the requested feature support class (zero per-tap sort)."""
        t0 = time.monotonic()
        res = await self.get_alpha_token_list()
        snap = self._alpha_snapshot
        if snap is None or snap.fetched_at != res.fetched_at:
            snap = AlphaMarketSnapshot.from_rows(res.fetched_at, list(res.data or []))
            self._alpha_snapshot = snap

        s_class = resolve_picker_support_class(feature)
        alpha_pool = snap.hype_alpha_feed if s_class == "class_b_feed" else snap.hype_alpha_live

        majors_resolved: list[dict[str, Any]] = []
        major_tids: set[str] = set()
        major_syms: set[str] = set()
        for m_sym, _ in HYPE_MAJORS:
            m_row = self._resolve_major_for_class(snap, m_sym, s_class)
            if m_row is not None:
                majors_resolved.append(m_row)
                major_tids.add(str(m_row.get("token_id") or ""))
                major_syms.add(m_sym)

        movers_filtered = [
            tk
            for tk in alpha_pool
            if str(tk.get("token_id") or "") not in major_tids
            and str(tk.get("symbol") or "").strip().upper() not in major_syms
        ]

        # On first screen: up to 6 majors + top live moving Alpha tokens (= 10 buttons total),
        # remaining canonical majors join page 1+ before additional Alpha movers.
        if s_class in ("class_a", "class_c"):
            head_majors = majors_resolved[:HYPE_FIRST_SCREEN_MAJORS_CAP]
            tail_majors = majors_resolved[HYPE_FIRST_SCREEN_MAJORS_CAP:]
            need_head_movers = max(0, page_size - len(head_majors))
            full_list = head_majors + movers_filtered[:need_head_movers] + tail_majors + movers_filtered[need_head_movers:]
        else:
            full_list = majors_resolved + movers_filtered

        total_pages = max(1, (len(full_list) + page_size - 1) // page_size)
        p = max(0, min(int(page), total_pages - 1))
        chunk = full_list[p * page_size : (p + 1) * page_size]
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
        """Shared deterministic token search + stdlib typo suggestions on L1 snapshot (0 upstream calls)."""
        res = await self.get_alpha_token_list()
        snap = self._alpha_snapshot
        if snap is None or snap.fetched_at != res.fetched_at:
            snap = AlphaMarketSnapshot.from_rows(res.fetched_at, list(res.data or []))
            self._alpha_snapshot = snap

        s_class = resolve_picker_support_class(feature)
        q, q_disp, is_contract_q = normalize_picker_query(raw_query, snap.all_symbols_upper)
        defaults_page, _, _, _ = await self.get_hype_picker_defaults(feature, page=0)
        if not q:
            return PickerSearchOutcome(
                kind="no_match",
                defaults=tuple(defaults_page),
                fetched_at=res.fetched_at,
                stale=res.stale,
            )

        # Build supported canonical majors map for matching Steps 3-6
        supported_majors: list[dict[str, Any]] = []
        unsupported_major_sym: str | None = None
        for m_sym, m_name in HYPE_MAJORS:
            m_row = self._resolve_major_for_class(snap, m_sym, s_class)
            if m_row is not None:
                supported_majors.append(m_row)
            else:
                if q == m_sym.lower() or q == m_name.lower() or HYPE_MAJOR_ALIASES.get(q) == m_sym:
                    unsupported_major_sym = m_sym

        scored: list[tuple[int, int, Decimal, str, str, dict[str, Any]]] = []
        seen_ids: set[str] = set()

        def _consider(rank: int, is_dead: int, vol: Decimal, tk: dict[str, Any]) -> None:
            tid = str(tk.get("token_id") or "")
            if tid and tid in seen_ids:
                return
            if tid:
                seen_ids.add(tid)
            scored.append((is_dead, rank, -vol, str(tk.get("symbol") or "").upper(), tid, tk))

        # Supported majors in Steps 3-6 (ranked identically by symbol/name accuracy; canonical high cap priority)
        alias_sym = HYPE_MAJOR_ALIASES.get(q)
        for idx, m_tk in enumerate(supported_majors):
            m_sym_l = str(m_tk.get("symbol") or "").lower()
            m_name_l = str(m_tk.get("name") or "").lower()
            is_dead = 1 if (m_tk.get("offline") or m_tk.get("offsell")) else 0
            canonical_vol = Decimal("999999999999") - Decimal(idx)
            if m_sym_l == q or (alias_sym and alias_sym.lower() == m_sym_l and q in HYPE_MAJOR_ALIASES and m_name_l != q):
                # Distinguish symbol exact (rank 2) vs alias/name exact (rank 3)
                r = 2 if m_sym_l == q else 3
                _consider(r, is_dead, canonical_vol, m_tk)
            elif m_name_l == q:
                _consider(3, is_dead, canonical_vol, m_tk)
            elif m_sym_l.startswith(q):
                _consider(4, is_dead, canonical_vol, m_tk)
            elif m_name_l.startswith(q):
                _consider(5, is_dead, canonical_vol, m_tk)
            elif len(q) >= 2 and (q in m_name_l or q in m_sym_l):
                _consider(6, is_dead, canonical_vol, m_tk)

        # Alpha index: 0=contract exact, 1=contract prefix, 1b=alphaId exact, 2=sym exact, 3=name exact, 4=sym prefix, 5=name prefix, 6=name/sym substr
        for is_dead, sym_l, name_l, aid_l, contract_l, vol, _mcap, tk in snap.search_index:
            if s_class == "class_b_feed" and (is_dead or not aid_l):
                continue
            if s_class == "class_b_alpha" and (is_dead or to_decimal(tk.get("price")) is None):
                continue
            rk: int | None = None
            if contract_l and contract_l == q:
                rk = 0
            elif contract_l and contract_l.startswith(q) and len(q) >= 6:
                rk = 1
            elif aid_l and aid_l == q:
                rk = 1
            elif sym_l == q:
                rk = 2
            elif name_l == q:
                rk = 3
            elif sym_l.startswith(q):
                rk = 4
            elif name_l.startswith(q):
                rk = 5
            elif q in name_l or q in sym_l:
                rk = 6
            if rk is not None:
                _consider(rk, is_dead, vol, tk)

        if scored:
            scored.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))
            return PickerSearchOutcome(
                kind="exact_list",
                matches=tuple(item[5] for item in scored[:limit]),
                defaults=tuple(defaults_page),
                fetched_at=res.fetched_at,
                stale=res.stale,
            )

        # If exact query matched an unsupported Spot major on Class B -> explicit not-supported-here
        if unsupported_major_sym:
            return PickerSearchOutcome(
                kind="not_supported_here",
                not_supported_symbol=unsupported_major_sym,
                defaults=tuple(defaults_page),
                fetched_at=res.fetched_at,
                stale=res.stale,
            )

        # Never fuzzy-suggest contracts on near-miss contract addresses (Section 9.4)
        if is_contract_q:
            return PickerSearchOutcome(
                kind="no_match",
                defaults=tuple(defaults_page),
                is_contract_query=True,
                fetched_at=res.fetched_at,
                stale=res.stale,
            )

        # Step 7: Deterministic stdlib typo suggestions ONLY when steps 1-6 found nothing
        q_clean = re.sub(r"[^a-z0-9]", "", q)
        q_sound = _sound_normalize_fuzzy(q)
        if not q_clean:
            return PickerSearchOutcome(
                kind="no_match",
                defaults=tuple(defaults_page),
                fetched_at=res.fetched_at,
                stale=res.stale,
            )

        # Build pool: supported majors + class-filtered fuzzy_index
        cand_entries: list[tuple[str, str, str, str, str, str, int, int, dict[str, Any]]] = []
        for idx, m_tk in enumerate(supported_majors):
            s_l = str(m_tk.get("symbol") or "").lower()
            n_l = str(m_tk.get("name") or "").lower()
            cand_entries.append(
                (
                    s_l,
                    re.sub(r"[^a-z0-9]", "", s_l),
                    _sound_normalize_fuzzy(s_l),
                    n_l,
                    re.sub(r"[^a-z0-9]", "", n_l),
                    _sound_normalize_fuzzy(n_l),
                    0,
                    -100 + idx,
                    m_tk,
                )
            )
        for entry in snap.fuzzy_index:
            tk_f = entry[8]
            if s_class == "class_b_feed" and (entry[6] or not tk_f.get("alpha_id")):
                continue
            if s_class == "class_b_alpha" and (entry[6] or to_decimal(tk_f.get("price")) is None):
                continue
            cand_entries.append(entry)

        best_by_tid: dict[str, tuple[tuple[int, int, int, int, int, int, str], dict[str, Any]]] = {}
        q_len = len(q_clean)
        for sym_l, s_clean, s_sound, _name_l, n_clean, n_sound, is_dead, h_rank, tk in cand_entries:
            if not s_clean:
                continue
            max_sym_dist = 1 if len(s_clean) <= 4 else 2
            max_name_dist = 1 if q_len <= 4 else 2

            d_sym = damerau_levenshtein(q_clean, s_clean) if abs(q_len - len(s_clean)) <= max_sym_dist else 99
            d_s_sound = damerau_levenshtein(q_sound, s_sound) if (q_sound and s_sound and abs(len(q_sound) - len(s_sound)) <= 1) else 99
            sym_hit = (d_sym <= max_sym_dist) or (d_s_sound == 0) or (d_s_sound == 1 and q_len >= 3 and q_clean[0] == s_clean[0])

            d_name = 99
            if n_clean and q_len >= 4 and len(n_clean) >= 4:
                if abs(q_len - len(n_clean)) <= max_name_dist:
                    d_name = damerau_levenshtein(q_clean, n_clean)
                d_n_sound = damerau_levenshtein(q_sound, n_sound) if (q_sound and n_sound and abs(len(q_sound) - len(n_sound)) <= 1) else 99
                if d_n_sound < d_name and (d_n_sound == 0 or (q_clean[0] == n_clean[0])):
                    d_name = min(d_name, d_n_sound)
            name_hit = d_name <= max_name_dist

            if not (sym_hit or name_hit):
                continue

            # Score tuple: smaller is better
            eff_dist = min(
                d_sym if sym_hit else 99,
                d_s_sound if (d_s_sound <= 1 and sym_hit) else 99,
                d_name if name_hit else 99,
            )
            # First-char check for tiny short queries (avoid false positives like zzzzqq matching anything!)
            if q_len <= 4 and eff_dist >= 2:
                continue
            first_miss = 0 if (q_clean[0] == s_clean[0] or (n_clean and q_clean[0] == n_clean[0])) else 1
            max_cp = max(_common_prefix_len(q_clean, s_clean), _common_prefix_len(q_clean, n_clean))
            score = (
                is_dead,
                eff_dist,
                first_miss,
                -max_cp,
                0 if sym_hit else 1,
                h_rank,
                sym_l,
            )
            tid = str(tk.get("token_id") or sym_l)
            prev_s = best_by_tid.get(tid)
            if prev_s is None or score < prev_s[0]:
                best_by_tid[tid] = (score, tk)

        if best_by_tid:
            ordered_sugg = [
                item[1]
                for item in sorted(best_by_tid.values(), key=lambda x: x[0])[:5]
            ]
            return PickerSearchOutcome(
                kind="suggestions",
                suggestions=tuple(ordered_sugg),
                defaults=tuple(defaults_page),
                fetched_at=res.fetched_at,
                stale=res.stale,
            )

        # Also check if a typo was close to an unsupported Spot major in Class B (e.g. "Bitcon" in Whale Alert)
        if s_class.startswith("class_b"):
            for m_sym, m_name in HYPE_MAJORS:
                d_m_s = damerau_levenshtein(q_clean, m_sym.lower())
                d_m_n = damerau_levenshtein(q_clean, m_name.lower()) if q_len >= 4 else 99
                if (d_m_s <= 1 and q_clean[0] == m_sym.lower()[0]) or d_m_n <= 2:
                    return PickerSearchOutcome(
                        kind="not_supported_here",
                        not_supported_symbol=m_sym,
                        defaults=tuple(defaults_page),
                        fetched_at=res.fetched_at,
                        stale=res.stale,
                    )

        return PickerSearchOutcome(
            kind="no_match",
            defaults=tuple(defaults_page),
            fetched_at=res.fetched_at,
            stale=res.stale,
        )

    # --- 2. Search (Binance Alpha only by default — ZERO CoinGecko credits!) ---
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

    # --- 3. Top 5 Gainers & Top 5 Losers (Section 7.6) ---
    async def get_top_gainers_losers(
        self,
        *,
        min_volume_usd: Decimal = TOP_LOSERS_MIN_VOLUME_USD,
        top_n: int = 5,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], datetime, bool]:
        res = await self.get_alpha_token_list()
        snap = self._alpha_snapshot
        if (
            snap is not None
            and snap.fetched_at == res.fetched_at
            and min_volume_usd == TOP_LOSERS_MIN_VOLUME_USD
            and top_n <= 50
        ):
            return (
                list(snap.gainers_default[:top_n]),
                list(snap.losers_default[:top_n]),
                res.fetched_at,
                res.stale,
            )
        eligible: list[dict[str, Any]] = []
        for tk in res.data:
            if tk.get("offline") or tk.get("offsell"):
                continue
            price = to_decimal(tk.get("price"))
            pct = to_decimal(tk.get("percent_change_24h"))
            vol = to_decimal(tk.get("volume_24h"))
            if price is None or price <= 0 or pct is None or vol is None:
                continue
            if vol < min_volume_usd:
                continue
            eligible.append(tk)

        # Deterministic sort: highest pct desc, ties broken by highest volume24h desc, then token_id
        gainers = sorted(
            eligible,
            key=lambda tk: (
                -(to_decimal(tk["percent_change_24h"]) or Decimal("0")),
                -(to_decimal(tk["volume_24h"]) or Decimal("0")),
                str(tk["token_id"]),
            ),
        )[:top_n]
        losers = sorted(
            eligible,
            key=lambda tk: (
                (to_decimal(tk["percent_change_24h"]) or Decimal("0")),
                -(to_decimal(tk["volume_24h"]) or Decimal("0")),
                str(tk["token_id"]),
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

    async def get_spot_price_if_available(self, symbol: str) -> Decimal | None:
        sym = str(symbol or "").strip().upper()
        if not sym or self.price_service is None:
            return None
        now_dt = datetime.now(timezone.utc)
        hit = _lru_get(self._spot_price_cache, sym)
        if hit is not None and (now_dt - hit[0]).total_seconds() < 60:
            return hit[1]

        try:
            # 1. Zero-latency shared TokenPriceService cache read
            if hasattr(self.price_service, "get_cached_quote"):
                cached_q = self.price_service.get_cached_quote(sym, now_utc=now_dt)
                val = self._extract_spot_quote_decimal(cached_q)
                if val is not None:
                    _lru_set(self._spot_price_cache, sym, (now_dt, val), LRU_SPOT_PRICE_CAP)
                    return val

            # 2. Skip network immediately (0ms) if all active Spot sources are resting
            if hasattr(self.price_service, "source_block_remaining"):
                if all(self.price_service.source_block_remaining(s, now_utc=now_dt) > 0 for s in ALL_PUBLIC_SOURCES):
                    _lru_set(self._spot_price_cache, sym, (now_dt, None), LRU_SPOT_PRICE_CAP)
                    return None

            # 3. Real TokenPriceService bounded refresh (<= 800ms cap)
            if hasattr(self.price_service, "resolve_reward_quote"):
                resolved_q = await asyncio.wait_for(
                    self.price_service.resolve_reward_quote(
                        sym, surface="tools_spot_price", timeout_seconds=SPOT_PRICE_TIMEOUT_SECONDS, now_utc=now_dt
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

    # --- 6. Chart PNG (Off-loop ThreadPoolExecutor + LRU cached per token+interval+last-candle-time) ---
    async def get_chart_png(
        self, token: dict[str, Any], interval: str
    ) -> tuple[bytes | None, list[dict[str, Any]], datetime, bool]:
        iv = VALID_CHART_INTERVALS.get(str(interval or "").strip().lower(), "1h")
        limit = 96 if iv in ("15m", "1h") else 90
        kl_res = await self.get_alpha_klines(token, iv, limit=limit)
        klines = kl_res.data or []
        if not klines:
            return None, [], kl_res.fetched_at, kl_res.stale
        last_ot = int(klines[-1]["open_time_ms"])
        ck = (str(token["token_id"]), iv, last_ot)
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
        }

    async def get_hourly_volume_package(
        self, token: dict[str, Any], *, now_utc: datetime | None = None
    ) -> tuple[bytes | None, dict[str, Any], datetime, bool]:
        kl_res = await self.get_alpha_klines(token, "1h", limit=25, now_utc=now_utc)
        metrics = self.compute_hourly_volume_metrics(token, kl_res.data or [], now_utc=now_utc)
        bars = metrics.get("bars") or []
        if not bars:
            return None, metrics, kl_res.fetched_at, kl_res.stale
        last_ot = int(bars[-1]["open_time_ms"])
        ck = (str(token["token_id"]), last_ot)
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
        """Secret-free source health summary for Admin Panel (Section 10.2)."""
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
            "coingecko_slots": self.cg_pool.health_summary(),
            "optional_providers": {
                "backers": self._backers_provider_configured,
                "unlocks": self._unlocks_provider_configured,
                "upcoming": self._upcoming_provider_configured,
            },
            "upstream_calls": dict(self.upstream_calls),
        }
