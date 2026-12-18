"""Universal Token Registry, Anti-Copycat Identity Merge, Fast World-Scale Search Indexes & Binance Listing Service (v2.1.4)."""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.i18n import normalize_lang, t

logger = logging.getLogger(__name__)

# Snapshot freshness & stale degradation thresholds (Section 5.2 & 7.2)
SPOT_LISTING_STALE_UNKNOWN_HOURS = 48.0
ALPHA_LISTING_STALE_UNKNOWN_HOURS = 24.0
GLOBAL_MOVERS_MIN_MARKET_CAP_USD = Decimal("5000000")   # $5M min market cap for Top/Losers global universe
GLOBAL_MOVERS_MIN_VOLUME_USD = Decimal("100000")      # $100k min 24h volume to filter dust/wash pumps
HYPE_MIN_VOLUME_USD = Decimal("10000")                # $10k min 24h volume floor (locked from v2.1.3)
HYPE_PICKER_FIRST_SCREEN_COUNT = 10
HYPE_FIRST_SCREEN_MAJORS_CAP = 6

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
CANONICAL_MAJORS_CG_IDS: dict[str, frozenset[str]] = {
    "BTC": frozenset({"bitcoin"}),
    "BNB": frozenset({"binancecoin"}),
    "ETH": frozenset({"ethereum"}),
    "SOL": frozenset({"solana"}),
    "XRP": frozenset({"ripple"}),
    "DOGE": frozenset({"dogecoin"}),
    "ADA": frozenset({"cardano"}),
    "TRX": frozenset({"tron"}),
    "LINK": frozenset({"chainlink"}),
    "AVAX": frozenset({"avalanche-2"}),
    "USDT": frozenset({"tether"}),
    "USDC": frozenset({"usd-coin"}),
    "FDUSD": frozenset({"first-digital-usd"}),
    "DAI": frozenset({"dai"}),
}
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

# Canonical chain mapping unifying CoinGecko platform slugs, DexScreener & Binance chainId values
_CANON_CHAIN_MAP: dict[str, tuple[str, str]] = {
    "1": ("1", "Ethereum"),
    "eth": ("1", "Ethereum"),
    "ethereum": ("1", "Ethereum"),
    "56": ("56", "BSC"),
    "bsc": ("56", "BSC"),
    "bnb": ("56", "BSC"),
    "bnb smart chain": ("56", "BSC"),
    "binance-smart-chain": ("56", "BSC"),
    "ct_501": ("ct_501", "Solana"),
    "501": ("ct_501", "Solana"),
    "sol": ("ct_501", "Solana"),
    "solana": ("ct_501", "Solana"),
    "8453": ("8453", "Base"),
    "base": ("8453", "Base"),
    "42161": ("42161", "Arbitrum"),
    "arbitrum": ("42161", "Arbitrum"),
    "arbitrum-one": ("42161", "Arbitrum"),
    "137": ("137", "Polygon"),
    "polygon": ("137", "Polygon"),
    "polygon-pos": ("137", "Polygon"),
    "10": ("10", "Optimism"),
    "optimism": ("10", "Optimism"),
    "optimistic-ethereum": ("10", "Optimism"),
    "43114": ("43114", "Avalanche"),
    "avax": ("43114", "Avalanche"),
    "avalanche": ("43114", "Avalanche"),
    "sui": ("sui", "Sui"),
    "tron": ("tron", "Tron"),
    "trx": ("tron", "Tron"),
}

DEX_SUPPORTED_CHAINS: frozenset[str] = frozenset({"1", "56", "ct_501", "8453", "42161", "137", "10", "43114"})

VENUE_PRIORITY_ORDER: tuple[str, ...] = (
    "binance_spot",
    "binance_alpha",
    "okx",
    "bybit",
    "mexc",
    "gateio",
    "kucoin",
    "bitget",
    "bingx",
    "htx",
    "coinbase",
    "kraken",
    "geckoterminal",
    "dexscreener",
)

VENUE_DISPLAY_LABELS: dict[str, str] = {
    "binance_spot": "Binance Spot",
    "binance_alpha": "Binance Alpha",
    "okx": "OKX Spot",
    "bybit": "Bybit Spot",
    "mexc": "MEXC Spot",
    "gateio": "Gate.io Spot",
    "kucoin": "KuCoin Spot",
    "bitget": "Bitget Spot",
    "bingx": "BingX Spot",
    "htx": "HTX Spot",
    "coinbase": "Coinbase Spot",
    "kraken": "Kraken Spot",
    "geckoterminal": "GeckoTerminal (DEX)",
    "dexscreener": "DexScreener (DEX)",
}


def _to_dec(raw: Any) -> Decimal | None:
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


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_chain_key(raw: str | int | None) -> tuple[str, str]:
    s = str(raw or "").strip().lower()
    if s in _CANON_CHAIN_MAP:
        return _CANON_CHAIN_MAP[s]
    if not s:
        return "", ""
    return s, str(raw).strip()


def normalize_contract_key(chain_canon: str, raw_addr: str | None) -> str:
    addr = str(raw_addr or "").strip()
    if not addr:
        return ""
    if addr.lower().startswith("0x"):
        return addr.lower()
    # Preserve base58/Tron case for display while matching lowercased
    return addr if chain_canon in ("ct_501", "tron") else addr.lower()


def _norm_text_exact(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _sound_normalize_fuzzy(s: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]", "", (s or "").lower())
    if not cleaned:
        return ""
    cleaned = cleaned.replace("ph", "f").replace("c", "k")
    return re.sub(r"(.)\1+", r"\1", cleaned)


def damerau_levenshtein(a: str, b: str) -> int:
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
            best = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and ai == b[j - 2] and a[i - 2] == b[j - 1]:
                best = min(best, d[i - 2][j - 2] + 1)
            d[i][j] = best
    return d[la][lb]


def _common_prefix_len(a: str, b: str) -> int:
    n = min(len(a), len(b))
    for i in range(n):
        if a[i] != b[i]:
            return i
    return n


def normalize_registry_query(raw: str, known_symbols_upper: set[str] | frozenset[str]) -> tuple[str, str, bool]:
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
        or (len(low) >= 24 and " " not in low and collapsed.isalnum())
    )
    return low, collapsed, is_contract


def _sym_1_deletes(sym_clean: str) -> set[str]:
    """Generate SymSpell 1-character delete signatures for O(1) typo candidate generation."""
    if not sym_clean:
        return set()
    out = {sym_clean}
    if len(sym_clean) <= 10:
        for i in range(len(sym_clean)):
            del1 = sym_clean[:i] + sym_clean[i + 1 :]
            if del1:
                out.add(del1)
    return out


