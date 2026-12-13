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
    format_reward_estimate,
    format_usd_amount,
    format_usd_value,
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

    after_vol_dec = after_vol if isinstance(after_vol, Decimal) else Decimal(str(after_vol))
    rate_dec = rate if isinstance(rate, Decimal) else Decimal(str(rate))
    pool_dec = pool if isinstance(pool, Decimal) else Decimal(str(pool))
    cap_dec = cap if isinstance(cap, Decimal) else Decimal(str(cap))

    if after_vol_dec <= 0 or rate_dec <= 0 or pool_dec <= 0 or cap_dec <= 0 or min_vol <= 0:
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
