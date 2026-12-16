"""Spot Trading Tournament (Binance Internal ONLY) Reward Calculator — pure Decimal math & locked card."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.checkers.leaderboard import (
    extract_proportional_tier,
    get_cached_after_1000_stats,
)
from bot.formatting import (
    _is_fresh_non_stable_price_quote,
    escape,
    extract_short_event_label,
    format_cap_value_only,
    format_decimal,
    format_dhaka_time_short,
    format_per_1000_value_only,
    format_price_unavailable_line,
    format_reward_estimate,
    format_usd_amount,
    format_usd_value,
    parse_alpha_multiplier_steps,
)
from bot.i18n import normalize_lang
from bot.services.prices import TokenPriceQuote, is_stablecoin_token

MAX_CALCULATOR_VOLUME_USD = Decimal("100000000000")  # $100B upper sanity bound
CALCULATOR_SESSION_TTL_SECONDS = 300  # 5 minutes idle -> returns user to Spot event

_BN_TO_ASCII_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
_MIN_VOL_RE = re.compile(r"\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)")
_VOL_INPUT_RE = re.compile(r"^\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:USDT?|USD)?\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class SpotCalculatorContext:
    """Verified after-Top-1,000 inputs from stored snapshot/detail (zero live upstream fetch)."""

    rate_per_1000: Decimal
    proportional_pool: Decimal
    after_1000_total_volume: Decimal
    after_1000_count: int
    token: str
    cap_per_user: Decimal
    min_volume_usd: Decimal
    leaderboard_updated_at: datetime | None
    is_ended: bool


@dataclass(frozen=True)
class SpotCalculationResult:
    """Pure Decimal reward calculation output."""

    user_volume_usd: Decimal
    uncapped_token: Decimal
    capped_token: Decimal
    actual_token: Decimal
    cap_volume_usd: Decimal
    is_below_min: bool
    is_cap_hit: bool
    more_for_min_usd: Decimal
    more_for_cap_usd: Decimal | None


def parse_calculator_volume_usd(raw: str | None) -> tuple[Decimal | None, str | None]:
    """Parse user volume input in USD (accepts ASCII/Bengali digits, commas, optional $ / USD).

    Returns (Decimal, None) on valid input, or (None, reason_code) on invalid input.
    """
    if raw is None:
        return None, "empty"
    cleaned = str(raw).strip().translate(_BN_TO_ASCII_DIGITS)
    if not cleaned:
        return None, "empty"
    if cleaned.startswith("-"):
        return None, "non_positive"

    m = _VOL_INPUT_RE.match(cleaned)
    if not m:
        return None, "invalid_format"

    num_str = m.group(1).replace(",", "")
    try:
        dec = Decimal(num_str)
    except (InvalidOperation, ValueError):
        return None, "invalid_format"

    if not dec.is_finite():
        return None, "invalid_format"
    if dec <= 0:
        return None, "non_positive"
    if dec > MAX_CALCULATOR_VOLUME_USD:
        return None, "too_large"
    return dec, None


def parse_min_volume_usd(detail: dict[str, Any] | None) -> Decimal | None:
    """Extract positive Decimal minimum volume in USD from Spot detail extra_json."""
    if not detail:
        return None
    extra = detail.get("extra_json") or {}
    raw_min = extra.get("min_volume")
    if raw_min is None:
        return None
    s = str(raw_min).strip().translate(_BN_TO_ASCII_DIGITS)
    m = _MIN_VOL_RE.search(s)
    if not m:
        return None
    try:
        dec = Decimal(m.group(1).replace(",", ""))
        return dec if dec.is_finite() and dec > 0 else None
    except (InvalidOperation, ValueError):
        return None


def extract_spot_calculator_context(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    snapshot: dict[str, Any] | None,
) -> tuple[SpotCalculatorContext | None, str]:
    """Validate that this Spot event has complete after-Top-1,000 data for reward calculation.

    NEVER uses total event volume. Strictly Spot Trading Tournament (Internal) ONLY.
    Returns (SpotCalculatorContext, 'ready') or (None, reason_code).
    """
    if not event or event.get("event_type") != "spot_tournament":
        return None, "not_spot"

    is_ended = str(event.get("status") or "").lower() == "ended"
    after_stats = get_cached_after_1000_stats(snapshot, detail, event)
    if after_stats is None or after_stats.get("status") == "under_1000":
        return None, ("ended_no_data" if is_ended else "not_ready")

    after_vol = after_stats.get("after_1000_total_volume")
    rate = after_stats.get("reward_per_1000")
    pool_from_tier, tok_from_tier, cap_from_tier = extract_proportional_tier(detail or {}, event)
    pool = after_stats.get("proportional_pool") if after_stats.get("proportional_pool") is not None else pool_from_tier
    cap = after_stats.get("cap_per_user") if after_stats.get("cap_per_user") is not None else cap_from_tier
    token = str(after_stats.get("token") or tok_from_tier or "").strip()
    min_vol = parse_min_volume_usd(detail)

    if (
        after_vol is None
        or rate is None
        or pool is None
        or cap is None
        or min_vol is None
        or not token
    ):
        return None, ("ended_no_data" if is_ended else "not_ready")

    try:
        after_vol_dec = after_vol if isinstance(after_vol, Decimal) else Decimal(str(after_vol))
        rate_dec = rate if isinstance(rate, Decimal) else Decimal(str(rate))
        pool_dec = pool if isinstance(pool, Decimal) else Decimal(str(pool))
        cap_dec = cap if isinstance(cap, Decimal) else Decimal(str(cap))
    except (InvalidOperation, ValueError, TypeError):
        return None, ("ended_no_data" if is_ended else "not_ready")

    if (
        not after_vol_dec.is_finite()
        or not rate_dec.is_finite()
        or not pool_dec.is_finite()
        or not cap_dec.is_finite()
        or not min_vol.is_finite()
        or after_vol_dec <= 0
        or rate_dec <= 0
        or pool_dec <= 0
        or cap_dec <= 0
        or min_vol <= 0
    ):
        return None, ("ended_no_data" if is_ended else "not_ready")

    lb_ts = after_stats.get("leaderboard_updated_at") or (
        snapshot.get("fetched_at") if snapshot else None
    )
    return (
        SpotCalculatorContext(
            rate_per_1000=rate_dec,
            proportional_pool=pool_dec,
            after_1000_total_volume=after_vol_dec,
            after_1000_count=int(after_stats.get("after_1000_count") or 0),
            token=token,
            cap_per_user=cap_dec,
            min_volume_usd=min_vol,
            leaderboard_updated_at=lb_ts,
            is_ended=is_ended,
        ),
        "ready",
    )


def calculate_spot_reward(
    ctx: SpotCalculatorContext, user_volume_usd: Decimal
) -> SpotCalculationResult:
    """Execute the locked owner-specified Decimal calculation using ONLY after-Top-1,000 rate."""
    if ctx.rate_per_1000 <= 0 or not ctx.rate_per_1000.is_finite():
        raise ValueError("SpotCalculatorContext.rate_per_1000 must be positive")
    if user_volume_usd < 0 or not user_volume_usd.is_finite():
        raise ValueError("user_volume_usd must be non-negative")
    uncapped = (user_volume_usd / Decimal("1000")) * ctx.rate_per_1000
    capped = min(uncapped, ctx.cap_per_user)
    cap_vol = (ctx.cap_per_user / ctx.rate_per_1000) * Decimal("1000")

    is_below_min = user_volume_usd < ctx.min_volume_usd
    actual = Decimal("0") if is_below_min else capped
    is_cap_hit = (not is_below_min) and (uncapped >= ctx.cap_per_user)
    more_for_min = (ctx.min_volume_usd - user_volume_usd) if is_below_min else Decimal("0")
    more_for_cap = (
        (cap_vol - user_volume_usd)
        if (is_below_min and cap_vol > ctx.min_volume_usd)
        else None
    )

    return SpotCalculationResult(
        user_volume_usd=user_volume_usd,
        uncapped_token=uncapped,
        capped_token=capped,
        actual_token=actual,
        cap_volume_usd=cap_vol,
        is_below_min=is_below_min,
        is_cap_hit=is_cap_hit,
        more_for_min_usd=more_for_min,
        more_for_cap_usd=more_for_cap,
    )


def _format_rate_token_only(rate_per_1000: Decimal, token: str, price_quote: TokenPriceQuote | None) -> str:
    if is_stablecoin_token(token) or (price_quote is not None and price_quote.is_stable):
        return f"~{format_usd_value(rate_per_1000)}"
    return f"~{format_reward_estimate(rate_per_1000)} {token}"


def render_spot_calculator_result(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    ctx: SpotCalculatorContext,
    res: SpotCalculationResult,
    lang: str,
    *,
    price_quote: TokenPriceQuote | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Render the locked Reward Calculator result card (BN + EN, identical blank-line grouping)."""
    norm = normalize_lang(lang)
    short_label = escape(extract_short_event_label(detail, event))
    vol_str = escape(format_usd_amount(res.user_volume_usd))

    final_suffix = ""
    if ctx.is_ended:
        final_suffix = " (চূড়ান্ত স্ন্যাপশট)" if norm == "bn" else " (Final snapshot)"

    # Group 1: Header + Event/Volume
    if norm == "bn":
        group1 = [
            "🧮 <b>তোমার আনুমানিক Reward</b>",
            f"{short_label}{final_suffix} · Volume: {vol_str}",
        ]
    else:
        group1 = [
            "🧮 <b>Your Estimated Reward</b>",
            f"{short_label}{final_suffix} · Volume: {vol_str}",
        ]

    # Group 2: Reward result (below min / cap hit / cap not hit)
    is_stable = is_stablecoin_token(ctx.token) or (
        price_quote is not None and price_quote.is_stable
    )
    cap_val = escape(
        format_cap_value_only(ctx.cap_per_user, ctx.token, price_quote=price_quote)
    )

    group2: list[str] = []
    if res.is_below_min:
        zero_disp = "$0" if is_stable else f"0 {escape(ctx.token)}"
        min_str = escape(format_decimal(ctx.min_volume_usd))
        more_min_str = escape(format_usd_amount(res.more_for_min_usd))
        if norm == "bn":
            group2.append(f"🎁 <b>{zero_disp}</b>")
            group2.append(f"❌ সর্বনিম্ন {min_str} USD লাগবে, এখনো reward-এর যোগ্য হওনি")
            group2.append(f"➕ সর্বনিম্ন পূরণ করতে আরও লাগবে: <b>{more_min_str}</b>")
            if res.more_for_cap_usd is not None:
                cap_vol_str = escape(format_usd_amount(res.cap_volume_usd))
                more_cap_str = escape(format_usd_amount(res.more_for_cap_usd))
                group2.append(
                    f"🔒 Cap-এ পৌঁছাতে মোট volume ~<b>{cap_vol_str}</b> (আরও লাগবে <b>{more_cap_str}</b>)"
                )
        else:
            group2.append(f"🎁 <b>{zero_disp}</b>")
            group2.append(
                f"❌ Minimum {min_str} USD required — not eligible for rewards yet"
            )
            group2.append(f"➕ Volume needed for minimum: <b>{more_min_str}</b> more")
            if res.more_for_cap_usd is not None:
                cap_vol_str = escape(format_usd_amount(res.cap_volume_usd))
                more_cap_str = escape(format_usd_amount(res.more_for_cap_usd))
                group2.append(
                    f"🔒 To reach cap: ~<b>{cap_vol_str}</b> total volume (<b>{more_cap_str}</b> more)"
                )
    else:
        uncapped_val = escape(
            format_per_1000_value_only(
                res.uncapped_token, ctx.token, price_quote=price_quote
            )
        )
        group2.append(f"🎁 <b>{uncapped_val}</b>")
        if res.is_cap_hit:
            if norm == "bn":
                group2.append(f"🔒 Cap: {cap_val} — তুমি cap-এ পৌঁছে গেছো")
                group2.append(f"মানে আসল reward হবে <b>{cap_val}</b>")
            else:
                group2.append(f"🔒 Cap: {cap_val} — you reached the cap")
                group2.append(f"Actual reward will be <b>{cap_val}</b>")
        else:
            group2.append(f"🔒 Cap: {cap_val}")

    # Group 3: Current rate, leaderboard time & honest disclaimer (zero profit promises)
    rate_str = escape(_format_rate_token_only(ctx.rate_per_1000, ctx.token, price_quote))
    group3: list[str] = []
    if (
        show_price_unavailable
        and not is_stable
        and not res.is_below_min
        and not _is_fresh_non_stable_price_quote(price_quote, ctx.token)
    ):
        group3.append(format_price_unavailable_line(ctx.token, norm))
    if norm == "bn":
        group3.append(f"📈 বর্তমান হিসাব: প্রতি 1,000 volume-এ {rate_str}")
        if ctx.leaderboard_updated_at is not None:
            lb_t = escape(format_dhaka_time_short(ctx.leaderboard_updated_at, "bn"))
            group3.append(f"🕐 লিডারবোর্ড: {lb_t}")
        if ctx.is_ended:
            group3.append("⚠️ চূড়ান্ত leaderboard স্ন্যাপশটের আনুমানিক হিসাব — এটি কোনো গ্যারান্টি নয়")
        else:
            group3.append("⚠️ এটা আনুমানিক — leaderboard বদলালে হিসাবও বদলাবে")
    else:
        group3.append(f"📈 Current rate: {rate_str} per 1,000 volume")
        if ctx.leaderboard_updated_at is not None:
            lb_t = escape(format_dhaka_time_short(ctx.leaderboard_updated_at, "en"))
            group3.append(f"🕐 Leaderboard: {lb_t}")
        if ctx.is_ended:
            group3.append("⚠️ Estimate from the final leaderboard snapshot — not a guarantee")
        else:
            group3.append("⚠️ Estimate only — changes as the leaderboard updates, not a guarantee")

    # Sanity check: ensure fresh price helper imported & respected
    _ = _is_fresh_non_stable_price_quote
    return "\n\n".join("\n".join(g) for g in (group1, group2, group3))


