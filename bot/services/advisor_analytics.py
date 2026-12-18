"""Deterministic BME Advisor Analytics, Snapshot Builder, Ranking, Risk, Simulator & Chart Resolver (v2.2.0).

Absolute division of labor (Section 10):
- CODE computes every number, price, approx USDT conversion, profitability score, risk label,
  simulator scenario, true-cost net, comparison row, right-time signal, personal plan timeline,
  and chart kline summary.
- Gemini NEVER invents, recomputes, or alters any number, date, threshold, or listing state.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from bot.checkers.leaderboard import extract_proportional_tier, get_cached_after_1000_stats
from bot.formatting import (
    DHAKA_TZ,
    ensure_utc,
    format_countdown_duration,
    format_decimal,
    format_dhaka_event_datetime,
    format_dhaka_time_short,
    format_price_unavailable_line,
    format_usd_amount,
    format_usd_value,
    format_utc_dhaka,
    parse_alpha_multiplier_steps,
)
from bot.services.calculator import (
    calculate_spot_reward,
    extract_spot_calculator_context,
    parse_min_volume_usd,
)
from bot.services.market_data import (
    VENUE_DISPLAY_LABELS,
    format_dhaka_as_of,
    format_listing_lines,
    format_token_listing_block,
    resolve_token_listing_states,
)
from bot.services.prices import is_stablecoin_token

logger = logging.getLogger(__name__)


def _safe_dict(val: Any) -> dict[str, Any]:
    if isinstance(val, dict):
        return dict(val)
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            return dict(parsed) if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def _safe_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return list(val)
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            return list(parsed) if isinstance(parsed, list) else []
        except ValueError:
            return []
    return []


# ---------------------------------------------------------------------------
# Single-source tunable weights, risk thresholds & cost assumptions (Section 10.5 / 11.4 / 12.2)
# ---------------------------------------------------------------------------
ADVISOR_SCORING_CONFIG: dict[str, Any] = {
    "snapshot_cache_ttl_seconds": 60.0,
    "weights": {
        "value_per_1k_usdt": 1.00,       # Weight on estimated USDT per $1k / equal-share value
        "cap_headroom_bonus": 0.15,      # Bonus up to cap headroom ratio
        "entry_cost_penalty": 0.008,     # Penalty per $1 of minimum required entry cost
        "equal_share_bonus": 6.0,        # Boost for verified equal-share / guaranteed-split pools
        "multiplier_active_bonus": 2.5,  # Boost when an Alpha Early Bird >1.0x multiplier is active now
        "short_window_bonus": 1.5,       # Mild boost when <48h left and value remains strong
        "competition_penalty": 2.0,      # Penalty when ranked count >2000 or growing rapidly
    },
    "risk": {
        "high_if_hours_left_lt": 6.0,
        "medium_if_hours_left_lt": 24.0,
        "high_if_ranked_gt": 2500,
        "medium_if_ranked_gt": 1000,
        "high_if_unpublished_core": True,
    },
    "assumptions": {
        # Explicit fee & gas assumptions printed verbatim in True-Cost outputs (never hidden)
        "spot_roundtrip_fee_rate": Decimal("0.002"),      # 0.10% buy + 0.10% sell = 0.20% ($2 per $1k)
        "alpha_buy_fee_rate": Decimal("0.0015"),          # ~0.15% Alpha buy slippage/fee estimate
        "bsc_gas_usd_est": Decimal("0.20"),               # Typical BNB Smart Chain claim/swap gas ~$0.20
        "eth_gas_usd_est": Decimal("2.50"),               # Typical Ethereum vault/claim gas ~$2.50
    },
}

_NUM_RE = re.compile(r"([0-9][0-9,]*(?:\.[0-9]+)?)")
_PAIR_TOKEN_RE = re.compile(r"\b([A-Z0-9]{2,10})/(?:USDT|USDC|FDUSD|BTC|BNB|ETH)\b")
_SNAPSHOT_CACHE: dict[str, tuple[float, str, "AdvisorSnapshot"]] = {}


def invalidate_advisor_snapshot_cache() -> None:
    """Immediately invalidate Advisor event snapshot cache (called on hide/delete/publish/toggle)."""
    _SNAPSHOT_CACHE.clear()


def _safe_utc(dt: Any) -> datetime | None:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return ensure_utc(dt)
    if isinstance(dt, str):
        s = dt.strip()
        if not s:
            return None
        try:
            parsed = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return ensure_utc(parsed)
        except ValueError:
            return None
    return None


def _to_dec(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, Decimal):
        return val if val.is_finite() else None
    try:
        cleaned = str(val).replace(",", "").replace("$", "").strip()
        if not cleaned:
            return None
        d = Decimal(cleaned)
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _fmt_usdt_approx(usd: Decimal | None) -> str:
    if usd is None:
        return ""
    q = usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if q >= Decimal("1000"):
        return f"~${q:,.0f}"
    return f"~${q:,.2f}"


def _active_alpha_multiplier(extra: dict[str, Any], start_at: datetime | None, now_dt: datetime) -> tuple[Decimal | None, str]:
    steps, ok_parsed = parse_alpha_multiplier_steps(extra.get("early_bird_multipliers") or extra.get("volume_multipliers") or "")
    if not ok_parsed or not steps or not isinstance(start_at, datetime):
        return None, ""
    st = _safe_utc(start_at)
    if st is None or now_dt < st:
        return None, ""
    elapsed_days = int((now_dt - st).total_seconds() // 86400) + 1
    for step in steps:
        if not isinstance(step, dict):
            continue
        d1 = int(step.get("start_day") or 0)
        d2 = step.get("end_day")
        mult = step.get("multiplier_str") or step.get("multiplier")
        if mult is not None and d1 > 0 and elapsed_days >= d1 and (d2 is None or elapsed_days <= int(d2)):
            return _to_dec(mult), f"Day {elapsed_days}: {mult}"
    return None, ""


@dataclass
class AdvisorEventFact:
    """Single deterministic event record in the Advisor snapshot."""

    event_id: str
    source: str
    source_event_id: str
    event_type: str
    sector_label_en: str
    sector_label_bn: str
    status: str
    title_en: str
    title_bn: str
    short_title_en: str
    short_title_bn: str
    start_at: datetime | None
    end_at: datetime | None
    hours_left: float | None
    time_left_en: str
    time_left_bn: str
    prize_pool_text: str
    prize_pool_amount: Decimal | None
    prize_token: str
    prize_pool_usd: Decimal | None
    token_price_usd: Decimal | None
    token_price_unavailable: bool
    listing_lines_en: list[str]
    listing_lines_bn: list[str]
    per_1000_token: Decimal | None
    per_1000_usdt: Decimal | None
    per_person_token: Decimal | None
    per_person_usdt: Decimal | None
    cap_token: Decimal | None
    cap_usdt: Decimal | None
    min_entry_usd: Decimal | None
    alpha_points_required: int | None
    alpha_points_cost: int | None
    ranked_count_lower_bound: int | None
    verified_eligible_count: int | None
    is_equal_share: bool
    multiplier_active: Decimal | None
    multiplier_note: str
    claim_deadline: datetime | None
    pairs: list[str]
    official_url: str
    data_captured_at: datetime | None
    rank_1001_volume: Decimal | None = None
    profitability_score: float = 0.0
    risk_en: str = "Medium"
    risk_bn: str = "মাঝারি"
    risk_reason_en: str = ""
    risk_reason_bn: str = ""
    why_en: str = ""
    why_bn: str = ""
    raw_event: dict[str, Any] = field(default_factory=dict, repr=False)
    detail_en: dict[str, Any] = field(default_factory=dict, repr=False)
    detail_bn: dict[str, Any] = field(default_factory=dict, repr=False)
    lb_snapshots: list[dict[str, Any]] = field(default_factory=list, repr=False)

    def title_for(self, lang: str) -> str:
        return (self.title_bn or self.title_en) if lang == "bn" else (self.title_en or self.title_bn)

    def reward_basis_text(self, lang: str) -> str:
        if self.event_type == "spot_tournament":
            if self.per_1000_token is not None:
                tok_s = f"{format_decimal(self.per_1000_token)} {self.prize_token}"
                if self.per_1000_usdt is not None:
                    return f"{tok_s} ({_fmt_usdt_approx(self.per_1000_usdt)}) / 1,000"
                return f"{tok_s} ({format_price_unavailable_line(lang)})"
            return self.prize_pool_text or ("প্রকাশ করা হয়নি" if lang == "bn" else "Not published")
        if self.per_person_token is not None:
            tok_s = f"{format_decimal(self.per_person_token)} {self.prize_token}"
            if self.per_person_usdt is not None:
                return f"{tok_s} ({_fmt_usdt_approx(self.per_person_usdt)}) / winner"
            return f"{tok_s} ({format_price_unavailable_line(lang)})"
        if self.prize_pool_usd is not None and self.prize_pool_usd > 0:
            return f"{self.prize_pool_text} ({_fmt_usdt_approx(self.prize_pool_usd)})"
        return self.prize_pool_text or ("প্রকাশ করা হয়নি" if lang == "bn" else "Not published")

    @property
    def category_key(self) -> str:
        return _EVENT_TYPE_TO_CAT_KEY.get(self.event_type, "")

    def to_prompt_dict(self, lang: str) -> dict[str, Any]:
        """Minimal JSON dict with human-readable labels for Gemini DATA block (zero raw DB field names)."""
        cap_s = (
            f"{format_decimal(self.cap_token)} {self.prize_token} ({_fmt_usdt_approx(self.cap_usdt)})"
            if self.cap_token and self.cap_usdt
            else (
                f"{format_decimal(self.cap_token)} {self.prize_token}"
                if self.cap_token
                else ("প্রকাশ করা হয়নি" if lang == "bn" else "Not published")
            )
        )
        ranked_s = (
            (f"কমপক্ষে {self.ranked_count_lower_bound}" if lang == "bn" else f"at least {self.ranked_count_lower_bound}")
            if self.ranked_count_lower_bound
            else ("প্রকাশ করা হয়নি" if lang == "bn" else "Not published")
        )
        d: dict[str, Any] = {
            "category": self.sector_label_bn if lang == "bn" else self.sector_label_en,
            "event title": self.title_for(lang),
            "status": self.status,
            "ends": format_utc_dhaka(self.end_at, lang) if self.end_at else ("প্রকাশ করা হয়নি" if lang == "bn" else "Not published"),
            "time left": self.time_left_bn if lang == "bn" else self.time_left_en,
            "prize pool": self.prize_pool_text,
            "reward rate": self.reward_basis_text(lang),
            "maximum cap": cap_s,
            "ranked users": ranked_s,
            "risk level": self.risk_bn if lang == "bn" else self.risk_en,
            "summary note": self.why_bn if lang == "bn" else self.why_en,
            "minimum volume": f"${format_decimal(self.min_entry_usd)}" if self.min_entry_usd is not None else "Not published",
            "alpha points needed": self.alpha_points_required,
            "claim deadline": format_utc_dhaka(self.claim_deadline, lang) if self.claim_deadline else "Not published",
            "multiplier": self.multiplier_note or None,
        }
        if self.rank_1001_volume is not None and self.rank_1001_volume > 0:
            r1001_round = self.rank_1001_volume.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            d["Rank 1,001 cutoff volume"] = f"${int(r1001_round):,}"
        return d


@dataclass
class AdvisorSnapshot:
    built_at: datetime
    snapshot_hash: str
    events: list[AdvisorEventFact]
    by_id: dict[str, AdvisorEventFact]
    hidden_category_keys: set[str]
    degraded: bool = False
    error_reason: str | None = None


_SECTOR_LABELS: dict[str, tuple[str, str]] = {
    "spot_tournament": ("Binance Internal (Spot)", "Binance Internal (Spot)"),
    "defi": ("Binance Web3 (DeFi)", "Binance Web3 (DeFi)"),
    "booster": ("Binance Web3 (Booster)", "Binance Web3 (Booster)"),
    "pre_tge": ("Binance Web3 (Pre-TGE)", "Binance Web3 (Pre-TGE)"),
    "alpha_points": ("Binance Alpha (Points)", "Binance Alpha (Points)"),
    "alpha_trading": ("Binance Alpha (Trading)", "Binance Alpha (Trading)"),
}

_EVENT_TYPE_TO_CAT_KEY: dict[str, str] = {
    "spot_tournament": "binance_internal",
    "defi": "binance_web3",
    "booster": "binance_web3",
    "pre_tge": "binance_web3",
    "alpha_points": "binance_alpha",
    "alpha_trading": "binance_alpha",
}


def score_event_risk(ev: AdvisorEventFact, now_dt: datetime) -> tuple[str, str, str, str]:
    """Compute Low/Medium/High risk + exact mandatory 1-line reason in EN and BN."""
    cfg = ADVISOR_SCORING_CONFIG["risk"]
    hl = ev.hours_left
    rc = ev.ranked_count_lower_bound or 0
    et = ev.event_type

    if et == "defi":
        return (
            "Medium",
            "মাঝারি",
            "Vault principal is not protected; lock/redemption rules apply",
            "মূলধন সুরক্ষিত নয় ও ভল্ট লক/রিডেম্পশন নিয়ম প্রযোজ্য",
        )
    if et == "booster" or et == "pre_tge":
        return (
            "Medium",
            "মাঝারি",
            "Rewards lock until project vesting/TGE unlocks",
            "রিওয়ার্ড প্রজেক্ট ভেস্টিং/TGE আনলক পর্যন্ত লক থাকে",
        )
    if et == "alpha_trading":
        return (
            "High",
            "বেশি",
            "Top-2,000 cutoff volume is not published by Binance",
            "Binance Top-2,000 কাটঅফ ভলিউম প্রকাশ করে না",
        )

    if hl is not None and hl <= float(cfg["high_if_hours_left_lt"]):
        h_s = f"{hl:.1f}h" if hl >= 1 else f"{int(max(1, hl * 60))}m"
        return ("High", "বেশি", f"Only {h_s} remaining before close", f"শেষ হতে মাত্র {h_s} বাকি")
    if rc > int(cfg["high_if_ranked_gt"]):
        return ("High", "বেশি", f"High competition (at least {rc:,} ranked)", f"প্রতিযোগিতা বেশি (কমপক্ষে {rc:,} জন)")
    if hl is not None and hl <= float(cfg["medium_if_hours_left_lt"]):
        return ("Medium", "মাঝারি", f"About {int(hl)}h left to finish", f"শেষ হতে প্রায় {int(hl)} ঘণ্টা বাকি")
    if rc > int(cfg["medium_if_ranked_gt"]):
        return ("Medium", "মাঝারি", f"Moderate competition (at least {rc:,} ranked)", f"মাঝারি প্রতিযোগিতা (কমপক্ষে {rc:,} জন)")
    if ev.is_equal_share:
        return ("Low", "কম", "Equal-share pool structure with low variance", "ইকুয়াল-শেয়ার পুল হওয়ায় রিওয়ার্ড স্থিতিশীল")
    if ev.per_1000_usdt is None and et == "spot_tournament":
        return ("Medium", "মাঝারি", "Proportional per-1,000 rate varies as volume grows", "ভলিউম বাড়লে প্রতি ১,০০০-এর হার কমতে পারে")
    return ("Low", "কম", "Healthy window & clear reward structure", "যথেষ্ট সময় ও স্পষ্ট রিওয়ার্ড কাঠামো আছে")


def _compute_profitability_and_why(ev: AdvisorEventFact) -> tuple[float, str, str]:
    w = ADVISOR_SCORING_CONFIG["weights"]
    score = 0.0
    reasons_en: list[str] = []
    reasons_bn: list[str] = []

    val_basis = ev.per_1000_usdt if ev.per_1000_usdt is not None else ev.per_person_usdt
    if val_basis is not None and val_basis > 0:
        score += float(val_basis) * float(w["value_per_1k_usdt"])
        reasons_en.append(f"strong reward value ({_fmt_usdt_approx(val_basis)})")
        reasons_bn.append(f"ভালো রিওয়ার্ড ভ্যালু ({_fmt_usdt_approx(val_basis)})")

    if ev.is_equal_share:
        score += float(w["equal_share_bonus"])
        reasons_en.append("equal-share pool")
        reasons_bn.append("ইকুয়াল-শেয়ার পুল")

    if ev.multiplier_active and ev.multiplier_active > Decimal("1"):
        score += float(w["multiplier_active_bonus"]) * float(ev.multiplier_active)
        reasons_en.append(f"active {ev.multiplier_active}x boost")
        reasons_bn.append(f"{ev.multiplier_active}x বুস্ট চলছে")

    if ev.min_entry_usd is not None:
        score -= float(ev.min_entry_usd) * float(w["entry_cost_penalty"])
        if ev.min_entry_usd <= Decimal("100"):
            reasons_en.append("low minimum entry")
            reasons_bn.append("কম খরচে অংশগ্রহণ সম্ভব")

    if ev.cap_usdt is not None and ev.cap_usdt > 0:
        score += min(5.0, float(ev.cap_usdt) / 50.0) * float(w["cap_headroom_bonus"])

    if ev.hours_left is not None and 2.0 <= ev.hours_left <= 48.0:
        score += float(w["short_window_bonus"])
        reasons_en.append("ending within 48h")
        reasons_bn.append("৪৮ ঘণ্টার মধ্যে শেষ হবে")

    if ev.ranked_count_lower_bound is not None and ev.ranked_count_lower_bound > 1500:
        score -= float(w["competition_penalty"])

    if not reasons_en:
        if ev.prize_pool_usd is not None and ev.prize_pool_usd > 0:
            score += min(10.0, float(ev.prize_pool_usd) / 50000.0)
            reasons_en.append(f"prize pool {_fmt_usdt_approx(ev.prize_pool_usd)}")
            reasons_bn.append(f"প্রাইজ পুল {_fmt_usdt_approx(ev.prize_pool_usd)}")
        else:
            reasons_en.append(ev.sector_label_en)
            reasons_bn.append(ev.sector_label_bn)

    why_en = "; ".join(reasons_en[:2]).capitalize()
    why_bn = " ও ".join(reasons_bn[:2])
    return round(score, 4), why_en, why_bn


async def _lookup_token_usd_price(token: str, market_data: Any | None, price_service: Any | None) -> tuple[Decimal | None, bool]:
    sym = str(token or "").strip().upper()
    if not sym:
        return None, True
    if is_stablecoin_token(sym):
        return Decimal("1"), False
    if price_service is not None and hasattr(price_service, "get_token_usd_price"):
        try:
            q = await price_service.get_token_usd_price(sym)
            if q is not None and getattr(q, "usd_price", None) is not None and Decimal(str(q.usd_price)) > 0:
                return Decimal(str(q.usd_price)), False
        except Exception:  # noqa: BLE001
            pass
    if market_data is not None and hasattr(market_data, "search_tokens_unified") and hasattr(market_data, "get_universal_quote"):
        try:
            sr = await market_data.search_tokens_unified(sym, limit=3)
            if sr.matches:
                q = await market_data.get_universal_quote(sr.matches[0])
                p = _to_dec((q or {}).get("price"))
                if p is not None and p > 0:
                    return p, False
        except Exception:  # noqa: BLE001
            pass
    return None, True


async def build_advisor_snapshot(
    *,
    db: Any,
    market_data: Any | None = None,
    price_service: Any | None = None,
    now_utc: datetime | None = None,
    force_refresh: bool = False,
) -> AdvisorSnapshot:
    """Build deterministic code-only event snapshot with 60s content-hash caching."""
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    try:
        cats = await db.list_categories() if hasattr(db, "list_categories") else []
        hidden_cat_keys = {str(c.get("key") or "") for c in cats if c.get("is_visible") is False}
        hidden_cat_ids = {int(c["id"]) for c in cats if c.get("is_visible") is False and c.get("id") is not None}

        sub_cat_map: dict[int, int] = {}
        if hasattr(db, "list_subcategories"):
            for c in cats:
                if c.get("id") is not None:
                    subs = await db.list_subcategories(int(c["id"]))
                    for sc in subs:
                        if sc.get("id") is not None:
                            sub_cat_map[int(sc["id"])] = int(c["id"])

        raw_events = await db.list_published_non_ended_events_with_both_details() if hasattr(db, "list_published_non_ended_events_with_both_details") else []
        if not raw_events and hasattr(db, "list_published_non_ended_events"):
            raw_events = await db.list_published_non_ended_events()
    except Exception as exc:  # noqa: BLE001
        return AdvisorSnapshot(
            built_at=now_dt,
            snapshot_hash="error",
            events=[],
            by_id={},
            hidden_category_keys=set(),
            degraded=True,
            error_reason=type(exc).__name__,
        )

    visible_events: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for item in raw_events:
        if isinstance(item, tuple) and len(item) >= 3:
            ev, den_raw, dbn_raw = item[0], item[1], item[2]
        elif isinstance(item, dict):
            ev = item
            den_raw = ev.get("detail_en") or (await db.get_event_detail(ev["id"], "en") if hasattr(db, "get_event_detail") else {})
            dbn_raw = ev.get("detail_bn") or (await db.get_event_detail(ev["id"], "bn") if hasattr(db, "get_event_detail") else {})
        else:
            continue
        if ev.get("is_hidden") or ev.get("needs_review") or ev.get("status") in ("ended", "hidden", "deleted"):
            continue
        end_dt = _safe_utc(ev.get("end_at"))
        if isinstance(end_dt, datetime) and end_dt <= now_dt:
            continue
        et = str(ev.get("event_type") or "")
        cat_key = _EVENT_TYPE_TO_CAT_KEY.get(et, "")
        sc_id = ev.get("subcategory_id")
        if cat_key in hidden_cat_keys:
            continue
        if sc_id is not None and int(sc_id) in hidden_cat_ids:
            continue
        if sc_id is not None and sub_cat_map.get(int(sc_id)) in hidden_cat_ids:
            continue
        visible_events.append((ev, dict(den_raw or {}), dict(dbn_raw or {})))

    sig_items = [
        (
            str(e.get("id")),
            str(e.get("status")),
            str(e.get("updated_at") or ""),
            str(e.get("source_hash") or ""),
            str(sorted(hidden_cat_keys)),
        )
        for e, _, _ in visible_events
    ]
    snap_hash = hashlib.sha256(json.dumps(sig_items, default=str).encode("utf-8")).hexdigest()[:20]
    cache_key = "public_snapshot"
    now_m = time.monotonic()
    if not force_refresh and cache_key in _SNAPSHOT_CACHE:
        ts, old_hash, old_snap = _SNAPSHOT_CACHE[cache_key]
        if old_hash == snap_hash and (now_m - ts) < float(ADVISOR_SCORING_CONFIG["snapshot_cache_ttl_seconds"]):
            return old_snap

    facts: list[AdvisorEventFact] = []
    by_id: dict[str, AdvisorEventFact] = {}
    reg_snap = getattr(market_data, "_registry_snapshot", None) if market_data is not None else None

    # Parallel bounded token price resolution (2.5s budget so slow upstream never stalls Advisor taps)
    unique_tokens: list[str] = []
    for ev_raw, den_raw, _dbn_raw in visible_events:
        den_obj = _safe_dict(den_raw)
        ex_obj = _safe_dict(den_obj.get("extra_json"))
        pt = str(ev_raw.get("prize_token") or ex_obj.get("token") or "").strip().upper()
        if pt and pt not in unique_tokens:
            unique_tokens.append(pt)

    token_prices: dict[str, tuple[Decimal | None, bool]] = {}
    if unique_tokens:
        async def _bounded_lookup(sym: str) -> tuple[str, tuple[Decimal | None, bool]]:
            try:
                res = await asyncio.wait_for(_lookup_token_usd_price(sym, market_data, price_service), timeout=2.5)
                return sym, res
            except Exception:  # noqa: BLE001
                return sym, (None, True)

        resolved_pairs = await asyncio.gather(*(_bounded_lookup(t) for t in unique_tokens))
        for sym, pair in resolved_pairs:
            token_prices[sym] = pair

    for ev, den_raw, dbn_raw in visible_events:
        try:
            den = _safe_dict(den_raw)
            dbn = _safe_dict(dbn_raw)
            if isinstance(den.get("extra_json"), str):
                den["extra_json"] = _safe_dict(den.get("extra_json"))
            if isinstance(den.get("rank_table_json"), str):
                den["rank_table_json"] = _safe_list(den.get("rank_table_json"))
            if isinstance(dbn.get("extra_json"), str):
                dbn["extra_json"] = _safe_dict(dbn.get("extra_json"))
            if isinstance(dbn.get("rank_table_json"), str):
                dbn["rank_table_json"] = _safe_list(dbn.get("rank_table_json"))
            ev_id = str(ev["id"])
            et = str(ev.get("event_type") or "spot_tournament")
            extra = _safe_dict(den.get("extra_json"))
            start_dt = _safe_utc(ev.get("start_at"))
            end_dt = _safe_utc(ev.get("end_at"))
            hl = max(0.0, (end_dt - now_dt).total_seconds() / 3600.0) if isinstance(end_dt, datetime) else None
            prize_tok = str(ev.get("prize_token") or extra.get("token") or "").strip().upper()
            prize_amt = _to_dec(ev.get("prize_pool_amount"))

            tok_usd, tok_unavail = token_prices.get(prize_tok, (None, True)) if prize_tok else (None, True)
            pool_usd = (prize_amt * tok_usd) if (prize_amt is not None and tok_usd is not None) else None

            # Spot leaderboard & calculator extraction
            lb_snaps: list[dict[str, Any]] = []
            if hasattr(db, "list_leaderboard_snapshots"):
                try:
                    lb_snaps = await db.list_leaderboard_snapshots(ev_id, limit=5)
                except Exception:  # noqa: BLE001
                    lb_snaps = []
            latest_lb = lb_snaps[0] if lb_snaps else (await db.get_latest_leaderboard(ev_id) if hasattr(db, "get_latest_leaderboard") else None)
            if isinstance(latest_lb, dict) and isinstance(latest_lb.get("top_10_json"), str):
                latest_lb = {**latest_lb, "top_10_json": _safe_list(latest_lb.get("top_10_json"))}

            per_1k_tok: Decimal | None = None
            per_1k_usd: Decimal | None = None
            per_person_tok: Decimal | None = None
            per_person_usd: Decimal | None = None
            cap_tok: Decimal | None = None
            cap_usd: Decimal | None = None
            ranked_lb: int | None = None
            verified_el: int | None = None
            min_entry = parse_min_volume_usd(den) if et == "spot_tournament" else _to_dec(extra.get("min_deposit"))

            r1001_vol: Decimal | None = None
            if et == "spot_tournament":
                spot_ctx, _ = extract_spot_calculator_context(ev, den, latest_lb)
                after_stats = get_cached_after_1000_stats(latest_lb, den, ev)
                if spot_ctx is not None:
                    per_1k_tok = spot_ctx.rate_per_1000
                    cap_tok = spot_ctx.cap_per_user
                    min_entry = spot_ctx.min_volume_usd
                    ranked_lb = 1000 + int(spot_ctx.after_1000_count or 0)
                elif latest_lb and latest_lb.get("total_participants"):
                    ranked_lb = int(latest_lb["total_participants"])
                if after_stats and after_stats.get("status") != "under_1000":
                    r1001_cand = _to_dec(after_stats.get("rank_1001_volume"))
                    if r1001_cand is not None and r1001_cand > 0:
                        r1001_vol = r1001_cand
                if per_1k_tok is None and after_stats and after_stats.get("reward_per_1000"):
                    per_1k_tok = _to_dec(after_stats["reward_per_1000"])
                if cap_tok is None:
                    _, _, cap_tok = extract_proportional_tier(den, ev)
                if per_1k_tok is not None and tok_usd is not None:
                    per_1k_usd = per_1k_tok * tok_usd
                if cap_tok is not None and tok_usd is not None:
                    cap_usd = cap_tok * tok_usd
            else:
                per_win = _to_dec(extra.get("per_winner_amount") or extra.get("allocation_per_claim"))
                if per_win is not None:
                    per_person_tok = per_win
                    if tok_usd is not None:
                        per_person_usd = per_person_tok * tok_usd
                    cap_tok = per_win
                    cap_usd = per_person_usd
                if latest_lb and latest_lb.get("total_participants"):
                    ranked_lb = int(latest_lb["total_participants"])
                if extra.get("verified_eligible_count") is not None:
                    try:
                        verified_el = int(extra["verified_eligible_count"])
                    except (TypeError, ValueError):
                        verified_el = None

            # Listing status is strictly a TOKEN property (Bug 5): event cards never carry listing lines
            list_en: list[str] = []
            list_bn: list[str] = []

            mult_dec, mult_note = _active_alpha_multiplier(extra, start_dt, now_dt) if et == "alpha_trading" else (None, "")
            ap_req = None
            ap_cost = None
            if extra.get("threshold") is not None or extra.get("alpha_threshold") is not None:
                m_ap = _NUM_RE.search(str(extra.get("threshold") or extra.get("alpha_threshold")))
                if m_ap:
                    ap_req = int(float(m_ap.group(1).replace(",", "")))
            if extra.get("cost_points") is not None:
                m_c = _NUM_RE.search(str(extra.get("cost_points")))
                if m_c:
                    ap_cost = int(float(m_c.group(1).replace(",", "")))

            claim_dl = _safe_utc(extra.get("claim_deadline_utc") or extra.get("claim_deadline"))
            raw_pairs = extra.get("pairs") or []
            pairs = [str(p).strip() for p in raw_pairs if str(p).strip()] if isinstance(raw_pairs, list) else []

            is_eq = bool(
                extra.get("is_equal_share")
                or extra.get("equal_share_scope") in ("all", "partial")
                or et in ("alpha_trading", "alpha_points")
            )
            sec_en, sec_bn = _SECTOR_LABELS.get(et, ("Binance Event", "Binance Event"))
            if end_dt:
                secs = int((end_dt - now_dt).total_seconds())
                if secs <= 0:
                    t_left_en, t_left_bn = "Ended", "শেষ হয়েছে"
                else:
                    t_left_en = format_countdown_duration(secs, "en")
                    t_left_bn = format_countdown_duration(secs, "bn")
            else:
                t_left_en, t_left_bn = "Not published", "প্রকাশ করা হয়নি"

            t_en = str(den.get("title") or ev.get("source_event_id") or "Event").strip()
            t_bn = str(dbn.get("title") or t_en or "Event").strip()
            st_en_raw = str(den.get("short_title") or t_en).strip()
            st_bn_raw = str(dbn.get("short_title") or den.get("short_title") or t_bn).strip()
            # Never carry a 28-char prefix slice (e.g. "Introducing RWA Earn: Explor") when full title exists
            st_en = t_en if (len(st_en_raw) <= 30 and t_en.startswith(st_en_raw) and len(t_en) > len(st_en_raw)) else st_en_raw
            st_bn = t_bn if (len(st_bn_raw) <= 30 and t_bn.startswith(st_bn_raw) and len(t_bn) > len(st_bn_raw)) else st_bn_raw

            fact = AdvisorEventFact(
                event_id=ev_id,
                source=str(ev.get("source") or ""),
                source_event_id=str(ev.get("source_event_id") or ""),
                event_type=et,
                sector_label_en=sec_en,
                sector_label_bn=sec_bn,
                status=str(ev.get("status") or "running"),
                title_en=t_en,
                title_bn=t_bn,
                short_title_en=st_en,
                short_title_bn=st_bn,
                start_at=start_dt,
                end_at=end_dt,
                hours_left=hl,
                time_left_en=t_left_en,
                time_left_bn=t_left_bn,
                prize_pool_text=str(ev.get("prize_pool_text") or ""),
                prize_pool_amount=prize_amt,
                prize_token=prize_tok,
                prize_pool_usd=pool_usd,
                token_price_usd=tok_usd,
                token_price_unavailable=tok_unavail,
                listing_lines_en=list_en,
                listing_lines_bn=list_bn,
                per_1000_token=per_1k_tok,
                per_1000_usdt=per_1k_usd,
                per_person_token=per_person_tok,
                per_person_usdt=per_person_usd,
                cap_token=cap_tok,
                cap_usdt=cap_usd,
                min_entry_usd=min_entry,
                alpha_points_required=ap_req,
                alpha_points_cost=ap_cost,
                ranked_count_lower_bound=ranked_lb,
                verified_eligible_count=verified_el,
                is_equal_share=is_eq,
                multiplier_active=mult_dec,
                multiplier_note=mult_note,
                claim_deadline=claim_dl,
                pairs=pairs,
                official_url=str(ev.get("official_url") or ""),
                data_captured_at=_safe_utc(ev.get("updated_at") or ev.get("created_at")),
                rank_1001_volume=r1001_vol,
                raw_event=ev,
                detail_en=den,
                detail_bn=dbn,
                lb_snapshots=lb_snaps,
            )
            fact.risk_en, fact.risk_bn, fact.risk_reason_en, fact.risk_reason_bn = score_event_risk(fact, now_dt)
            fact.profitability_score, fact.why_en, fact.why_bn = _compute_profitability_and_why(fact)
            facts.append(fact)
            by_id[ev_id] = fact
        except Exception as row_exc:  # noqa: BLE001
            logger.warning(
                "Skipped malformed event row in Advisor snapshot (event_id=%s): %s: %s",
                ev.get("id") if isinstance(ev, dict) else "?",
                type(row_exc).__name__,
                row_exc,
            )

    facts.sort(key=lambda f: (-f.profitability_score, f.hours_left if f.hours_left is not None else 99999.0))
    snap = AdvisorSnapshot(
        built_at=now_dt,
        snapshot_hash=snap_hash,
        events=facts,
        by_id=by_id,
        hidden_category_keys=hidden_cat_keys,
        degraded=False,
    )
    _SNAPSHOT_CACHE[cache_key] = (now_m, snap_hash, snap)
    return snap


def rank_events(
    snapshot: AdvisorSnapshot,
    *,
    mode: str = "most_profitable",
    profile: dict[str, Any] | None = None,
    limit: int = 3,
) -> list[AdvisorEventFact]:
    """Deterministically rank snapshot events for a given Advisor intent slice."""
    cands = list(snapshot.events)
    if not cands:
        return []

    if mode in ("spot_info", "spot_per1000"):
        cands = [e for e in cands if e.event_type == "spot_tournament"]
    elif mode == "alpha_points":
        alpha_c = [e for e in cands if e.event_type in ("alpha_points", "alpha_trading", "booster", "pre_tge")]
        ap_user = (profile or {}).get("alpha_points")
        if ap_user is not None:
            fit = [e for e in alpha_c if e.alpha_points_required is None or int(ap_user) >= int(e.alpha_points_required)]
            cands = fit if fit else alpha_c
        else:
            cands = alpha_c
    elif mode == "ending_soon":
        soon = [e for e in cands if e.hours_left is not None and e.hours_left <= 48.0]
        soon.sort(key=lambda e: (e.hours_left if e.hours_left is not None else 9999.0, -e.profitability_score))
        return soon[:limit]
    elif mode == "small_money":
        def _small_key(e: AdvisorEventFact) -> tuple[int, Decimal, float]:
            cost = e.min_entry_usd if e.min_entry_usd is not None else Decimal("500")
            low_tier = 0 if cost <= Decimal("150") else (1 if cost <= Decimal("600") else 2)
            return (low_tier, cost, -e.profitability_score)
        cands.sort(key=_small_key)
        return cands[:limit]

    # Budget filter preference (never silently hides if nothing fits; ranks best fit first)
    b_usdt = _to_dec((profile or {}).get("budget_usdt"))
    if b_usdt is not None and b_usdt > 0 and mode == "most_profitable":
        cands.sort(
            key=lambda e: (
                0 if (e.min_entry_usd is None or e.min_entry_usd <= b_usdt) else 1,
                -e.profitability_score,
            )
        )
    else:
        cands.sort(key=lambda e: (-e.profitability_score, e.hours_left if e.hours_left is not None else 99999.0))
    return cands[:limit]


def simulate_profit(
    ev: AdvisorEventFact,
    *,
    volume_usd: Decimal | None = None,
    budget_usd: Decimal | None = None,
    lang: str = "en",
) -> dict[str, Any]:
    """Compute Expected / Best / Worst scenarios + True-Cost net + Cap handling (Section 11.3 & 12.2)."""
    assump = ADVISOR_SCORING_CONFIG["assumptions"]
    vol = volume_usd if (volume_usd is not None and volume_usd > 0) else (budget_usd or ev.min_entry_usd or Decimal("1000"))

    expected_tok: Decimal | None = None
    best_tok: Decimal | None = None
    worst_tok: Decimal | None = None
    cap_tok = ev.cap_token
    cap_cutoff_vol: Decimal | None = None
    is_alpha_cutoff_unknown = False

    if ev.event_type == "spot_tournament":
        spot_ctx, _ = extract_spot_calculator_context(ev.raw_event, ev.detail_en, ev.lb_snapshots[0] if ev.lb_snapshots else None)
        if spot_ctx is not None:
            calc = calculate_spot_reward(spot_ctx, vol)
            expected_tok = calc.actual_token
            best_tok = min(calc.capped_token, (calc.uncapped_token * Decimal("1.15")).quantize(Decimal("0.0001")))
            worst_tok = min(calc.capped_token, (calc.uncapped_token * Decimal("0.75")).quantize(Decimal("0.0001")))
            cap_tok = spot_ctx.cap_per_user
            cap_cutoff_vol = calc.cap_volume_usd
        elif ev.per_1000_token is not None:
            raw_exp = (vol / Decimal("1000")) * ev.per_1000_token
            expected_tok = min(cap_tok, raw_exp) if cap_tok else raw_exp
            best_tok = min(cap_tok, raw_exp * Decimal("1.15")) if cap_tok else (raw_exp * Decimal("1.15"))
            worst_tok = min(cap_tok, raw_exp * Decimal("0.75")) if cap_tok else (raw_exp * Decimal("0.75"))
            if cap_tok and ev.per_1000_token > 0:
                cap_cutoff_vol = (cap_tok / ev.per_1000_token) * Decimal("1000")
    elif ev.event_type == "alpha_trading":
        is_alpha_cutoff_unknown = True
        eff_vol = vol * (ev.multiplier_active or Decimal("1"))
        _ = eff_vol
        if ev.per_person_token is not None:
            expected_tok = ev.per_person_token
            best_tok = ev.per_person_token
            worst_tok = Decimal("0")  # Miss Top-2,000 cutoff risk
    elif ev.per_person_token is not None:
        expected_tok = ev.per_person_token
        best_tok = ev.per_person_token
        worst_tok = ev.per_person_token

    tok_p = ev.token_price_usd
    expected_usd = (expected_tok * tok_p) if (expected_tok is not None and tok_p is not None) else None
    best_usd = (best_tok * tok_p) if (best_tok is not None and tok_p is not None) else None
    worst_usd = (worst_tok * tok_p) if (worst_tok is not None and tok_p is not None) else None

    # True cost calculation (Section 12.2)
    est_cost_usd: Decimal | None = None
    cost_note_en = ""
    cost_note_bn = ""
    if ev.event_type == "spot_tournament":
        fee_r = assump["spot_roundtrip_fee_rate"]
        est_cost_usd = (vol * fee_r).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        cost_note_en = f"Assumed Spot fee 0.2% (~${est_cost_usd})"
        cost_note_bn = f"আনুমানিক Spot ফি 0.2% (~${est_cost_usd})"
    elif ev.event_type == "alpha_trading":
        fee_r = assump["alpha_buy_fee_rate"]
        gas_u = assump["bsc_gas_usd_est"]
        est_cost_usd = (vol * fee_r + gas_u).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        cost_note_en = f"Assumed Alpha buy fee 0.15% + gas ~${gas_u}"
        cost_note_bn = f"আনুমানিক Alpha ফি 0.15% + গ্যাস ~${gas_u}"
    elif ev.event_type in ("defi", "booster", "pre_tge"):
        gas_u = assump["bsc_gas_usd_est"] if "bsc" in str(ev.detail_en).lower() else assump["eth_gas_usd_est"]
        est_cost_usd = gas_u
        cost_note_en = f"Assumed network gas ~${gas_u}"
        cost_note_bn = f"আনুমানিক নেটওয়ার্ক গ্যাস ~${gas_u}"
    else:
        cost_note_en = "Exact fee/gas cost not published (not included)"
        cost_note_bn = "সঠিক ফি/গ্যাস খরচ প্রকাশিত নয় (হিসাবে ধরা হয়নি)"

    net_usd = (expected_usd - est_cost_usd) if (expected_usd is not None and est_cost_usd is not None) else None
    is_net_negative = bool(net_usd is not None and net_usd < Decimal("0"))

    return {
        "volume_usd": vol,
        "expected_tok": expected_tok,
        "best_tok": best_tok,
        "worst_tok": worst_tok,
        "expected_usd": expected_usd,
        "best_usd": best_usd,
        "worst_usd": worst_usd,
        "cap_tok": cap_tok,
        "cap_usd": (cap_tok * tok_p) if (cap_tok is not None and tok_p is not None) else None,
        "cap_cutoff_vol": cap_cutoff_vol,
        "est_cost_usd": est_cost_usd,
        "net_usd": net_usd,
        "is_net_negative": is_net_negative,
        "cost_note_en": cost_note_en,
        "cost_note_bn": cost_note_bn,
        "is_alpha_cutoff_unknown": is_alpha_cutoff_unknown,
        "tok_unavailable": ev.token_price_unavailable,
    }


def compare_events(
    ev_a: AdvisorEventFact,
    ev_b: AdvisorEventFact,
    *,
    profile: dict[str, Any] | None = None,
    lang: str = "en",
) -> dict[str, Any]:
    """Build deterministic side-by-side comparison matrix and clear verdict."""
    b_usdt = _to_dec((profile or {}).get("budget_usdt"))
    a_score = ev_a.profitability_score
    b_score = ev_b.profitability_score
    diff = abs(a_score - b_score)

    if diff < 0.75:
        verdict_en = (
            f"Depends on your budget: {ev_a.short_title_en} vs {ev_b.short_title_en} are very close "
            f"(watch entry minimum & remaining time)."
        )
        verdict_bn = (
            f"তোমার বাজেটের উপর নির্ভর করে: {ev_a.short_title_bn} ও {ev_b.short_title_bn} কাছাকাছি "
            f"(সর্বনিম্ন খরচ ও বাকি সময় দেখে বেছে নাও)।"
        )
    else:
        win = ev_a if a_score > b_score else ev_b
        win_name_en = win.short_title_en
        win_name_bn = win.short_title_bn
        if b_usdt is not None and win.min_entry_usd is not None and win.min_entry_usd > b_usdt:
            other = ev_b if win is ev_a else ev_a
            verdict_en = (
                f"{other.short_title_en} fits your ${format_decimal(b_usdt)} budget better "
                f"({win_name_en} requires min ${format_decimal(win.min_entry_usd)})."
            )
            verdict_bn = (
                f"তোমার ${format_decimal(b_usdt)} বাজেটের জন্য {other.short_title_bn} বেশি মানানসই "
                f"({win_name_bn}-তে সর্বনিম্ন ${format_decimal(win.min_entry_usd)} লাগে)।"
            )
        else:
            verdict_en = f"{win_name_en} leads right now — {win.why_en}."
            verdict_bn = f"এই মুহূর্তে {win_name_bn} এগিয়ে — {win.why_bn}।"

    return {
        "a_name": ev_a.title_for(lang),
        "b_name": ev_b.title_for(lang),
        "a_reward": ev_a.reward_basis_text(lang),
        "b_reward": ev_b.reward_basis_text(lang),
        "a_time": ev_a.time_left_bn if lang == "bn" else ev_a.time_left_en,
        "b_time": ev_b.time_left_bn if lang == "bn" else ev_b.time_left_en,
        "a_risk": ev_a.risk_bn if lang == "bn" else ev_a.risk_en,
        "b_risk": ev_b.risk_bn if lang == "bn" else ev_b.risk_en,
        "a_entry": f"${format_decimal(ev_a.min_entry_usd)}" if ev_a.min_entry_usd is not None else ("প্রকাশ করা হয়নি" if lang == "bn" else "Not published"),
        "b_entry": f"${format_decimal(ev_b.min_entry_usd)}" if ev_b.min_entry_usd is not None else ("প্রকাশ করা হয়নি" if lang == "bn" else "Not published"),
        "verdict_en": verdict_en,
        "verdict_bn": verdict_bn,
    }


def advise_right_time(ev: AdvisorEventFact, *, lang: str = "en") -> dict[str, str]:
    """Deterministic Join-Now / Wait / Skip recommendation from live signals (Section 12.3)."""
    rec = "join_now"
    reasons_en: list[str] = []
    reasons_bn: list[str] = []

    if ev.event_type == "alpha_trading" and ev.multiplier_active is not None:
        if ev.multiplier_active >= Decimal("1.5"):
            rec = "join_now"
            reasons_en.append(f"Early Bird {ev.multiplier_active}x boost is active right now.")
            reasons_bn.append(f"এখন {ev.multiplier_active}x আর্লি বার্ড বুস্ট চালু আছে।")
        else:
            rec = "wait"
            reasons_en.append(f"Current boost is only {ev.multiplier_active}x; next round Day 1 resets higher.")
            reasons_bn.append(f"এখন বুস্ট মাত্র {ev.multiplier_active}x; নতুন রাউন্ডের প্রথম দিন বেশি বুস্ট থাকে।")
    elif ev.hours_left is not None and ev.hours_left < 3.0 and ev.event_type == "spot_tournament":
        rec = "wait"
        reasons_en.append("Under 3h left; competition spike can compress per-1,000 share.")
        reasons_bn.append("মাত্র ৩ ঘণ্টার কম বাকি; শেষ মুহূর্তে ভলিউম বাড়লে শেয়ার কমতে পারে।")
    elif ev.per_1000_usdt is not None and ev.per_1000_usdt >= Decimal("2.0"):
        rec = "join_now"
        reasons_en.append(f"Current per-1,000 value is {_fmt_usdt_approx(ev.per_1000_usdt)}.")
        reasons_bn.append(f"বর্তমান প্রতি ১,০০০ ভলিউম ভ্যালু {_fmt_usdt_approx(ev.per_1000_usdt)}।")
    elif len(ev.lb_snapshots) >= 2:
        rec = "join_now" if ev.profitability_score >= 5.0 else "wait"
        reasons_en.append("Based on recent ranked count trend in bot snapshots.")
        reasons_bn.append("বটের সাম্প্রতিক র‍্যাংক ট্রেন্ড অনুযায়ী হিসাব করা হয়েছে।")
    else:
        rec = "unclear"
        reasons_en.append("Timing edge is unclear because historical trend data is insufficient.")
        reasons_bn.append("পর্যাপ্ত ঐতিহাসিক ডাটা না থাকায় সময়ের সুবিধা নিশ্চিতভাবে বলা যাচ্ছে না।")

    labels = {
        "join_now": ("Join now", "এখনই join করো"),
        "wait": ("Wait / watch first", "অপেক্ষা করো"),
        "skip": ("Skip", "বাদ দাও"),
        "unclear": ("Timing unclear", "নিশ্চিত বলা যাচ্ছে না"),
    }
    lbl_en, lbl_bn = labels.get(rec, labels["unclear"])
    return {
        "decision_code": rec,
        "decision_en": lbl_en,
        "decision_bn": lbl_bn,
        "reason_en": " ".join(reasons_en),
        "reason_bn": " ".join(reasons_bn),
    }


def explain_event_change(ev: AdvisorEventFact, *, lang: str = "en") -> dict[str, str]:
    """Compare latest stored snapshot against earlier snapshots without inventing trends (Section 11.9)."""
    snaps = ev.lb_snapshots or []
    if len(snaps) < 2:
        return {
            "has_history": "no",
            "summary_en": f"Historical snapshots for {ev.short_title_en} are not stored for that earlier window yet.",
            "summary_bn": f"{ev.short_title_bn}-এর আগের সময়ের তুলনামূলক ডাটা এখনও বটে সংরক্ষিত নেই।",
        }
    cur = snaps[0]
    prev = snaps[1]
    c_p = int(cur.get("total_participants") or 0)
    p_p = int(prev.get("total_participants") or 0)
    delta_p = c_p - p_p
    c_v = _to_dec(cur.get("total_volume"))
    p_v = _to_dec(prev.get("total_volume"))
    vol_note_en = ""
    vol_note_bn = ""
    if c_v is not None and p_v is not None and p_v > 0:
        dv = c_v - p_v
        vol_note_en = f" and tracked volume moved by ${dv:,.0f}"
        vol_note_bn = f" এবং মোট ভলিউম ${dv:,.0f} পরিবর্তন হয়েছে"
    sign = "+" if delta_p >= 0 else ""
    return {
        "has_history": "yes",
        "summary_en": (
            f"Ranked participants changed by {sign}{delta_p} (from at least {p_p:,} to at least {c_p:,}){vol_note_en} "
            f"while the prize pool ({ev.prize_pool_text}) stayed fixed."
        ),
        "summary_bn": (
            f"র‍্যাংক হওয়া অংশগ্রহণকারী {sign}{delta_p} জন বদলেছে (কমপক্ষে {p_p:,} থেকে কমপক্ষে {c_p:,}){vol_note_bn}, "
            f"কিন্তু প্রাইজ পুল ({ev.prize_pool_text}) অপরিবর্তিত ছিল।"
        ),
    }


def build_personal_plan(
    snapshot: AdvisorSnapshot,
    *,
    profile: dict[str, Any] | None = None,
    watches: list[dict[str, Any]] | None = None,
    my_events: list[dict[str, Any]] | None = None,
    lang: str = "en",
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Sequence actionable Dhaka-dated steps from profile, my-events, watches, and snapshot (Section 11.6)."""
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    steps_en: list[str] = []
    steps_bn: list[str] = []
    ending_soon = rank_events(snapshot, mode="ending_soon", profile=profile, limit=2)
    top_ev = rank_events(snapshot, mode="most_profitable", profile=profile, limit=2)

    for ev in ending_soon:
        dt_s = format_dhaka_event_datetime(ev.end_at, "en")
        dt_s_bn = format_dhaka_event_datetime(ev.end_at, "bn")
        steps_en.append(f"Finish or verify entry for {ev.title_for('en')} before {dt_s} Dhaka ({ev.time_left_en}).")
        steps_bn.append(f"{ev.title_for('bn')}-এর কাজ {dt_s_bn} Dhaka-র আগে শেষ করো ({ev.time_left_bn} বাকি)।")

    for ev in top_ev:
        if len(steps_en) >= 3:
            break
        t_en = ev.title_for("en")
        if any(t_en in s for s in steps_en):
            continue
        steps_en.append(f"Evaluate {t_en} ({ev.reward_basis_text('en')}).")
        steps_bn.append(f"{ev.title_for('bn')} দেখো ({ev.reward_basis_text('bn')})।")

    for me in (my_events or [])[:2]:
        ev_obj = snapshot.by_id.get(str(me.get("event_id")))
        if ev_obj and ev_obj.claim_deadline:
            steps_en.append(f"Claim reminder: {ev_obj.title_for('en')} before {format_dhaka_event_datetime(ev_obj.claim_deadline, 'en')} Dhaka.")
            steps_bn.append(f"Claim রিমাইন্ডার: {ev_obj.title_for('bn')} {format_dhaka_event_datetime(ev_obj.claim_deadline, 'bn')} Dhaka-র আগে ক্লেইম করো।")

    if not steps_en:
        steps_en.append("Check running Internal Spot and Web3 opportunities in the menu.")
        steps_bn.append("মেনু থেকে চলমান Internal Spot এবং Web3 ইভেন্টগুলো দেখো।")

    watch_out_en = "Verify official registration (Join Now) before trading." if not watches else f"You have {len(watches)} active watched event alert(s)."
    watch_out_bn = "ট্রেড করার আগে অফিসিয়াল পেজে Join Now চাপতে ভুলবে না।" if not watches else f"তোমার {len(watches)}টি event watch চালু আছে।"

    return {
        "date_dhaka": format_dhaka_time_short(now_dt),
        "steps_en": steps_en[:3],
        "steps_bn": steps_bn[:3],
        "watch_out_en": watch_out_en,
        "watch_out_bn": watch_out_bn,
    }