# ======================================================================
# Listing Status Service & Shared Formatter (Job 2 + Sections 7 & 8)
# ======================================================================
def format_listing_lines(
    alpha_listed: bool | str | None,
    spot_listed: bool | str | None,
    lang: str,
) -> list[str]:
    """Single canonical formatter for Binance Alpha/Spot listing lines across ALL surfaces.

    Guarantees:
    - Full mark + text together (never a bare coloured dot).
    - Always Alpha line first, Spot line second when both apply.
    - Never prints ⚪ neither unless BOTH sides are confirmed False on fresh evidence.
    """
    norm = normalize_lang(lang)
    a = "unknown" if alpha_listed is None or str(alpha_listed).lower() == "unknown" else bool(alpha_listed)
    s = "unknown" if spot_listed is None or str(spot_listed).lower() == "unknown" else bool(spot_listed)

    if a is True and s is True:
        return [t(norm, "listing_alpha_listed"), t(norm, "listing_spot_listed")]
    if a is True and s is False:
        return [t(norm, "listing_alpha_listed")]
    if a is False and s is True:
        return [t(norm, "listing_spot_listed")]
    if a is False and s is False:
        return [t(norm, "listing_neither")]
    if a == "unknown" and s == "unknown":
        return [t(norm, "listing_both_unknown")]

    lines: list[str] = []
    if a is True:
        lines.append(t(norm, "listing_alpha_listed"))
    elif a == "unknown":
        lines.append(t(norm, "listing_alpha_unknown"))

    if s is True:
        lines.append(t(norm, "listing_spot_listed"))
    elif s == "unknown":
        lines.append(t(norm, "listing_spot_unknown"))
    return lines or [t(norm, "listing_both_unknown")]


def resolve_token_listing_states(
    token: dict[str, Any] | None,
    snapshot: "RegistrySnapshot | None" = None,
    *,
    now_utc: datetime | None = None,
) -> tuple[bool | str, bool | str]:
    """Resolve (alpha_listed, spot_listed) dynamically respecting stale-unknown thresholds."""
    if not token:
        return "unknown", "unknown"
    now_dt = _ensure_utc(now_utc)

    a_val = token.get("alpha_listed")
    s_val = token.get("spot_listed")
    if a_val is None:
        a_val = True if token.get("alpha_id") else ("unknown" if snapshot is None or snapshot.alpha_fetched_at is None else False)
    if s_val is None:
        s_val = True if token.get("spot_base") else ("unknown" if snapshot is None or snapshot.spot_fetched_at is None else False)

    # Degrade known False to unknown if underlying universe snapshot is too old or missing!
    a_dt = token.get("alpha_checked_at") or (snapshot.alpha_fetched_at if snapshot else None)
    s_dt = token.get("spot_checked_at") or (snapshot.spot_fetched_at if snapshot else None)

    if a_val is False:
        if not isinstance(a_dt, datetime) or (now_dt - _ensure_utc(a_dt)).total_seconds() > ALPHA_LISTING_STALE_UNKNOWN_HOURS * 3600:
            a_val = "unknown"
    if s_val is False:
        if not isinstance(s_dt, datetime) or (now_dt - _ensure_utc(s_dt)).total_seconds() > SPOT_LISTING_STALE_UNKNOWN_HOURS * 3600:
            s_val = "unknown"

    a_out: bool | str = "unknown" if str(a_val).lower() == "unknown" else bool(a_val)
    s_out: bool | str = "unknown" if str(s_val).lower() == "unknown" else bool(s_val)
    return a_out, s_out


def format_token_listing_block(
    token: dict[str, Any] | None,
    lang: str,
    *,
    snapshot: "RegistrySnapshot | None" = None,
    now_utc: datetime | None = None,
) -> str:
    a, s = resolve_token_listing_states(token, snapshot=snapshot, now_utc=now_utc)
    return "\n".join(format_listing_lines(a, s, lang))


def _canonical_major_match(
    sym_u: str,
    *,
    cg_id: str | None = None,
    name: str | None = None,
    alpha_present: bool = False,
) -> bool:
    """Return True iff this entry is genuinely the canonical large-cap major for sym_u (never a copycat)."""
    if sym_u not in CANONICAL_MAJORS_CG_IDS:
        return False
    expected_ids = CANONICAL_MAJORS_CG_IDS[sym_u]
    cg_l = (cg_id or "").strip().lower()
    if cg_l:
        return cg_l in expected_ids
    name_norm = _norm_text_exact(name)
    canon_name_norm = _norm_text_exact(HYPE_MAJOR_NAME_BY_SYM.get(sym_u, sym_u))
    if name_norm == canon_name_norm:
        return True
    if sym_u == "BNB" and name_norm in ("bnb", "binancecoin", "buildnbuild"):
        return True
    return bool(alpha_present and name_norm == canon_name_norm)