# ------------------------------------------------------------------
# Alpha Trading Competition Effective Volume Calculator (pure Decimal)
# ------------------------------------------------------------------
_ALPHA_CALC_DAY_RE = re.compile(
    r"^(?:days?\s+)?(\d+)(?:\s*[-–—]\s*(?:days?\s+)?(\d+))?$",
    re.IGNORECASE,
)
_ALPHA_CALC_CAP_RE = re.compile(
    r"\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:USDT?|USDC|USD|BUSD)?\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class AlphaDaySpan:
    """Single Early Bird day span parsed from announcement schedule."""

    start_day: int
    end_day: int | None
    multiplier: Decimal
    multiplier_label: str
    kind: str = "days"  # "days" | "day_plus" | "thereafter"


@dataclass(frozen=True)
class AlphaCalculatorContext:
    """Verified Alpha Trading parameters for Effective Volume calculation."""

    token: str
    day_spans: tuple[AlphaDaySpan, ...]
    rising_boost_rate: Decimal | None  # e.g. Decimal("0.2") for 1.2x boost
    rising_boost_label: str | None     # e.g. "1.2x"
    rising_cap_usd: Decimal | None     # None if announcement did not publish numeric cap


@dataclass(frozen=True)
class AlphaVolumeResult:
    """Pure Decimal output for Alpha Trading Effective Volume estimate."""

    actual_volume_usd: Decimal
    day_number: int
    early_bird_multiplier: Decimal
    early_bird_label: str
    is_rising_trader: bool
    base_effective_usd: Decimal
    boost_component_usd: Decimal
    total_effective_usd: Decimal
    cap_unknown: bool
    min_effective_usd: Decimal
    max_effective_usd: Decimal
    rising_cap_usd: Decimal | None


def _fmt_mult_clean(dec: Decimal) -> str:
    if dec == dec.to_integral_value():
        return f"{int(dec)}x"
    s = format(dec.normalize(), "f").rstrip("0").rstrip(".")
    return f"{s}x"


def parse_alpha_early_bird_spans(
    rows: list[Any] | None,
) -> list[AlphaDaySpan]:
    """Parse & merge contiguous Early Bird multiplier rows using the shared full schedule parser."""
    if not rows:
        return []
    steps, ok = parse_alpha_multiplier_steps(rows)
    if ok and steps:
        return [
            AlphaDaySpan(
                start_day=int(s["start_day"]),
                end_day=int(s["end_day"]) if s["end_day"] is not None else None,
                multiplier=s["multiplier"],
                multiplier_label=s["multiplier_str"],
                kind=str(s["kind"]),
            )
            for s in steps
        ]
    # Fallback: skip unparsable rows individually only if partial valid rows exist
    raw_spans: list[tuple[int, int, Decimal, str]] = []
    for item in rows:
        if isinstance(item, dict):
            day_raw = str(item.get("day") or "").strip()
            mult_raw = str(item.get("multiplier") or "").strip()
        else:
            m = re.match(
                r"^(.*?)\s*[:|\-–—]\s*([0-9]+(?:\.[0-9]+)?x)$",
                str(item or "").strip(),
                re.IGNORECASE,
            )
            if not m:
                continue
            day_raw, mult_raw = m.group(1).strip(), m.group(2).strip()
        dm = _ALPHA_CALC_DAY_RE.match(day_raw)
        mm = re.search(r"([0-9]+(?:\.[0-9]+)?)x", mult_raw, re.IGNORECASE)
        if not dm or not mm:
            continue
        try:
            d1 = int(dm.group(1))
            d2 = int(dm.group(2)) if dm.group(2) else d1
            m_dec = Decimal(mm.group(1))
        except (ValueError, InvalidOperation):
            continue
        if d1 >= 1 and d1 <= d2 and m_dec.is_finite() and m_dec > 0:
            raw_spans.append((d1, d2, m_dec, _fmt_mult_clean(m_dec)))

    raw_spans.sort(key=lambda x: (x[0], x[1]))
    merged: list[AlphaDaySpan] = []
    for d1, d2, m_dec, m_lbl in raw_spans:
        if merged and merged[-1].multiplier == m_dec and merged[-1].end_day is not None and d1 == merged[-1].end_day + 1:
            prev = merged[-1]
            merged[-1] = AlphaDaySpan(
                start_day=prev.start_day,
                end_day=d2,
                multiplier=m_dec,
                multiplier_label=prev.multiplier_label,
            )
        else:
            merged.append(
                AlphaDaySpan(
                    start_day=d1,
                    end_day=d2,
                    multiplier=m_dec,
                    multiplier_label=m_lbl,
                )
            )
    return merged


def extract_alpha_calculator_context(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
) -> AlphaCalculatorContext | None:
    """Build Alpha Effective Volume Calculator inputs strictly from parsed event data."""
    if not event or event.get("event_type") != "alpha_trading":
        return None
    det = detail or {}
    extra = det.get("extra_json") or {}
    tok = str(extra.get("token") or event.get("prize_token") or "Alpha").strip().upper()
    spans = tuple(parse_alpha_early_bird_spans(extra.get("early_bird_multipliers")))

    # Resolve Rising Trader boost rate (e.g. '1.2x' -> +0.2 extra boost component)
    boost_rate: Decimal | None = None
    boost_lbl: str | None = None
    raw_mult = extra.get("rising_trader_multiplier") or ""
    if not raw_mult and extra.get("rising_trader_boost"):
        mm = re.search(
            r"([0-9]+(?:\.[0-9]+)?)x", str(extra["rising_trader_boost"]), re.IGNORECASE
        )
        if mm:
            raw_mult = f"{mm.group(1)}x"
    if raw_mult:
        mm = re.search(r"([0-9]+(?:\.[0-9]+)?)x", str(raw_mult), re.IGNORECASE)
        if mm:
            try:
                m_dec = Decimal(mm.group(1))
                if m_dec > Decimal("1"):
                    boost_rate = m_dec - Decimal("1")
                    boost_lbl = _fmt_mult_clean(m_dec)
                elif m_dec > Decimal("0"):
                    boost_rate = m_dec
                    boost_lbl = _fmt_mult_clean(Decimal("1") + m_dec)
            except InvalidOperation:
                pass

    # Resolve numeric Rising Trader USD cap ONLY if published in announcement
    cap_usd: Decimal | None = None
    raw_cap = extra.get("rising_trader_cap")
    if raw_cap:
        cm = _ALPHA_CALC_CAP_RE.search(str(raw_cap).strip())
        if cm:
            try:
                c_dec = Decimal(cm.group(1).replace(",", ""))
                if c_dec > 0:
                    cap_usd = c_dec
            except InvalidOperation:
                pass

    return AlphaCalculatorContext(
        token=tok,
        day_spans=spans,
        rising_boost_rate=boost_rate,
        rising_boost_label=boost_lbl,
        rising_cap_usd=cap_usd,
    )


def calculate_alpha_effective_volume_single(
    ctx: AlphaCalculatorContext,
    actual_volume_usd: Decimal,
    day_number: int,
    is_rising_trader: bool,
) -> AlphaVolumeResult:
    """Compute Effective Trading Volume per official Binance Alpha formula (pure Decimal).

    Formula:
      Effective Volume = actual * early_bird(day) + min(actual, rising_cap) * boost_rate
    If Rising Trader cap is unknown, returns honest [without_boost, with_full_boost] range.
    """
    if actual_volume_usd < 0 or not actual_volume_usd.is_finite():
        raise ValueError("actual_volume_usd must be non-negative")
    eb_mult = Decimal("1")
    eb_lbl: str | None = None
    for span in ctx.day_spans:
        if span.end_day is not None:
            if span.start_day <= int(day_number) <= span.end_day:
                eb_mult = span.multiplier
                eb_lbl = span.multiplier_label
                break
        elif int(day_number) >= span.start_day:
            eb_mult = span.multiplier
            eb_lbl = span.multiplier_label
            break
    eff_eb_lbl = eb_lbl or _fmt_mult_clean(eb_mult)

    base_eff = actual_volume_usd * eb_mult
    if not is_rising_trader or ctx.rising_boost_rate is None:
        return AlphaVolumeResult(
            actual_volume_usd=actual_volume_usd,
            day_number=int(day_number),
            early_bird_multiplier=eb_mult,
            early_bird_label=eff_eb_lbl,
            is_rising_trader=False,
            base_effective_usd=base_eff,
            boost_component_usd=Decimal("0"),
            total_effective_usd=base_eff,
            cap_unknown=False,
            min_effective_usd=base_eff,
            max_effective_usd=base_eff,
            rising_cap_usd=ctx.rising_cap_usd,
        )

    if ctx.rising_cap_usd is not None:
        boosted_base = min(actual_volume_usd, ctx.rising_cap_usd)
        boost_comp = boosted_base * ctx.rising_boost_rate
        total_eff = base_eff + boost_comp
        return AlphaVolumeResult(
            actual_volume_usd=actual_volume_usd,
            day_number=int(day_number),
            early_bird_multiplier=eb_mult,
            early_bird_label=eff_eb_lbl,
            is_rising_trader=True,
            base_effective_usd=base_eff,
            boost_component_usd=boost_comp,
            total_effective_usd=total_eff,
            cap_unknown=False,
            min_effective_usd=total_eff,
            max_effective_usd=total_eff,
            rising_cap_usd=ctx.rising_cap_usd,
        )

    # Cap unknown -> honest range [base_eff (no boost), base_eff + actual * boost_rate]
    max_boost = actual_volume_usd * ctx.rising_boost_rate
    max_eff = base_eff + max_boost
    return AlphaVolumeResult(
        actual_volume_usd=actual_volume_usd,
        day_number=int(day_number),
        early_bird_multiplier=eb_mult,
        early_bird_label=eff_eb_lbl,
        is_rising_trader=True,
        base_effective_usd=base_eff,
        boost_component_usd=max_boost,
        total_effective_usd=max_eff,
        cap_unknown=True,
        min_effective_usd=base_eff,
        max_effective_usd=max_eff,
        rising_cap_usd=None,
    )


def render_alpha_volume_result(
    ctx: AlphaCalculatorContext,
    res: AlphaVolumeResult,
    lang: str,
    *,
    day_label: str | None = None,
) -> str:
    """Render Alpha Trading Effective Volume estimate card (BN + EN, zero rank/cutoff promises)."""
    norm = normalize_lang(lang)
    act_str = escape(format_usd_amount(res.actual_volume_usd))
    base_str = escape(format_usd_amount(res.base_effective_usd))
    day_disp = escape(day_label or (f"দিন {res.day_number}" if norm == "bn" else f"Day {res.day_number}"))

    if norm == "bn":
        group1 = [
            f"⚖️ <b>আনুমানিক ইফেক্টিভ ভলিউম — {escape(ctx.token)}</b>",
            f"💵 আসল কেনার volume: <b>{act_str}</b> · {day_disp} (<b>{escape(res.early_bird_label)}</b>)",
        ]
    else:
        group1 = [
            f"⚖️ <b>Estimated Effective Volume — {escape(ctx.token)}</b>",
            f"💵 Actual purchase volume: <b>{act_str}</b> · {day_disp} (<b>{escape(res.early_bird_label)}</b>)",
        ]

    group2: list[str] = []
    if res.is_rising_trader and res.cap_unknown:
        min_s = escape(format_usd_amount(res.min_effective_usd))
        max_s = escape(format_usd_amount(res.max_effective_usd))
        boost_s = escape(format_usd_amount(res.boost_component_usd))
        if norm == "bn":
            group2.append(f"📊 Early Bird হিসাব: <b>{base_str}</b>")
            group2.append(
                f"🌟 Rising Trader boost ({escape(ctx.rising_boost_label or '1.2x')}): সর্বোচ্চ +<b>{boost_s}</b> (cap ঘোষিত নয়)"
            )
            group2.append(f"✅ আনুমানিক রেঞ্জ: <b>{min_s} – {max_s}</b>")
        else:
            group2.append(f"📊 Early Bird base: <b>{base_str}</b>")
            group2.append(
                f"🌟 Rising Trader boost ({escape(ctx.rising_boost_label or '1.2x')}): up to +<b>{boost_s}</b> (cap not published)"
            )
            group2.append(f"✅ Estimated range: <b>{min_s} – {max_s}</b>")
    elif res.is_rising_trader:
        boost_s = escape(format_usd_amount(res.boost_component_usd))
        tot_s = escape(format_usd_amount(res.total_effective_usd))
        cap_s = escape(format_usd_amount(res.rising_cap_usd)) if res.rising_cap_usd else ""
        if norm == "bn":
            group2.append(f"📊 Early Bird হিসাব: <b>{base_str}</b>")
            group2.append(
                f"🌟 Rising Trader boost ({escape(ctx.rising_boost_label or '1.2x')}, cap {cap_s}): +<b>{boost_s}</b>"
            )
            group2.append(f"✅ মোট আনুমানিক ইফেক্টিভ ভলিউম: <b>{tot_s}</b>")
        else:
            group2.append(f"📊 Early Bird base: <b>{base_str}</b>")
            group2.append(
                f"🌟 Rising Trader boost ({escape(ctx.rising_boost_label or '1.2x')}, cap {cap_s}): +<b>{boost_s}</b>"
            )
            group2.append(f"✅ Total estimated effective volume: <b>{tot_s}</b>")
    else:
        tot_s = escape(format_usd_amount(res.total_effective_usd))
        if norm == "bn":
            group2.append(f"✅ মোট আনুমানিক ইফেক্টিভ ভলিউম: <b>{tot_s}</b>")
        else:
            group2.append(f"✅ Total estimated effective volume: <b>{tot_s}</b>")

    if norm == "bn":
        group3 = [
            "⚠️ এটি শুধুমাত্র অফিসিয়াল ফর্মুলা অনুযায়ী আনুমানিক হিসাব — কোনো র‍্যাংক বা Top 2,000 কাটঅফ গ্যারান্টি নয়।",
            "ℹ️ বাইন্যান্স আলফা কাটঅফ প্রকাশ করে না; তোমার র‍্যাংক শুধুমাত্র Binance App-এ দেখা যায়।",
        ]
    else:
        group3 = [
            "⚠️ Estimate only per official formula — no rank or Top 2,000 cutoff promise.",
            "ℹ️ Binance does not publish Alpha cutoffs; your rank is visible only in the Binance App.",
        ]

    return "\n\n".join("\n".join(g) for g in (group1, group2, group3))