def extract_chart_query_and_interval(raw_text: str) -> tuple[str | None, str]:
    """Parse token hint and kline interval ('15m'|'1h'|'4h'|'1d') from BN/EN/Banglish chart query."""
    txt = (raw_text or "").strip().translate(str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789"))
    low = txt.lower()
    interval = "1h"  # Exact default Tools > Chart interval
    if re.search(r"\b15m\b|15\s*(?:min|minit|minute)|১৫\s*মিনিট", low):
        interval = "15m"
    elif re.search(r"\b4h\b|4\s*(?:hour|ghonta|ghontar)|৪\s*ঘণ্টা", low):
        interval = "4h"
    elif re.search(r"\b1d\b|\bdaily\b|1\s*(?:day|din|diner)|দিনের\s*chart|দিন(?:ের)?\s*চার্ট", low):
        interval = "1d"
    elif re.search(r"\b1h\b|\bhourly\b|1\s*(?:hour|ghonta|ghontar)|ঘণ্টার\s*chart", low):
        interval = "1h"

    # Strip boilerplate chart & Banglish words to isolate the token query
    stripped = re.sub(
        r"(?i)\b(?:what|whats|is|are|check|tell|about|show|give|get|send|me|please|plz|the|a|chart|charrt|graph|candlestick|kline|price|for|of|with|"
        r"15m|1h|4h|1d|15|1|4|daily|hourly|minit|minute|ghontar|ghonta|diner|din|er|ar|ta|te|ke|dao|dekhao|dekhi|dekhbo|kemon|"
        r"oitar|etar|otai|sheitar|seitar|bhai|ektu|ekta|amar|ki|koto|ekhon|dam)\b|"
        r"(?:চার্ট|দেখাও|দেখি|দাও|কেমন|ওটার|এটার|সেটার|একটু|ভাই|এর|-এর|-র|টা|ঘণ্টার|দিনের|১৫\s*মিনিট(?:ের)?|৪\s*ঘণ্টার)",
        " ",
        txt,
    )
    cleaned = re.sub(r"\s+", " ", stripped).strip(" ?.,!:-")
    return (cleaned or None), interval


async def resolve_advisor_chart_and_quote(
    market_data: Any | None,
    *,
    raw_query: str | None,
    session_token: dict[str, Any] | None = None,
    lang: str = "en",
) -> dict[str, Any]:
    """Reuse Tools > Chart universal registry + off-loop PNG renderer + quote/listing resolver (Section 12.6)."""
    if market_data is None:
        return {"status": "unavailable", "interval": "1h"}

    q_str, interval = extract_chart_query_and_interval(raw_query or "")
    chosen_tok: dict[str, Any] | None = None

    # Follow-up without explicit token name resolves against open-session token
    if not q_str and session_token:
        chosen_tok = session_token
    elif not q_str:
        sr = await market_data.search_tokens_unified("", feature="tools_chart", limit=4)
        return {
            "status": "clarify_missing",
            "interval": interval,
            "candidates": list(sr.defaults[:3]),
        }
    else:
        sr = await market_data.search_tokens_unified(q_str, feature="tools_chart", limit=5)
        if sr.kind == "disambiguate" and len(sr.matches) > 1:
            return {
                "status": "clarify_ambiguous",
                "query": q_str,
                "interval": interval,
                "candidates": list(sr.matches[:4]),
            }
        if sr.matches:
            chosen_tok = sr.matches[0]
        elif sr.suggestions:
            return {
                "status": "clarify_ambiguous",
                "query": q_str,
                "interval": interval,
                "candidates": list(sr.suggestions[:3]),
            }
        else:
            return {"status": "not_found", "query": q_str, "interval": interval}

    quote = await market_data.get_universal_quote(chosen_tok)
    png_bytes, klines, kl_dt, kl_stale = await market_data.get_chart_png(chosen_tok, interval)

    sym = str(chosen_tok.get("symbol") or "").upper()
    name = str(chosen_tok.get("name") or sym)
    snap_reg = getattr(market_data, "_registry_snapshot", None)
    a_state, s_state = resolve_token_listing_states(chosen_tok, snapshot=snap_reg)
    listing_lines = format_listing_lines(a_state, s_state, lang)

    p_dec = _to_dec((quote or {}).get("price"))
    chg_24 = _to_dec((quote or {}).get("percent_change_24h"))
    venue_raw = str((quote or {}).get("source") or (klines[-1].get("venue") if klines else "") or "")
    venue_disp = VENUE_DISPLAY_LABELS.get(venue_raw, venue_raw) or ("Binance" if not venue_raw else venue_raw)

    # Kline summary stats for grounded follow-ups ("কেন নামছে?")
    kline_stats: dict[str, Any] = {}
    if klines:
        first_o = _to_dec(klines[0].get("open"))
        last_c = _to_dec(klines[-1].get("close"))
        hi_v = max((_to_dec(k.get("high")) or Decimal("0")) for k in klines)
        lo_v = min((_to_dec(k.get("low")) or Decimal("0")) for k in klines)
        vol_sum = sum((_to_dec(k.get("quote_volume")) or Decimal("0")) for k in klines)
        pct = ((last_c - first_o) / first_o * Decimal("100")) if (first_o and last_c and first_o > 0) else None
        kline_stats = {
            "bars": len(klines),
            "first_open": str(first_o) if first_o else None,
            "last_close": str(last_c) if last_c else None,
            "high": str(hi_v),
            "low": str(lo_v),
            "change_pct": f"{pct:+.2f}%" if pct is not None else None,
            "quote_volume": str(vol_sum.quantize(Decimal("0.01"))),
        }

    return {
        "status": "ok" if png_bytes else "no_klines",
        "token": chosen_tok,
        "symbol": sym,
        "name": name,
        "interval": interval,
        "png_bytes": png_bytes,
        "price": p_dec,
        "price_unavailable": p_dec is None,
        "is_stable": is_stablecoin_token(sym),
        "change_24h": chg_24,
        "listing_lines": listing_lines,
        "venue": venue_disp,
        "data_time_dhaka": format_dhaka_as_of(kl_dt or (quote or {}).get("fetched_at") or datetime.now(timezone.utc), lang),
        "stale": bool(kl_stale),
        "kline_stats": kline_stats,
    }