def _derive_token_venues(
    entry: dict[str, Any],
    venue_symbols: dict[str, frozenset[str]],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Compute (price_venues, candle_venues, volume_venues, trade_venues) in priority order."""
    sym_u = str(entry.get("symbol") or "").strip().upper()
    alpha_id = entry.get("alpha_id")
    spot_base = entry.get("spot_base")
    spot_listed = entry.get("spot_listed")
    alpha_listed = entry.get("alpha_listed")
    contracts = entry.get("contracts") or {}
    is_copycat = bool(entry.get("is_copycat"))
    is_ambiguous = bool(entry.get("is_ambiguous_symbol"))

    p_v: list[str] = []
    c_v: list[str] = []
    v_v: list[str] = []
    t_v: list[str] = []

    if spot_listed is True and spot_base and not is_copycat:
        for arr in (p_v, c_v, v_v, t_v):
            arr.append("binance_spot")

    if alpha_listed is True and alpha_id:
        for arr in (p_v, c_v, v_v, t_v):
            arr.append("binance_alpha")

    # Verified CEXes: attach directly when symbol corroborated (not an unverified copycat/ambiguous clash)
    allow_cex_by_symbol = bool(sym_u) and not is_copycat
    if allow_cex_by_symbol and not is_ambiguous:
        for cex in ("okx", "bybit", "mexc", "gateio", "kucoin", "bitget", "bingx", "htx", "coinbase", "kraken"):
            vset = venue_symbols.get(cex)
            # If venue symbol universe is loaded, only attach if symbol exists there;
            # if not loaded yet for price fallback, price_service can still probe!
            listed_there = (sym_u in vset) if vset else False
            if listed_there:
                p_v.append(cex)
                if cex != "kraken":
                    c_v.append(cex)
                    v_v.append(cex)
                    t_v.append(cex)
    elif allow_cex_by_symbol and is_ambiguous:
        # Still record cross-check-guarded CEX fallback hint ONLY if market_data/price exists as ref
        for cex in ("okx", "bybit", "mexc", "gateio", "kucoin", "bitget", "bingx", "htx"):
            vset = venue_symbols.get(cex)
            if vset and sym_u in vset:
                p_v.append(cex)
                c_v.append(cex)
                v_v.append(cex)
                t_v.append(cex)

    has_supported_dex_chain = any(ch in DEX_SUPPORTED_CHAINS for ch in contracts.keys()) or bool(entry.get("dex_pool_address"))
    if has_supported_dex_chain:
        p_v.extend(["dexscreener", "geckoterminal"])
        c_v.append("geckoterminal")
        v_v.append("geckoterminal")
        t_v.append("geckoterminal")

    def _dedup(xs: list[str]) -> tuple[str, ...]:
        seen: set[str] = set()
        out: list[str] = []
        for x in xs:
            if x not in seen:
                seen.add(x)
                out.append(x)
        return tuple(out)

    return _dedup(p_v), _dedup(c_v), _dedup(v_v), _dedup(t_v)


@dataclass(frozen=True)
class RegistrySearchOutcome:
    kind: str  # exact_list | suggestions | no_match
    matches: tuple[dict[str, Any], ...] = ()
    suggestions: tuple[dict[str, Any], ...] = ()
    defaults: tuple[dict[str, Any], ...] = ()
    is_contract_query: bool = False
    fetched_at: datetime | None = None
    stale: bool = False


@dataclass(frozen=True)
class RegistrySnapshot:
    """Immutable universal L1 token snapshot spanning world CoinGecko + Alpha + Spot + CEX + cached DEX."""

    built_at: datetime
    alpha_fetched_at: datetime | None
    spot_fetched_at: datetime | None
    cg_list_fetched_at: datetime | None
    cg_markets_fetched_at: datetime | None
    spot_bases: frozenset[str]
    venue_symbols: dict[str, frozenset[str]]
    entries: tuple[dict[str, Any], ...]
    by_registry_id: dict[str, dict[str, Any]]
    by_token_id: dict[str, dict[str, Any]]
    by_alpha_id: dict[str, dict[str, Any]]
    by_coingecko_id: dict[str, dict[str, Any]]
    by_spot_base: dict[str, dict[str, Any]]
    by_contract_lower: dict[str, tuple[dict[str, Any], ...]]
    by_symbol_exact: dict[str, tuple[dict[str, Any], ...]]
    by_name_exact: dict[str, tuple[dict[str, Any], ...]]
    sym_prefix_3: dict[str, tuple[dict[str, Any], ...]]
    fuzzy_top: tuple[int, ...]
    fuzzy_sym_1del: dict[str, tuple[int, ...]]
    fuzzy_name_sound_bucket: dict[str, tuple[int, ...]]
    fuzzy_entries: tuple[tuple[str, str, str, str, str, str, int, int, dict[str, Any]], ...]
    known_symbols_upper: frozenset[str]
    hype_universal_defaults: tuple[dict[str, Any], ...]
    global_gainers: tuple[dict[str, Any], ...]
    global_losers: tuple[dict[str, Any], ...]

    @classmethod
    def build(
        cls,
        *,
        alpha_rows: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
        alpha_fetched_at: datetime | None = None,
        cg_coin_list: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
        cg_list_fetched_at: datetime | None = None,
        cg_markets: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
        cg_markets_fetched_at: datetime | None = None,
        spot_bases: set[str] | frozenset[str] = frozenset(),
        spot_fetched_at: datetime | None = None,
        venue_symbols: dict[str, set[str] | frozenset[str]] | None = None,
        dex_tokens: dict[str, dict[str, Any]] | None = None,
        now_utc: datetime | None = None,
        yield_gil_every: int = 80,
    ) -> "RegistrySnapshot":
        now_dt = _ensure_utc(now_utc)
        off_main_thread = threading.current_thread() is not threading.main_thread()
        gil_stride = max(0, int(yield_gil_every)) if off_main_thread else 0

        def _maybe_yield_gil(counter: int, *, dense: bool = False) -> None:
            stride = max(20, gil_stride // 4) if (dense and gil_stride) else gil_stride
            if stride and counter > 0 and (counter % stride) == 0:
                time.sleep(0.010 if dense else 0.008)
        alpha_fresh = (
            isinstance(alpha_fetched_at, datetime)
            and (now_dt - _ensure_utc(alpha_fetched_at)).total_seconds() <= ALPHA_LISTING_STALE_UNKNOWN_HOURS * 3600
        )
        spot_fresh = (
            isinstance(spot_fetched_at, datetime)
            and bool(spot_bases)
            and (now_dt - _ensure_utc(spot_fetched_at)).total_seconds() <= SPOT_LISTING_STALE_UNKNOWN_HOURS * 3600
        )
        spot_set = frozenset(str(s).strip().upper() for s in (spot_bases or ()) if str(s).strip())
        v_map: dict[str, frozenset[str]] = {
            str(k): frozenset(str(x).strip().upper() for x in v if str(x).strip())
            for k, v in (venue_symbols or {}).items()
        }

        markets_by_cg_id: dict[str, dict[str, Any]] = {}
        for m_i, m in enumerate(cg_markets or ()):
            if isinstance(m, dict) and m.get("id"):
                markets_by_cg_id[str(m["id"]).strip().lower()] = m
            _maybe_yield_gil(m_i)

        # Step 1: Seed base entries from CoinGecko worldwide list (+ any market rows absent from coin list)
        cg_entries_by_id: dict[str, dict[str, Any]] = {}
        cg_by_chain_contract: dict[tuple[str, str], list[str]] = {}
        cg_by_sym_upper: dict[str, list[str]] = {}

        def _register_cg_entry(raw_cg: dict[str, Any], m_row: dict[str, Any] | None = None) -> None:
            cid = str(raw_cg.get("id") or "").strip().lower()
            sym_u = str(raw_cg.get("symbol") or "").strip().upper()
            name_s = str(raw_cg.get("name") or sym_u).strip()
            if not cid or not sym_u:
                return
            contracts: dict[str, str] = {}
            chain_names: dict[str, str] = {}
            plats = raw_cg.get("platforms")
            primary_chain_id = ""
            primary_chain_name = ""
            primary_contract = ""
            if isinstance(plats, dict):
                for raw_ch, raw_ca in plats.items():
                    ca_str = str(raw_ca or "").strip()
                    if not ca_str:
                        continue
                    ch_canon, ch_disp = normalize_chain_key(raw_ch)
                    if not ch_canon:
                        continue
                    contracts[ch_canon] = ca_str
                    chain_names[ch_canon] = ch_disp
                    if not primary_contract:
                        primary_chain_id = ch_canon
                        primary_chain_name = ch_disp
                        primary_contract = ca_str

            m = m_row or markets_by_cg_id.get(cid)
            m_price = _to_dec(m.get("current_price")) if m else None
            m_mcap = _to_dec(m.get("market_cap")) if m else None
            m_vol = _to_dec(m.get("total_volume")) if m else None
            m_pct = _to_dec(m.get("price_change_percentage_24h")) if m else None
            m_rank = int(m["market_cap_rank"]) if (m and m.get("market_cap_rank")) else None

            reg_id = f"cg:{cid}"
            entry = {
                "registry_id": reg_id,
                "token_id": reg_id,
                "coingecko_id": cid,
                "alpha_id": None,
                "spot_base": None,
                "symbol": sym_u,
                "name": name_s,
                "chain_id": primary_chain_id or None,
                "chain_name": primary_chain_name or None,
                "contract_address": primary_contract or None,
                "contracts": contracts,
                "chain_names": chain_names,
                "decimals": None,
                "price": m_price,
                "percent_change_24h": m_pct,
                "volume_24h": m_vol,
                "market_cap": m_mcap,
                "market_cap_rank": m_rank,
                "fdv": None,
                "liquidity": None,
                "circulating_supply": _to_dec(m.get("circulating_supply")) if m else None,
                "total_supply": _to_dec(m.get("total_supply")) if m else None,
                "offline": False,
                "offsell": False,
                "alpha_listed": False if alpha_fresh else "unknown",
                "spot_listed": "unknown",
                "alpha_checked_at": alpha_fetched_at,
                "spot_checked_at": spot_fetched_at,
                "is_copycat": False,
                "is_ambiguous_symbol": False,
                "legacy_token_id": None,
                "source": "coingecko",
            }
            cg_entries_by_id[cid] = entry
            cg_by_sym_upper.setdefault(sym_u, []).append(cid)
            for ch_c, ca_v in contracts.items():
                cg_by_chain_contract.setdefault((ch_c, ca_v.lower()), []).append(cid)

        for cg_i, cg in enumerate(cg_coin_list or ()):
            if isinstance(cg, dict):
                _register_cg_entry(cg)
            _maybe_yield_gil(cg_i)
        for m_reg_i, (cid, m_row) in enumerate(markets_by_cg_id.items()):
            if cid not in cg_entries_by_id:
                _register_cg_entry(m_row, m_row=m_row)
            _maybe_yield_gil(m_reg_i)

        # Step 2: Merge Binance Alpha tokens into CoinGecko by exact (chain, contract) or unambiguous (sym, name)
        alpha_sym_counts: dict[str, int] = {}
        valid_alpha: list[dict[str, Any]] = []
        for tk_i, tk in enumerate(alpha_rows or ()):
            _maybe_yield_gil(tk_i)
            if not isinstance(tk, dict):
                continue
            sym_u = str(tk.get("symbol") or "").strip().upper()
            if not sym_u:
                continue
            valid_alpha.append(tk)
            alpha_sym_counts[sym_u] = alpha_sym_counts.get(sym_u, 0) + 1

        standalone_entries: list[dict[str, Any]] = []
        merged_alpha_tids: set[str] = set()
        for va_i, tk in enumerate(valid_alpha):
            _maybe_yield_gil(va_i)
            tid = str(tk.get("token_id") or tk.get("tokenId") or "").strip()
            aid = str(tk.get("alpha_id") or tk.get("alphaId") or "").strip() or None
            sym_u = str(tk.get("symbol") or "").strip().upper()
            name_s = str(tk.get("name") or sym_u).strip()
            ch_canon, ch_disp = normalize_chain_key(tk.get("chain_id") or tk.get("chainId") or tk.get("chain_name") or tk.get("chainName"))
            ca_raw = str(tk.get("contract_address") or tk.get("contractAddress") or "").strip()
            target_cid: str | None = None

            # (a) Strongest match: contract + chain
            if ch_canon and ca_raw:
                cands = cg_by_chain_contract.get((ch_canon, ca_raw.lower()))
                if cands and len(cands) == 1:
                    target_cid = cands[0]

            # (b) Fallback: exact symbol+name ONLY when unambiguous in BOTH Alpha and CoinGecko
            if target_cid is None and alpha_sym_counts.get(sym_u, 0) == 1:
                cg_cands = cg_by_sym_upper.get(sym_u) or []
                if len(cg_cands) == 1:
                    cand_entry = cg_entries_by_id[cg_cands[0]]
                    if _norm_text_exact(cand_entry["name"]) == _norm_text_exact(name_s):
                        # Never merge an unverified ERC20 contract onto BTC/SOL etc. if contract mismatches CG contract
                        cg_ca = (cand_entry.get("contracts") or {}).get(ch_canon, "").lower()
                        if not cg_ca or not ca_raw or cg_ca == ca_raw.lower():
                            target_cid = cg_cands[0]

            is_dead = bool(tk.get("offline") or tk.get("offsell"))
            if target_cid is not None:
                e = cg_entries_by_id[target_cid]
                if aid and not is_dead:
                    e["alpha_id"] = aid
                    e["alpha_listed"] = True
                elif aid and not e.get("alpha_id"):
                    e["alpha_id"] = aid
                    e["alpha_listed"] = True
                e["legacy_token_id"] = tid or e.get("legacy_token_id")
                e["token_id"] = tid or e["token_id"]
                if ch_canon and ca_raw:
                    e["contracts"].setdefault(ch_canon, ca_raw)
                    e["chain_names"].setdefault(ch_canon, ch_disp)
                    if not e.get("contract_address"):
                        e["chain_id"] = ch_canon
                        e["chain_name"] = ch_disp or tk.get("chain_name")
                        e["contract_address"] = ca_raw
                # Live Alpha pricing/vol overwrites static CG where present
                for fld in ("price", "percent_change_24h", "volume_24h", "market_cap", "fdv", "liquidity", "decimals", "holders", "price_high_24h", "price_low_24h", "listing_time", "online_tge", "online_airdrop", "total_supply", "circulating_supply", "icon_url", "mul_point", "denomination"):
                    if tk.get(fld) is not None:
                        e[fld] = tk[fld]
                e["offline"] = bool(tk.get("offline", False))
                e["offsell"] = bool(tk.get("offsell", False))
                if aid:
                    merged_alpha_tids.add(tid)
            else:
                clone = dict(tk)
                reg_id = tid if tid else (f"alpha:{aid}" if aid else f"alpha:{sym_u}:{ch_canon or 'unk'}")
                clone["registry_id"] = reg_id
                clone["legacy_token_id"] = tid or reg_id
                clone["token_id"] = tid or reg_id
                clone["coingecko_id"] = None
                clone["contracts"] = {ch_canon: ca_raw} if (ch_canon and ca_raw) else {}
                clone["chain_names"] = {ch_canon: ch_disp} if (ch_canon and ch_disp) else {}
                clone["alpha_listed"] = True if aid else ("unknown" if not alpha_fresh else False)
                clone["spot_listed"] = "unknown"
                clone["alpha_checked_at"] = alpha_fetched_at
                clone["spot_checked_at"] = spot_fetched_at
                clone["is_copycat"] = False
                clone["is_ambiguous_symbol"] = False
                clone["source"] = "binance_alpha"
                standalone_entries.append(clone)

        all_entries: list[dict[str, Any]] = list(cg_entries_by_id.values()) + standalone_entries

        # Merge cached/on-demand DEX tokens unless contract already exists
        existing_contracts = {
            (ch, ca.lower())
            for e in all_entries
            for ch, ca in (e.get("contracts") or {}).items()
            if ca
        }
        for d_i, d_row in enumerate((dex_tokens or {}).values()):
            _maybe_yield_gil(d_i)
            if not isinstance(d_row, dict):
                continue
            ch_c, ch_d = normalize_chain_key(d_row.get("chain_id") or d_row.get("chain_name"))
            ca_r = str(d_row.get("contract_address") or "").strip()
            if ch_c and ca_r and (ch_c, ca_r.lower()) in existing_contracts:
                continue
            d_clone = dict(d_row)
            d_clone.setdefault("alpha_listed", False if alpha_fresh else "unknown")
            d_clone.setdefault("spot_listed", False if spot_fresh else "unknown")
            d_clone["alpha_checked_at"] = alpha_fetched_at
            d_clone["spot_checked_at"] = spot_fetched_at
            all_entries.append(d_clone)

        # Ensure canonical fixed majors exist when Spot universe covers them (even on empty CG fixture)
        syms_present: dict[str, list[dict[str, Any]]] = {}
        for sp_i, e in enumerate(all_entries):
            _maybe_yield_gil(sp_i)
            s_u = str(e.get("symbol") or "").strip().upper()
            if s_u:
                syms_present.setdefault(s_u, []).append(e)

        for m_sym, m_name in HYPE_MAJORS:
            cands = syms_present.get(m_sym) or []
            has_canon = any(
                _canonical_major_match(m_sym, cg_id=e.get("coingecko_id"), name=e.get("name"), alpha_present=bool(e.get("alpha_id")))
                for e in cands
            )
            if not has_canon:
                spot_listed_val: bool | str = (
                    True if (spot_fresh and m_sym in spot_set) else ("unknown" if not spot_fresh else False)
                )
                syn = {
                    "registry_id": f"spot:{m_sym}",
                    "token_id": f"spot:{m_sym}",
                    "coingecko_id": next(iter(CANONICAL_MAJORS_CG_IDS.get(m_sym, ())), None),
                    "alpha_id": None,
                    "spot_base": m_sym if spot_listed_val is True else None,
                    "symbol": m_sym,
                    "name": m_name,
                    "chain_id": None,
                    "chain_name": "Spot" if spot_listed_val is True else None,
                    "contract_address": None,
                    "contracts": {},
                    "chain_names": {},
                    "price": None,
                    "percent_change_24h": None,
                    "volume_24h": None,
                    "market_cap": None,
                    "market_cap_rank": None,
                    "offline": False,
                    "offsell": False,
                    "alpha_listed": False if alpha_fresh else "unknown",
                    "spot_listed": spot_listed_val,
                    "alpha_checked_at": alpha_fetched_at,
                    "spot_checked_at": spot_fetched_at,
                    "is_spot_only": True,
                    "is_copycat": False,
                    "is_ambiguous_symbol": False,
                    "source": "binance_spot",
                }
                all_entries.append(syn)
                syms_present.setdefault(m_sym, []).append(syn)

        # Also materialize Spot-listed non-major tokens not in CG or Alpha so every Spot asset is searchable!
        if spot_fresh:
            for sb_i, base_u in enumerate(sorted(spot_set)):
                _maybe_yield_gil(sb_i)
                if base_u not in syms_present:
                    syn = {
                        "registry_id": f"spot:{base_u}",
                        "token_id": f"spot:{base_u}",
                        "coingecko_id": None,
                        "alpha_id": None,
                        "spot_base": base_u,
                        "symbol": base_u,
                        "name": base_u,
                        "chain_id": None,
                        "chain_name": "Spot",
                        "contract_address": None,
                        "contracts": {},
                        "chain_names": {},
                        "price": None,
                        "percent_change_24h": None,
                        "volume_24h": None,
                        "market_cap": None,
                        "market_cap_rank": None,
                        "offline": False,
                        "offsell": False,
                        "alpha_listed": False if alpha_fresh else "unknown",
                        "spot_listed": True,
                        "alpha_checked_at": alpha_fetched_at,
                        "spot_checked_at": spot_fetched_at,
                        "is_spot_only": True,
                        "is_copycat": False,
                        "is_ambiguous_symbol": False,
                        "source": "binance_spot",
                    }
                    all_entries.append(syn)
                    syms_present.setdefault(base_u, []).append(syn)

        # Step 3: Assign Spot listing status & Anti-copycat / Ambiguous guards (Section 5.3 + 7.4)
        for sym_i, (sym_u, grp) in enumerate(syms_present.items()):
            _maybe_yield_gil(sym_i)
            grp_len = len(grp)
            is_major_sym = sym_u in CANONICAL_MAJORS_CG_IDS
            for e in grp:
                if is_major_sym:
                    canon = _canonical_major_match(
                        sym_u,
                        cg_id=e.get("coingecko_id"),
                        name=e.get("name"),
                        alpha_present=bool(e.get("alpha_id")),
                    )
                    if not canon and grp_len > 1:
                        # Copycat / impostor sharing a canonical major symbol (BTC/BNB/ETH/etc.)
                        e["is_copycat"] = True
                        e["spot_base"] = None
                        e["spot_listed"] = False if spot_fresh else "unknown"
                        continue
                    if canon:
                        if spot_fresh:
                            e["spot_listed"] = sym_u in spot_set
                            e["spot_base"] = sym_u if e["spot_listed"] else None
                        elif not e.get("spot_base"):
                            e["spot_listed"] = "unknown"
                        continue

                # Non-major token resolution
                e["is_ambiguous_symbol"] = grp_len > 1
                if not spot_fresh:
                    e["spot_listed"] = "unknown"
                elif sym_u not in spot_set:
                    e["spot_listed"] = False
                    e["spot_base"] = None
                else:
                    # Listed on Binance Spot! Only claim ownership when unambiguous (or canonical corroborated name)
                    if grp_len == 1:
                        e["spot_listed"] = True
                        e["spot_base"] = sym_u
                    else:
                        # Multiple tokens share sym_u and sym_u in spot_set -> asymmetric safety:
                        # corroborated exact (name==sym or Binance mcap rank) vs symbol-only ambiguity -> unknown!
                        e["spot_base"] = None
                        e["spot_listed"] = "unknown"

        # Step 4: Attach venue routing capabilities & build fast O(1) lookup & search indexes
        by_reg: dict[str, dict[str, Any]] = {}
        by_tid: dict[str, dict[str, Any]] = {}
        by_aid: dict[str, dict[str, Any]] = {}
        by_cg: dict[str, dict[str, Any]] = {}
        by_spot: dict[str, dict[str, Any]] = {}
        by_contract: dict[str, list[dict[str, Any]]] = {}
        by_sym: dict[str, list[dict[str, Any]]] = {}
        by_name: dict[str, list[dict[str, Any]]] = {}
        pref3: dict[str, list[dict[str, Any]]] = {}
        known_syms: set[str] = {s for s, _ in HYPE_MAJORS}

        alpha_live_cands: list[tuple[Decimal, Decimal, str, str, dict[str, Any]]] = []
        global_mover_cands: list[tuple[Decimal, Decimal, str, dict[str, Any]]] = []
        fuzzy_entries_list: list[tuple[str, str, str, str, str, str, int, int, dict[str, Any]]] = []
        sym_1del_buckets: dict[str, list[int]] = {}
        name_sound_buckets: dict[str, list[int]] = {}
        top_fuzzy_indices: list[int] = []

        # Pre-sort entries cleanly so indexes and disambiguation show highest-authority/volume tokens first
        def _entry_sort_key(item: dict[str, Any]) -> tuple[int, Decimal, Decimal, int, str, str]:
            is_dead = 1 if (item.get("offline") or item.get("offsell")) else 0
            canon_pri = 0 if (item.get("spot_listed") is True and str(item.get("symbol") or "").upper() in HYPE_MAJOR_NAME_BY_SYM and not item.get("is_copycat")) else 1
            vol = _to_dec(item.get("volume_24h")) or Decimal("0")
            mcap = _to_dec(item.get("market_cap")) or Decimal("0")
            rk = int(item["market_cap_rank"]) if item.get("market_cap_rank") else 999999
            return (is_dead, -mcap, -vol, canon_pri * 1000000 + rk, str(item.get("symbol") or "").upper(), str(item.get("registry_id") or ""))

        sort_decorated: list[tuple[tuple[int, Decimal, Decimal, int, str, str], int, dict[str, Any]]] = []
        for s_idx, s_item in enumerate(all_entries):
            _maybe_yield_gil(s_idx, dense=True)
            sort_decorated.append((_entry_sort_key(s_item), s_idx, s_item))
        sort_decorated.sort(key=lambda row: (row[0], row[1]))
        all_entries = [row[2] for row in sort_decorated]

        for idx, e in enumerate(all_entries):
            _maybe_yield_gil(idx, dense=True)
            pv, cv, vv, tv = _derive_token_venues(e, v_map)
            e["price_venues"] = pv
            e["candle_venues"] = cv
            e["volume_venues"] = vv
            e["trade_venues"] = tv

            reg_id = str(e["registry_id"])
            tid = str(e.get("token_id") or reg_id)
            by_reg[reg_id] = e
            by_tid[tid] = e
            by_tid.setdefault(reg_id, e)
            if e.get("legacy_token_id"):
                by_tid[str(e["legacy_token_id"])] = e
            if e.get("alpha_id"):
                by_aid[str(e["alpha_id"]).strip().lower()] = e
            if e.get("coingecko_id") and not e.get("is_copycat"):
                by_cg[str(e["coingecko_id"]).strip().lower()] = e
            if e.get("spot_base"):
                sb_u = str(e["spot_base"]).strip().upper()
                by_spot[sb_u] = e
                by_tid.setdefault(f"spot:{sb_u}", e)

            for ch_c, ca_v in (e.get("contracts") or {}).items():
                if ca_v:
                    by_contract.setdefault(ca_v.lower(), []).append(e)

            sym_u = str(e.get("symbol") or "").strip().upper()
            sym_l = sym_u.lower()
            name_l = str(e.get("name") or "").strip().lower()
            if sym_u:
                known_syms.add(sym_u)
                by_sym.setdefault(sym_l, []).append(e)
                s_clean = re.sub(r"[^a-z0-9]", "", sym_l)
                for plen in (1, 2, 3):
                    if len(s_clean) >= plen:
                        pref3.setdefault(s_clean[:plen], []).append(e)
            else:
                s_clean = ""

            if name_l:
                by_name.setdefault(name_l, []).append(e)
            n_clean = re.sub(r"[^a-z0-9]", "", name_l)
            is_dead_int = 1 if (e.get("offline") or e.get("offsell")) else 0

            # Ranking hint for hype/fuzzy tie-break
            vol_d = _to_dec(e.get("volume_24h")) or Decimal("0")
            mcap_d = _to_dec(e.get("market_cap")) or Decimal("0")
            price_d = _to_dec(e.get("price"))
            pct_d = _to_dec(e.get("percent_change_24h"))
            h_rank = int(e["market_cap_rank"]) if e.get("market_cap_rank") else (10000 + idx)
            if e.get("spot_listed") is True and sym_u in HYPE_MAJOR_NAME_BY_SYM and not e.get("is_copycat"):
                h_rank = -50 + next((mi for mi, (ms, _) in enumerate(HYPE_MAJORS) if ms == sym_u), 20)

            s_sound = _sound_normalize_fuzzy(sym_l)
            n_sound = _sound_normalize_fuzzy(name_l)
            fuzzy_entries_list.append((sym_l, s_clean, s_sound, name_l, n_clean, n_sound, is_dead_int, h_rank, e))
            for dsig in _sym_1_deletes(s_clean):
                sym_1del_buckets.setdefault(dsig, []).append(idx)
            if n_sound:
                name_sound_buckets.setdefault(n_sound[:2], []).append(idx)
            if idx < 1200 or e.get("alpha_id") or (e.get("spot_listed") is True):
                top_fuzzy_indices.append(idx)

            if not is_dead_int and price_d is not None and price_d > 0:
                if vol_d >= HYPE_MIN_VOLUME_USD and sym_u not in HYPE_MAJOR_NAME_BY_SYM:
                    alpha_live_cands.append((vol_d, mcap_d, sym_u, reg_id, e))
                # Global Top/Losers eligibility: mcap >= $5M OR Alpha/Spot verified volume >= $100k
                has_global_floor = (
                    vol_d >= GLOBAL_MOVERS_MIN_VOLUME_USD
                    and (mcap_d >= GLOBAL_MOVERS_MIN_MARKET_CAP_USD or bool(e.get("alpha_id")) or e.get("spot_listed") is True)
                )
                if has_global_floor and pct_d is not None:
                    global_mover_cands.append((pct_d, vol_d, reg_id, e))

        # Assemble Universal Hype Defaults (BTC..DOGE majors first, then liquid movers, then remaining majors ADA..AVAX)
        alpha_live_cands.sort(key=lambda item: (-item[0], -item[1], item[2], item[3]))
        majors_resolved: list[dict[str, Any]] = []
        major_reg_ids: set[str] = set()
        for m_sym, _ in HYPE_MAJORS:
            m_entry = by_spot.get(m_sym) or next(
                (x for x in by_sym.get(m_sym.lower(), []) if _canonical_major_match(m_sym, cg_id=x.get("coingecko_id"), name=x.get("name"), alpha_present=bool(x.get("alpha_id")))),
                None,
            )
            if m_entry is not None and m_entry["registry_id"] not in major_reg_ids:
                majors_resolved.append(m_entry)
                major_reg_ids.add(str(m_entry["registry_id"]))

        movers = [item[4] for item in alpha_live_cands if str(item[4]["registry_id"]) not in major_reg_ids]
        head_majors = majors_resolved[:HYPE_FIRST_SCREEN_MAJORS_CAP]
        tail_majors = majors_resolved[HYPE_FIRST_SCREEN_MAJORS_CAP:]
        need_head = max(0, HYPE_PICKER_FIRST_SCREEN_COUNT - len(head_majors))
        hype_list = tuple((head_majors + movers[:need_head] + tail_majors + movers[need_head:])[:150])

        gainers = tuple(x[3] for x in sorted(global_mover_cands, key=lambda item: (-item[0], -item[1], item[2]))[:50])
        losers = tuple(x[3] for x in sorted(global_mover_cands, key=lambda item: (item[0], -item[1], item[2]))[:50])

        def _freeze_bucket_map(src: dict[str, list[Any]]) -> dict[str, tuple[Any, ...]]:
            out: dict[str, tuple[Any, ...]] = {}
            for bi, (bk, bv) in enumerate(src.items()):
                _maybe_yield_gil(bi)
                out[bk] = tuple(bv)
            return out

        return cls(
            built_at=now_dt,
            alpha_fetched_at=alpha_fetched_at,
            spot_fetched_at=spot_fetched_at,
            cg_list_fetched_at=cg_list_fetched_at,
            cg_markets_fetched_at=cg_markets_fetched_at,
            spot_bases=spot_set,
            venue_symbols=v_map,
            entries=tuple(all_entries),
            by_registry_id=by_reg,
            by_token_id=by_tid,
            by_alpha_id=by_aid,
            by_coingecko_id=by_cg,
            by_spot_base=by_spot,
            by_contract_lower=_freeze_bucket_map(by_contract),
            by_symbol_exact=_freeze_bucket_map(by_sym),
            by_name_exact=_freeze_bucket_map(by_name),
            sym_prefix_3=_freeze_bucket_map(pref3),
            fuzzy_top=tuple(top_fuzzy_indices),
            fuzzy_sym_1del=_freeze_bucket_map(sym_1del_buckets),
            fuzzy_name_sound_bucket=_freeze_bucket_map(name_sound_buckets),
            fuzzy_entries=tuple(fuzzy_entries_list),
            known_symbols_upper=frozenset(known_syms),
            hype_universal_defaults=hype_list,
            global_gainers=gainers,
            global_losers=losers,
        )

    def lookup(self, ident: str | None) -> dict[str, Any] | None:
        raw = str(ident or "").strip()
        if not raw:
            return None
        if raw in self.by_registry_id:
            return self.by_registry_id[raw]
        if raw in self.by_token_id:
            return self.by_token_id[raw]
        low = raw.lower()
        if low.startswith("cg:") and low[3:] in self.by_coingecko_id:
            return self.by_coingecko_id[low[3:]]
        if low in self.by_coingecko_id:
            return self.by_coingecko_id[low]
        if low in self.by_alpha_id:
            return self.by_alpha_id[low]
        up = raw.upper()
        if up.startswith("SPOT:") and up[5:] in self.by_spot_base:
            return self.by_spot_base[up[5:]]
        if low in self.by_contract_lower:
            cands = self.by_contract_lower[low]
            return cands[0] if len(cands) == 1 else cands[0]
        return None

    def search(
        self,
        raw_query: str,
        *,
        limit: int = 10,
        page_defaults: tuple[dict[str, Any], ...] | None = None,
        stale: bool = False,
    ) -> RegistrySearchOutcome:
        """Indexed O(1)/bucket search + deterministic stdlib typo fallback across 20k+ tokens."""
        q, _q_disp, is_contract = normalize_registry_query(raw_query, self.known_symbols_upper)
        defaults = page_defaults if page_defaults is not None else self.hype_universal_defaults[:HYPE_PICKER_FIRST_SCREEN_COUNT]
        if not q:
            return RegistrySearchOutcome(kind="no_match", defaults=defaults, fetched_at=self.built_at, stale=stale)

        scored: list[tuple[int, int, Decimal, int, str, str, dict[str, Any]]] = []
        seen_rids: set[str] = set()

        def _consider(rank: int, e: dict[str, Any]) -> None:
            rid = str(e.get("registry_id") or "")
            if rid in seen_rids:
                return
            seen_rids.add(rid)
            is_dead = 1 if (e.get("offline") or e.get("offsell")) else 0
            vol = _to_dec(e.get("volume_24h")) or Decimal("0")
            mcap = _to_dec(e.get("market_cap")) or Decimal("0")
            score_amt = mcap if mcap > 0 else vol
            m_rank = int(e["market_cap_rank"]) if e.get("market_cap_rank") else 999999
            if e.get("spot_listed") is True and not e.get("is_copycat"):
                m_rank = min(m_rank, 100)
            scored.append((is_dead, rank, -score_amt, m_rank, str(e.get("symbol") or "").upper(), rid, e))

        # 1. Direct registry/token/cg/alpha id or exact contract match
        if (direct := self.lookup(q)) is not None:
            _consider(0, direct)
        if q in self.by_contract_lower:
            for e in self.by_contract_lower[q]:
                _consider(0, e)
        if q in self.by_coingecko_id:
            _consider(1, self.by_coingecko_id[q])
        if q in self.by_alpha_id:
            _consider(1, self.by_alpha_id[q])

        if is_contract and len(q) >= 8 and not scored:
            for ca_k, grp in self.by_contract_lower.items():
                if ca_k.startswith(q):
                    for e in grp:
                        _consider(1, e)

        # 2. Exact symbol & exact name (incl. major aliases like Bitcoin->BTC, Ethereum->ETH)
        alias_sym = HYPE_MAJOR_ALIASES.get(q)
        if alias_sym and alias_sym.lower() in self.by_symbol_exact:
            for e in self.by_symbol_exact[alias_sym.lower()]:
                if _canonical_major_match(alias_sym, cg_id=e.get("coingecko_id"), name=e.get("name"), alpha_present=bool(e.get("alpha_id"))):
                    r = 2 if q == alias_sym.lower() else 3
                    _consider(r, e)
        if q in self.by_symbol_exact:
            for e in self.by_symbol_exact[q]:
                _consider(2, e)
        if q in self.by_name_exact:
            for e in self.by_name_exact[q]:
                _consider(3, e)

        # 3. Symbol prefix using O(1) prefix buckets
        q_clean = re.sub(r"[^a-z0-9]", "", q)
        if not is_contract and q_clean:
            plen = min(3, len(q_clean))
            for e in self.sym_prefix_3.get(q_clean[:plen], ()):
                sym_l = str(e.get("symbol") or "").lower()
                if sym_l.startswith(q) or _norm_text_exact(sym_l).startswith(q_clean):
                    _consider(4, e)

        # 4. Name prefix / substring across pre-indexed name/top pool ONLY if not yet full
        if not is_contract and len(q) >= 2:
            # Scan curated top + sound bucket + full entries when short query hits name prefix/substr
            # Bounded micro-scan over name_l using fast str.startswith / in (tuple iteration ~1ms even at 20k!)
            for sym_l, _sc, _ss, name_l, _nc, _ns, _dead, _hrk, e in self.fuzzy_entries:
                if name_l.startswith(q):
                    _consider(5, e)
                elif len(q) >= 3 and (q in name_l or q in sym_l):
                    _consider(6, e)

        if scored:
            scored.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4], item[5]))
            return RegistrySearchOutcome(
                kind="exact_list",
                matches=tuple(item[6] for item in scored[:limit]),
                defaults=defaults,
                fetched_at=self.built_at,
                stale=stale,
            )

        if is_contract:
            return RegistrySearchOutcome(
                kind="no_match",
                defaults=defaults,
                is_contract_query=True,
                fetched_at=self.built_at,
                stale=stale,
            )

        # 5. Typo fallback (indexed candidate set -> deterministic Damerau-Levenshtein)
        if not q_clean:
            return RegistrySearchOutcome(kind="no_match", defaults=defaults, fetched_at=self.built_at, stale=stale)

        q_sound = _sound_normalize_fuzzy(q)
        cand_indices: set[int] = set(self.fuzzy_top)
        for dsig in _sym_1_deletes(q_clean):
            cand_indices.update(self.fuzzy_sym_1del.get(dsig, ()))
        if q_sound:
            cand_indices.update(self.fuzzy_name_sound_bucket.get(q_sound[:2], ()))
            # Also handle first-letter phonetic swap
            if len(q_sound) >= 2:
                cand_indices.update(self.fuzzy_name_sound_bucket.get(q_sound[0] + q_sound[1], ()))

        best_by_rid: dict[str, tuple[tuple[int, int, int, int, int, int, str], dict[str, Any]]] = {}
        q_len = len(q_clean)
        for f_idx in cand_indices:
            sym_l, s_clean, s_sound, _name_l, n_clean, n_sound, is_dead_int, h_rank, tk = self.fuzzy_entries[f_idx]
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

            eff_dist = min(
                d_sym if sym_hit else 99,
                d_s_sound if (d_s_sound <= 1 and sym_hit) else 99,
                d_name if name_hit else 99,
            )
            if q_len <= 4 and eff_dist >= 2:
                continue
            first_miss = 0 if (q_clean[0] == s_clean[0] or (n_clean and q_clean[0] == n_clean[0])) else 1
            max_cp = max(_common_prefix_len(q_clean, s_clean), _common_prefix_len(q_clean, n_clean))
            score = (is_dead_int, eff_dist, first_miss, -max_cp, 0 if sym_hit else 1, h_rank, sym_l)
            rid = str(tk.get("registry_id") or sym_l)
            prev = best_by_rid.get(rid)
            if prev is None or score < prev[0]:
                best_by_rid[rid] = (score, tk)

        if best_by_rid:
            ranked = sorted(best_by_rid.values(), key=lambda x: x[0])[:5]
            return RegistrySearchOutcome(
                kind="suggestions",
                suggestions=tuple(item[1] for item in ranked),
                defaults=defaults,
                fetched_at=self.built_at,
                stale=stale,
            )

        return RegistrySearchOutcome(
            kind="no_match",
            defaults=defaults,
            fetched_at=self.built_at,
            stale=stale,
        )
