"""UTC + Asia/Dhaka formatting, money formatting, and 5 distinct event templates (§4)."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from html import escape as _html_escape
from html import unescape as _html_unescape
from typing import Any
from zoneinfo import ZoneInfo

from bot.checkers.leaderboard import (
    extract_proportional_tier,
    get_cached_after_1000_stats,
)
from bot.i18n import normalize_lang, t, to_bn_digits
from bot.security import is_safe_official_binance_url
from bot.services.prices import TokenPriceQuote, is_stablecoin_token

DHAKA_TZ = ZoneInfo("Asia/Dhaka")
TELEGRAM_MAX_LEN = 4096
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SEASON_EXTRACT_RE = re.compile(r"\bSeason\s+(\d+)\b", re.IGNORECASE)
_SEASON_SHORT_RE = re.compile(r"\bS(\d+)\b")


def escape(text: str) -> str:
    """Escape HTML special characters for Telegram ParseMode.HTML (keep apostrophes readable)."""
    return _html_escape(text, quote=False)


def strip_html_to_plain_text(html_text: str) -> str:
    """Strip HTML tags (including <a href='...'>) to clean plain text with zero raw URLs."""
    return _html_unescape(_HTML_TAG_RE.sub("", html_text or "")).strip()


def format_official_hyperlink(
    url: str | None,
    lang: str = "en",
    *,
    with_icon: bool = True,
    label: str | None = None,
) -> str:
    """Render a short Telegram HTML hyperlink for a validated official Binance URL (zero raw URL shown)."""
    norm = normalize_lang(lang)
    eff_label = label or ("অফিসিয়াল Binance লিংক" if norm == "bn" else "Official Binance Link")
    prefix = "📢 " if with_icon else ""
    cleaned = (url or "").strip()
    if cleaned and is_safe_official_binance_url(cleaned):
        safe_href = _html_escape(cleaned, quote=True)
        return f'{prefix}<a href="{safe_href}">{escape(eff_label)}</a>'
    return f"{prefix}{escape(eff_label)}"


def format_dhaka_clock_only(dt: datetime | None, lang: str = "en") -> str:
    """Compact Asia/Dhaka clock without 'Dhaka' suffix (for paired time lines & end dates).

    EN: '09:59', '16:00'
    BN: 'সকাল ৯:৫৯', 'বিকাল ৪:০০'
    """
    norm = normalize_lang(lang)
    if dt is None:
        return t(norm, "not_published")
    dhaka_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    if norm == "bn":
        hour = dhaka_dt.hour
        minute = dhaka_dt.minute
        if 4 <= hour < 6:
            period = "ভোর"
        elif 6 <= hour < 12:
            period = "সকাল"
        elif 12 <= hour < 15:
            period = "দুপুর"
        elif 15 <= hour < 18:
            period = "বিকাল"
        elif 18 <= hour < 20:
            period = "সন্ধ্যা"
        else:
            period = "রাত"
        h12 = hour % 12 or 12
        return f"{period} {to_bn_digits(h12)}:{to_bn_digits(f'{minute:02d}')}"
    return dhaka_dt.strftime("%H:%M")


def format_dhaka_time_short(dt: datetime | None, lang: str = "en") -> str:
    """Compact Asia/Dhaka time for short notification cards.

    EN: '09:59 Dhaka'
    BN: 'সকাল ৯:৫৯ Dhaka'
    """
    norm = normalize_lang(lang)
    if dt is None:
        return t(norm, "not_published")
    return f"{format_dhaka_clock_only(dt, norm)} Dhaka"


def format_dhaka_short_date_time(dt: datetime | None, lang: str = "en") -> str:
    """Short Asia/Dhaka date + clock for Style 1 Spot detail cards.

    EN: '16 Dec, 16:00 Dhaka'
    BN: '16 Dec, বিকাল ৪:০০'
    """
    norm = normalize_lang(lang)
    if dt is None:
        return t(norm, "not_published")
    dhaka_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    date_part = dhaka_dt.strftime("%d %b").lstrip("0")
    clock_part = format_dhaka_clock_only(dt, norm)
    if norm == "bn":
        return f"{date_part}, {clock_part}"
    return f"{date_part}, {clock_part} Dhaka"


def format_dhaka_datetime_compact(dt: datetime | None, lang: str = "en") -> str:
    """Compact Asia/Dhaka date + time (no UTC duplicate).

    EN: '2026-12-17 16:00 Dhaka'
    BN: '2026-12-17 বিকাল ৪:০০ Dhaka'
    """
    norm = normalize_lang(lang)
    if dt is None:
        return t(norm, "not_published")
    dhaka_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    if norm == "bn":
        return f"{dhaka_dt.strftime('%Y-%m-%d')} {format_dhaka_time_short(dt, 'bn')}"
    return dhaka_dt.strftime("%Y-%m-%d %H:%M Dhaka")


def extract_short_spot_title(
    detail: dict[str, Any] | None,
    event: dict[str, Any],
    lang: str = "en",
) -> str:
    """Concise Spot title for the compact Spot card (e.g. 'Spot Season 16', never verbose)."""
    det = detail or {}
    norm = normalize_lang(lang)
    locked = set(event.get("locked_fields") or [])
    if f"{norm}.title" in locked or "title" in locked:
        custom = str(det.get("title") or "").strip()
        if custom:
            if len(custom) > 48:
                custom = custom[:45].rstrip() + "..."
            return custom
    lbl = extract_short_event_label(det, event)
    if _SEASON_EXTRACT_RE.fullmatch(lbl):
        return f"Spot {lbl}"
    raw = str(det.get("short_title") or det.get("title") or "Spot Tournament").strip()
    if ":" in raw and len(raw) > 28:
        raw = raw.split(":", 1)[0].strip()
    if len(raw) > 32:
        raw = raw[:29].rstrip() + "..."
    return raw or "Spot Tournament"


def _compact_min_volume(raw: Any, lang: str) -> str:
    if raw is None:
        return t(lang, "not_published")
    s = str(raw).strip()
    if not s:
        return t(lang, "not_published")
    s = re.sub(r"\s+equivalent\b", "", s, flags=re.IGNORECASE).strip()
    return s or t(lang, "not_published")


def _spot_status_compact(status: str, lang: str) -> str:
    norm = normalize_lang(lang)
    if norm == "bn":
        mapping = {
            "running": "🟢 চলছে",
            "upcoming": "🟡 আসন্ন",
            "ended": "⚪ শেষ",
        }
        return mapping.get(status, _status_label(status, norm))
    mapping = {
        "running": "🟢 Running",
        "upcoming": "🟡 Upcoming",
        "ended": "⚪ Ended",
    }
    return mapping.get(status, _status_label(status, norm))


def format_usd_compact(value: Decimal | int | float | str) -> str:
    """Compact comma-formatted USD amount with zero scientific notation (e.g. $227,253)."""
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if dec >= Decimal("100") or dec == dec.to_integral_value():
        rounded = dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return f"${int(rounded):,}"
    return format_usd_amount(dec)


def extract_short_event_label(
    detail: dict[str, Any] | None, event: dict[str, Any]
) -> str:
    """Extract concise Season/Event label (e.g. 'Season 16') — never a long verbose title."""
    det = detail or {}
    extra = det.get("extra_json") or {}
    season_raw = str(extra.get("season") or "").strip()
    if season_raw:
        m = _SEASON_EXTRACT_RE.search(season_raw)
        if m:
            return f"Season {m.group(1)}"
        if season_raw.isdigit():
            return f"Season {season_raw}"
        return season_raw[:24]

    for candidate in (det.get("title"), det.get("short_title")):
        s = str(candidate or "").strip()
        if not s:
            continue
        m = _SEASON_EXTRACT_RE.search(s)
        if m:
            return f"Season {m.group(1)}"
        m_short = _SEASON_SHORT_RE.search(s)
        if m_short:
            return f"Season {m_short.group(1)}"

    short = str(det.get("short_title") or det.get("title") or "Spot Tournament").strip()
    if len(short) > 24:
        short = short[:21].rstrip() + "..."
    return short


def render_leaderboard_notification_short(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str = "en",
    *,
    snapshot: dict[str, Any] | None = None,
    binance_updated_at: datetime | None = None,
    after_1000_count: int | None = None,
    after_1000_total_volume: Decimal | int | float | str | None = None,
    ranked_total: int | None = None,
    price_quote: TokenPriceQuote | None = None,
) -> str:
    """Render the locked Style A leaderboard update notification (BN + EN).

    BN:
      🏆 <b>Season 15 লিডারবোর্ড আপডেট</b>

      👥 Top 1,000-এর পরে: <b>৫৯৮ জন</b>
      📈 মোট volume: <b>$317,472</b>
      🎁 প্রতি 1,000 volume-এ: <b>~5,040 SENT ≈ $133.71</b>
      🔒 Cap: 2,000 SENT ≈ $53.06

      🕐 সকাল ৯:৫৯ Dhaka · 📢 <a href="...">অফিসিয়াল লিংক</a>

    EN mirrors with identical blank-line grouping.
    Numbers strictly from stored Decimal snapshot; ≈ $ ONLY when price is fresh.
    """
    norm = normalize_lang(lang)
    short_name = escape(extract_short_event_label(detail, event))
    det = detail or {}

    # Resolve stats from explicit args first, falling back to stored Decimal snapshot/extra_json
    eff_count = after_1000_count
    eff_vol: Decimal | None = None
    if after_1000_total_volume is not None:
        eff_vol = (
            after_1000_total_volume
            if isinstance(after_1000_total_volume, Decimal)
            else Decimal(str(after_1000_total_volume))
        )
    eff_ranked = ranked_total
    eff_updated = binance_updated_at
    pool_amt, token_sym, cap = extract_proportional_tier(det, event)
    under_1000 = False

    cached_stats = get_cached_after_1000_stats(snapshot, det, event)
    if cached_stats is not None:
        if cached_stats.get("status") == "under_1000" and (eff_count is None or eff_count == 0):
            under_1000 = True
            eff_ranked = (
                eff_ranked
                if eff_ranked is not None
                else cached_stats.get("ranked_total")
            )
        else:
            if eff_count is None:
                eff_count = cached_stats.get("after_1000_count")
            if eff_vol is None and cached_stats.get("after_1000_total_volume") is not None:
                eff_vol = cached_stats["after_1000_total_volume"]
            if eff_ranked is None:
                eff_ranked = cached_stats.get("ranked_total")
        if eff_updated is None:
            eff_updated = cached_stats.get("leaderboard_updated_at")
        if pool_amt is None and cached_stats.get("reward_per_1000") is not None:
            token_sym = token_sym or cached_stats.get("token")
            cap = cap if cap is not None else cached_stats.get("cap_per_user")

    if eff_updated is None and snapshot is not None:
        eff_updated = snapshot.get("binance_updated_at") or snapshot.get("fetched_at")

    if (
        not under_1000
        and (eff_count is None or eff_count == 0)
        and eff_ranked is not None
        and 0 < int(eff_ranked) <= 1000
    ):
        under_1000 = True

    if norm == "bn":
        header_line = f"🏆 <b>{short_name} লিডারবোর্ড আপডেট</b>"
    else:
        header_line = f"🏆 <b>{short_name} Leaderboard Updated</b>"

    stats_lines: list[str] = []
    if eff_count is not None and int(eff_count) > 0 and eff_vol is not None and eff_vol > 0:
        cnt_int = int(eff_count)
        vol_str = escape(format_usd_compact(eff_vol))
        if norm == "bn":
            cnt_bn = escape(to_bn_digits(f"{cnt_int:,}"))
            stats_lines.append(f"👥 Top 1,000-এর পরে: <b>{cnt_bn} জন</b>")
            stats_lines.append(f"📈 মোট volume: <b>{vol_str}</b>")
        else:
            stats_lines.append(f"👥 After Top 1,000: <b>{cnt_int:,} users</b>")
            stats_lines.append(f"📈 Total volume: <b>{vol_str}</b>")

        if pool_amt is not None and pool_amt > 0 and token_sym:
            per_1000 = (pool_amt / eff_vol) * Decimal("1000")
            per_val = escape(
                format_per_1000_value_only(
                    per_1000,
                    str(token_sym),
                    price_quote=price_quote,
                )
            )
            if norm == "bn":
                stats_lines.append(f"🎁 প্রতি 1,000 volume-এ: <b>{per_val}</b>")
            else:
                stats_lines.append(f"🎁 Per 1,000 volume: <b>{per_val}</b>")
            if cap is not None:
                cap_val = escape(
                    format_cap_value_only(
                        cap,
                        str(token_sym),
                        price_quote=price_quote,
                    )
                )
                stats_lines.append(f"🔒 Cap: {cap_val}")
    elif under_1000 and eff_ranked is not None:
        if norm == "bn":
            ranked_bn = escape(to_bn_digits(f"{int(eff_ranked):,}"))
            stats_lines.append(
                f"👥 Top 1,000-এর পরে: এখনো শুরু হয়নি (<b>{ranked_bn}</b> র‍্যাংকড)"
            )
        else:
            stats_lines.append(
                f"👥 After Top 1,000: not yet (<b>{int(eff_ranked):,}</b> ranked)"
            )
    else:
        if norm == "bn":
            stats_lines.append("👥 Top 1,000-এর পরে: এখনো প্রকাশিত হয়নি")
        else:
            stats_lines.append("👥 After Top 1,000: not published yet")

    upd_str = escape(format_dhaka_time_short(eff_updated, norm))
    link_label = "অফিসিয়াল লিংক" if norm == "bn" else "Official Link"
    link_html = format_official_hyperlink(
        event.get("official_url"),
        norm,
        with_icon=True,
        label=link_label,
    )
    footer_line = f"🕐 {upd_str} · {link_html}"

    return "\n\n".join([header_line, "\n".join(stats_lines), footer_line])


def ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc_dhaka(dt: datetime | None, lang: str = "en") -> str:
    """Format timestamp showing BOTH UTC and Asia/Dhaka (§0.4).

    Example: "2026-12-10 10:00 UTC / 16:00 Dhaka"
    If the Dhaka calendar date differs from UTC, includes the Dhaka date too.
    """
    if dt is None:
        return t(lang, "not_published")
    utc_dt = ensure_utc(dt)
    dhaka_dt = utc_dt.astimezone(DHAKA_TZ)
    utc_str = utc_dt.strftime("%Y-%m-%d %H:%M UTC")
    if utc_dt.date() == dhaka_dt.date():
        dhaka_str = dhaka_dt.strftime("%H:%M Dhaka")
    else:
        dhaka_str = dhaka_dt.strftime("%Y-%m-%d %H:%M Dhaka")
    return f"{utc_str} / {dhaka_str}"


def format_dhaka_only(dt: datetime | None, lang: str = "en") -> str:
    if dt is None:
        return t(lang, "not_published")
    dhaka_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    return dhaka_dt.strftime("%Y-%m-%d %H:%M Dhaka")


def format_short_date(dt: datetime | None) -> str:
    if dt is None:
        return "?"
    utc_dt = ensure_utc(dt)
    return utc_dt.strftime("%d %b").lstrip("0")


def format_decimal(value: Decimal | int | float | str | None, max_decimals: int = 6) -> str:
    if value is None:
        return ""
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    quant = Decimal(10) ** (-max_decimals)
    if dec == dec.to_integral_value():
        return f"{int(dec):,}"
    normalized = dec.quantize(quant).normalize()
    s = format(normalized, "f")
    if "." in s:
        whole, frac = s.split(".", 1)
        return f"{int(whole):,}.{frac}"
    return f"{int(s):,}"


def format_money(amount: Decimal | int | float | str | None, token: str | None, lang: str = "en") -> str:
    """Always keep the token symbol with the amount (§0.4)."""
    if amount is None or not token:
        return t(lang, "not_published")
    return f"{format_decimal(amount)} {token.strip()}"


def format_usd_amount(value: Decimal | int | float | str) -> str:
    """Format USD total volume cleanly with commas and zero scientific notation (e.g. $267,000)."""
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if dec == dec.to_integral_value():
        return f"${int(dec):,}"
    rounded = dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if rounded == rounded.to_integral_value():
        return f"${int(rounded):,}"
    s = format(rounded, "f")
    whole, frac = s.split(".", 1)
    return f"${int(whole):,}.{frac}"


def format_usd_value(value: Decimal | int | float | str) -> str:
    """Format a USD reward estimate with pure Decimal math and zero scientific notation.

    - >= $0.10: rounded to $0.01 (always 2 decimals, e.g. '$28.40', '$9.03', '$5.20', '$1,234.50')
    - $0.01..$0.0999: up to 3 decimals (e.g. '$0.027', '$0.05')
    - < $0.01: 3 significant figures formatted as fixed decimal (e.g. '$0.00267', '$0.0000457')
    """
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if dec <= 0:
        return "$0.00"
    if dec >= Decimal("0.10"):
        rounded = dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        s = format(rounded, "f")
        whole, frac = s.split(".", 1)
        return f"${int(whole):,}.{frac}"
    if dec >= Decimal("0.01"):
        rounded = dec.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        s = format(rounded, "f")
        whole, frac = s.split(".", 1)
        if len(frac) == 3 and frac.endswith("0"):
            frac = frac[:2]
        return f"${int(whole):,}.{frac}"
    # Tiny value (< $0.01): 3 significant figures using Decimal.adjusted() — zero scientific notation
    exp = dec.adjusted() - 2
    quant = Decimal(10) ** exp
    rounded = dec.quantize(quant, rounding=ROUND_HALF_UP)
    s = format(rounded, "f").rstrip("0").rstrip(".")
    return f"${s}"


def _is_fresh_non_stable_price_quote(
    price_quote: TokenPriceQuote | None, token: str | None
) -> bool:
    """Return True ONLY when price_quote is a fresh (not stale), positive, non-stable quote."""
    return (
        price_quote is not None
        and not price_quote.is_stable
        and not price_quote.is_stale
        and not is_stablecoin_token(token)
        and price_quote.price_usdt > 0
    )


def format_per_1000_value_only(
    per_1000_amount: Decimal | int | float | str,
    token: str,
    *,
    price_quote: TokenPriceQuote | None = None,
) -> str:
    """Format just the per-1,000-volume value (no cap suffix) for Style 1 / Style A.

    - Stablecoin: '~$5.20'
    - Non-stable + fresh price: '~5,040 SENT ≈ $133.71'
    - Non-stable + stale/missing price: '~5,040 SENT'
    """
    amt_dec = (
        per_1000_amount
        if isinstance(per_1000_amount, Decimal)
        else Decimal(str(per_1000_amount))
    )
    tok = str(token or "").strip()
    if is_stablecoin_token(tok) or (price_quote is not None and price_quote.is_stable):
        return f"~{format_usd_value(amt_dec)}"
    per_fmt = format_reward_estimate(amt_dec)
    if _is_fresh_non_stable_price_quote(price_quote, tok) and price_quote is not None:
        usd_main = format_usd_value(amt_dec * price_quote.price_usdt)
        return f"~{per_fmt} {tok} ≈ {usd_main}"
    return f"~{per_fmt} {tok}"


def format_cap_value_only(
    cap_per_user: Decimal | int | float | str,
    token: str,
    *,
    price_quote: TokenPriceQuote | None = None,
) -> str:
    """Format the standalone '🔒 Cap: ...' value for Style 1 / Style A.

    - Stablecoin: '$500'
    - Non-stable + fresh price: '2,000 SENT ≈ $53.06'
    - Non-stable + stale/missing price: '2,000 SENT'
    """
    cap_dec = (
        cap_per_user
        if isinstance(cap_per_user, Decimal)
        else Decimal(str(cap_per_user))
    )
    tok = str(token or "").strip()
    if is_stablecoin_token(tok) or (price_quote is not None and price_quote.is_stable):
        return format_usd_amount(cap_dec)
    cap_fmt = format_decimal(cap_dec)
    if _is_fresh_non_stable_price_quote(price_quote, tok) and price_quote is not None:
        cap_usd = format_usd_value(cap_dec * price_quote.price_usdt)
        return f"{cap_fmt} {tok} ≈ {cap_usd}"
    return f"{cap_fmt} {tok}"


def format_per_1000_reward_text(
    per_1000_amount: Decimal | int | float | str,
    token: str,
    *,
    cap_per_user: Decimal | int | float | str | None = None,
    price_quote: TokenPriceQuote | None = None,
    include_cap_usd: bool = True,
) -> str:
    """Format per-1,000-volume reward in token + live USDT value (pure Decimal, never invents $).

    - Stablecoin (USDT/USDC/etc.): '~$5.20' (+ '(cap $500)' if cap given).
    - Non-stable with fresh (not stale) price:
        include_cap_usd=True  -> '~0.3145 BNB ≈ $28.40 (cap 0.1 BNB ≈ $9.03)'
        include_cap_usd=False -> '~0.3145 BNB ≈ $28.40 (cap 0.1)'
    - Non-stable without fresh price (unknown/stale/failed):
        '~0.3145 BNB (cap 0.1)' (zero fake $ value).
    """
    amt_dec = (
        per_1000_amount
        if isinstance(per_1000_amount, Decimal)
        else Decimal(str(per_1000_amount))
    )
    cap_dec: Decimal | None = None
    if cap_per_user is not None:
        cap_dec = (
            cap_per_user
            if isinstance(cap_per_user, Decimal)
            else Decimal(str(cap_per_user))
        )
    tok = str(token or "").strip()

    if is_stablecoin_token(tok) or (price_quote is not None and price_quote.is_stable):
        main = f"~{format_usd_value(amt_dec)}"
        if cap_dec is not None:
            return f"{main} (cap {format_usd_amount(cap_dec)})"
        return main

    per_fmt = format_reward_estimate(amt_dec)
    if _is_fresh_non_stable_price_quote(price_quote, tok) and price_quote is not None:
        usd_main = format_usd_value(amt_dec * price_quote.price_usdt)
        if cap_dec is not None:
            if include_cap_usd:
                cap_usd = format_usd_value(cap_dec * price_quote.price_usdt)
                cap_part = f" (cap {format_decimal(cap_dec)} {tok} ≈ {cap_usd})"
            else:
                cap_part = f" (cap {format_decimal(cap_dec)})"
        else:
            cap_part = ""
        return f"~{per_fmt} {tok} ≈ {usd_main}{cap_part}"

    cap_part = f" (cap {format_decimal(cap_dec)})" if cap_dec is not None else ""
    return f"~{per_fmt} {tok}{cap_part}"


def format_reward_estimate(value: Decimal | int | float | str) -> str:
    """Format per-1,000-volume reward with sensible rounding and zero scientific notation."""
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if dec >= Decimal("100"):
        rounded = dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return f"{int(rounded):,}"
    if dec >= Decimal("1"):
        rounded = dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        s = format(rounded, "f")
    else:
        rounded = dec.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        s = format(rounded, "f")
    if "." in s:
        whole, frac = s.split(".", 1)
        frac = frac.rstrip("0")
        return f"{int(whole):,}.{frac}" if frac else f"{int(whole):,}"
    return f"{int(s):,}"


def _val(value: Any, lang: str) -> str:
    if value is None:
        return escape(t(lang, "not_published"))
    s = str(value).strip()
    if not s:
        return escape(t(lang, "not_published"))
    return escape(s)


def _status_label(status: str, lang: str) -> str:
    return t(lang, f"status_{status}")


def render_event_button_label(event: dict[str, Any], detail: dict[str, Any], lang: str) -> str:
    """Format inline button label per §2.3:
    '🏆 <Event short title> • <Prize pool> • Ends <date>'
    """
    short_title = (detail.get("short_title") or detail.get("title") or "Event").strip()
    if len(short_title) > 28:
        short_title = short_title[:25].rstrip() + "..."
    prize = (event.get("prize_pool_text") or "").strip() or t(lang, "not_published")
    status = event.get("status", "running")
    if status == "ended":
        prefix = f"⚪ [{t(lang, 'ended_prefix')}]"
        date_part = format_short_date(event.get("end_at"))
        return f"{prefix} {short_title} • {prize} • {date_part}"
    if status == "upcoming":
        date_part = format_short_date(event.get("start_at"))
        return f"🟡 {short_title} • {prize} • {t(lang, 'starts_label')} {date_part}"
    date_part = format_short_date(event.get("end_at"))
    return f"🏆 {short_title} • {prize} • {t(lang, 'ends_label')} {date_part}"


def _render_leaderboard_block(
    snapshot: dict[str, Any] | None,
    lang: str,
    allow_leaderboard: bool = True,
) -> list[str]:
    lines: list[str] = []
    if not allow_leaderboard:
        lines.append(
            f"<b>{t(lang, 'label_leaderboard_top10')}:</b> "
            f"{escape(t(lang, 'leaderboard_not_published_by_binance'))}"
        )
        return lines

    if not snapshot or not snapshot.get("top_10_json"):
        lines.append(
            f"<b>{t(lang, 'label_leaderboard_top10')}:</b> "
            f"{escape(t(lang, 'leaderboard_not_published_yet'))}"
        )
        return lines

    lines.append(f"<b>{t(lang, 'label_leaderboard_top10')}:</b>")
    for row in snapshot["top_10_json"][:10]:
        rank = escape(str(row.get("rank", "?")))
        user = escape(str(row.get("user_masked", "***")))
        vol = escape(str(row.get("volume", t(lang, "not_published"))))
        rew = row.get("reward")
        rew_str = f" → {escape(str(rew))}" if rew else ""
        lines.append(f"  #{rank} <code>{user}</code> • {vol}{rew_str}")

    if snapshot.get("total_participants") is not None:
        lines.append(
            f"<b>{t(lang, 'label_total_participants')}:</b> "
            f"{int(snapshot['total_participants']):,}"
        )
    else:
        lines.append(
            f"<b>{t(lang, 'label_total_participants')}:</b> "
            f"{escape(t(lang, 'not_published'))}"
        )
    if snapshot.get("total_volume") is not None:
        lines.append(
            f"<b>{t(lang, 'label_total_volume')}:</b> "
            f"{format_decimal(snapshot['total_volume'])}"
        )
    if snapshot.get("fetched_at") is not None:
        lines.append(
            f"<i>{t(lang, 'label_last_updated')}: "
            f"{escape(format_dhaka_only(snapshot['fetched_at'], lang))}</i>"
        )
    return lines


def render_spot_tournament(
    event: dict[str, Any],
    detail: dict[str, Any],
    snapshot: dict[str, Any] | None,
    lang: str,
    *,
    price_quote: TokenPriceQuote | None = None,
) -> str:
    """Locked Style 1 Spot Trading Tournament detail card (BN + EN, identical grouping).

    BN:
      🏆 <b>Spot Season 15</b>
      💰 Prize: 8,000,000 SENT
      🟢 চলছে · শেষ 16 Dec, বিকাল ৪:০০

      📊 Pair: ALGO/USDC · SENT/USDT · STRK/USDT
      🎯 সর্বনিম্ন volume: 500 USD

      👥 Top 1,000-এর পরে: <b>৫৯৮ জন</b>
      📈 মোট volume: <b>$317,472</b>
      🎁 প্রতি 1,000 volume-এ: <b>~5,040 SENT ≈ $133.71</b>
      🔒 Cap: 2,000 SENT ≈ $53.06

      🕐 লিডারবোর্ড: সকাল ৯:৫৯ · দাম: সকাল ১১:৩৮
      📢 <a href="...">অফিসিয়াল Binance লিংক</a>
    """
    norm = normalize_lang(lang)
    extra = detail.get("extra_json") or {}

    # Group 1: Title, Prize, Status · Ends
    short_title = extract_short_spot_title(detail, event, norm)
    prize_pool = str(event.get("prize_pool_text") or "").strip()
    if not prize_pool:
        prize_pool = format_money(
            event.get("prize_pool_amount"), event.get("prize_token"), norm
        )
    status_str = _spot_status_compact(str(event.get("status") or "running"), norm)
    end_str = escape(format_dhaka_short_date_time(event.get("end_at"), norm))
    if norm == "bn":
        status_line = f"{status_str} · শেষ {end_str}"
    else:
        status_line = f"{status_str} · Ends {end_str}"

    group1 = [
        f"🏆 <b>{escape(short_title)}</b>",
        f"💰 Prize: {escape(prize_pool)}",
        status_line,
    ]

    # Group 2: Pairs (dot-separated) & Minimum volume
    pairs_raw = extra.get("pairs")
    if isinstance(pairs_raw, list):
        pair_items = [str(p).strip() for p in pairs_raw if str(p).strip()]
    else:
        pair_items = [
            p.strip()
            for p in re.split(r"[,·|]+", str(pairs_raw or ""))
            if p.strip()
        ]
    pairs_str = " · ".join(pair_items)
    pairs_disp = escape(pairs_str) if pairs_str else escape(t(norm, "not_published"))
    min_disp = escape(_compact_min_volume(extra.get("min_volume"), norm))
    if norm == "bn":
        group2 = [
            f"📊 Pair: {pairs_disp}",
            f"🎯 সর্বনিম্ন volume: {min_disp}",
        ]
    else:
        group2 = [
            f"📊 Pairs: {pairs_disp}",
            f"🎯 Minimum volume: {min_disp}",
        ]

    # Group 3: After Top 1,000 block (or 1 honest line when unavailable / under 1,000)
    group3: list[str] = []
    lb_ts: datetime | None = None
    manual_suffix = ""
    showed_fresh_non_stable_price = False

    after_stats = get_cached_after_1000_stats(snapshot, detail, event)
    if after_stats is not None:
        is_manual = after_stats.get("source") == "admin_manual"
        manual_suffix = (" (অ্যাডমিন)" if norm == "bn" else " (admin)") if is_manual else ""
        lb_ts = after_stats.get("leaderboard_updated_at") or (
            snapshot.get("fetched_at") if snapshot else None
        )

        if after_stats.get("status") == "under_1000":
            ranked_int = int(after_stats.get("ranked_total") or 0)
            if norm == "bn":
                ranked_bn = escape(to_bn_digits(f"{ranked_int:,}"))
                group3.append(
                    f"👥 Top 1,000-এর পরে: এখনো শুরু হয়নি (<b>{ranked_bn}</b> র‍্যাংকড)"
                )
            else:
                group3.append(
                    f"👥 After Top 1,000: not yet (<b>{ranked_int:,}</b> ranked)"
                )
        else:
            cnt_int = int(after_stats["after_1000_count"])
            vol_fmt = escape(format_usd_compact(after_stats["after_1000_total_volume"]))
            if norm == "bn":
                cnt_bn = escape(to_bn_digits(f"{cnt_int:,}"))
                group3.append(f"👥 Top 1,000-এর পরে: <b>{cnt_bn} জন</b>")
                group3.append(f"📈 মোট volume: <b>{vol_fmt}</b>")
            else:
                group3.append(f"👥 After Top 1,000: <b>{cnt_int:,} users</b>")
                group3.append(f"📈 Total volume: <b>{vol_fmt}</b>")

            if after_stats.get("reward_per_1000") is not None and after_stats.get("token"):
                tok_str = str(after_stats["token"])
                cap = after_stats.get("cap_per_user")
                per_val = escape(
                    format_per_1000_value_only(
                        after_stats["reward_per_1000"],
                        tok_str,
                        price_quote=price_quote,
                    )
                )
                if _is_fresh_non_stable_price_quote(price_quote, tok_str):
                    showed_fresh_non_stable_price = True
                if norm == "bn":
                    group3.append(f"🎁 প্রতি 1,000 volume-এ: <b>{per_val}</b>")
                else:
                    group3.append(f"🎁 Per 1,000 volume: <b>{per_val}</b>")
                if cap is not None:
                    cap_val = escape(
                        format_cap_value_only(
                            cap,
                            tok_str,
                            price_quote=price_quote,
                        )
                    )
                    group3.append(f"🔒 Cap: {cap_val}")
    else:
        if norm == "bn":
            group3.append("👥 Top 1,000-এর পরে: এখনো প্রকাশিত হয়নি")
        else:
            group3.append("👥 After Top 1,000: not published yet")

    # Group 4: Leaderboard + Price time (drop price-time when stable or price stale/missing) + Official link
    group4: list[str] = []
    if lb_ts is not None and showed_fresh_non_stable_price and price_quote is not None:
        lb_clock = escape(format_dhaka_clock_only(lb_ts, norm))
        price_clock = escape(format_dhaka_clock_only(price_quote.fetched_at, norm))
        if norm == "bn":
            group4.append(
                f"🕐 লিডারবোর্ড: {lb_clock}{escape(manual_suffix)} · দাম: {price_clock}"
            )
        else:
            group4.append(
                f"🕐 Leaderboard: {lb_clock}{escape(manual_suffix)} · Price: {price_clock} Dhaka"
            )
    elif lb_ts is not None:
        lb_clock = escape(format_dhaka_clock_only(lb_ts, norm))
        if norm == "bn":
            group4.append(f"🕐 লিডারবোর্ড: {lb_clock}{escape(manual_suffix)}")
        else:
            group4.append(f"🕐 Leaderboard: {lb_clock}{escape(manual_suffix)} Dhaka")
    elif showed_fresh_non_stable_price and price_quote is not None:
        price_clock = escape(format_dhaka_clock_only(price_quote.fetched_at, norm))
        if norm == "bn":
            group4.append(f"🕐 দাম: {price_clock}")
        else:
            group4.append(f"🕐 Price: {price_clock} Dhaka")

    group4.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True))

    return "\n\n".join(
        "\n".join(g) for g in (group1, group2, group3, group4) if g
    )


def render_alpha_trading(
    event: dict[str, Any],
    detail: dict[str, Any],
    snapshot: dict[str, Any] | None,
    lang: str,
) -> str:
    """§4B Alpha Trading Competition template (consistent emoji + bold values + grouping)."""
    extra = detail.get("extra_json") or {}
    group1: list[str] = [
        f"⚡ <b>{escape(detail.get('title') or '')}</b>",
        f"🪙 {t(lang, 'label_token')}: <b>{_val(extra.get('token') or event.get('prize_token'), lang)}</b>",
        f"🔄 {t(lang, 'label_round')}: <b>{_val(extra.get('round_info') or extra.get('rounds'), lang)}</b>",
        f"{t(lang, 'label_status')}: <b>{_status_label(event['status'], lang)}</b>",
        f"📅 <b>{t(lang, 'label_period')}:</b>\n"
        f"  • {t(lang, 'starts_label')}: {escape(format_utc_dhaka(event.get('start_at'), lang))}\n"
        f"  • {t(lang, 'ends_label')}: {escape(format_utc_dhaka(event.get('end_at'), lang))}",
    ]
    rounds_schedule = extra.get("rounds_schedule") or []
    for r in rounds_schedule:
        r_name = escape(str(r.get("name", "Round")))
        r_period = escape(str(r.get("period", "")))
        group1.append(f"  • {r_name}: {r_period}")

    default_where = (
        "শুধুমাত্র Binance Wallet (Keyless) বা Binance Alpha"
        if normalize_lang(lang) == "bn"
        else "Binance Wallet (Keyless) or Binance Alpha ONLY"
    )
    default_what = (
        "[Join] ক্লিক করার পর শুধুমাত্র কেনা (PURCHASES ONLY) গণনা হবে। বিক্রি, Alpha-to-Alpha পেয়ার এবং ব্রিজিং বাদ।"
        if normalize_lang(lang) == "bn"
        else "PURCHASES ONLY after clicking [Join]. Selling, Alpha-to-Alpha pairs, and bridging excluded."
    )
    group2: list[str] = [
        f"📍 <b>{t(lang, 'label_where_to_trade')}:</b> "
        f"{_val(extra.get('where_to_trade') or default_where, lang)}",
        f"📋 <b>{t(lang, 'label_what_counts')}:</b> "
        f"{_val(extra.get('what_counts') or default_what, lang)}",
    ]
    early_bird = extra.get("early_bird_multipliers") or []
    if early_bird:
        group2.append(f"🔥 <b>{t(lang, 'label_early_bird')}:</b>")
        for row in early_bird:
            if isinstance(row, dict):
                group2.append(
                    f"  • {escape(str(row.get('day', '')))}: <b>{escape(str(row.get('multiplier', '')))}</b>"
                )
            else:
                group2.append(f"  • {escape(str(row))}")
    else:
        group2.append(
            f"🔥 <b>{t(lang, 'label_early_bird')}:</b> {escape(t(lang, 'not_published'))}"
        )
    group2.append(
        f"🚀 <b>{t(lang, 'label_rising_trader')}:</b> {_val(extra.get('rising_trader_boost'), lang)}"
    )

    group3: list[str] = [
        f"💰 {t(lang, 'label_pool_per_round')}: "
        f"<b>{_val(extra.get('pool_per_round') or event.get('prize_pool_text'), lang)}</b>",
        f"🎁 {t(lang, 'label_per_winner')}: <b>{_val(extra.get('per_winner'), lang)}</b>",
        f"👥 {t(lang, 'label_winners_count')}: <b>{_val(extra.get('winners_count'), lang)}</b>",
        f"⏳ <b>{t(lang, 'label_claim_info')}:</b> {_val(extra.get('claim_info'), lang)}",
    ]

    group4: list[str] = [
        f"📘 <b>{t(lang, 'label_how_to_join')}:</b>\n{_val(detail.get('how_to_join'), lang)}",
    ]
    allow_lb = bool(snapshot and snapshot.get("top_10_json"))
    group5 = _render_leaderboard_block(snapshot, lang, allow_leaderboard=allow_lb)
    group5.append(f"\n{t(lang, 'alpha_trading_cutoff_warning')}")
    _append_compact_join_guide(group5, detail, lang)

    group6: list[str] = [
        format_official_hyperlink(event.get("official_url"), lang, with_icon=True),
        f"🕐 <i>{t(lang, 'label_last_updated')}: "
        f"{escape(format_utc_dhaka(event.get('updated_at'), lang))}</i>",
    ]
    return "\n\n".join(
        "\n".join(g) for g in (group1, group2, group3, group4, group5, group6) if g
    )


def render_alpha_points(
    event: dict[str, Any],
    detail: dict[str, Any],
    lang: str,
) -> str:
    """§4C Alpha Points Events template (Airdrop / TGE / Alpha Box; consistent visual language)."""
    extra = detail.get("extra_json") or {}
    group1: list[str] = [
        f"🎯 <b>{escape(detail.get('title') or '')}</b>",
        f"🪙 {t(lang, 'label_token')}: <b>{_val(extra.get('token') or event.get('prize_token'), lang)}</b>",
        f"📌 {t(lang, 'label_event_kind')}: <b>{_val(extra.get('event_kind'), lang)}</b>",
        f"{t(lang, 'label_status')}: <b>{_status_label(event['status'], lang)}</b>",
    ]

    group2: list[str] = [
        f"🎯 {t(lang, 'label_threshold')}: <b>{_val(extra.get('threshold'), lang)}</b>",
    ]
    if extra.get("current_threshold") is not None:
        group2.append(
            f"📉 {t(lang, 'label_current_threshold')}: <b>{escape(str(extra['current_threshold']))}</b>"
        )
    group2.extend(
        [
            f"🎟️ {t(lang, 'label_cost_points')}: <b>{_val(extra.get('cost_points'), lang)}</b>",
            f"🎁 {t(lang, 'label_allocation')}: "
            f"<b>{_val(extra.get('allocation') or event.get('prize_pool_text'), lang)}</b>",
            f"⏱️ <b>{t(lang, 'label_confirm_window')}:</b> "
            f"{_val(extra.get('confirm_window') or ('২৪ ঘণ্টা' if normalize_lang(lang) == 'bn' else '24 hours'), lang)}",
            f"📉 <b>{t(lang, 'label_threshold_drop')}:</b> {_val(extra.get('threshold_drop_rule'), lang)}",
            f"📅 <b>{t(lang, 'label_claim_window')}:</b>\n"
            f"  • {t(lang, 'starts_label')}: {escape(format_utc_dhaka(event.get('start_at'), lang))}\n"
            f"  • {t(lang, 'ends_label')}: {escape(format_utc_dhaka(event.get('end_at'), lang))}",
        ]
    )
    if extra.get("remaining_pool") is not None:
        group2.append(
            f"📦 {t(lang, 'label_remaining_pool')}: <b>{_val(extra.get('remaining_pool'), lang)}</b>"
        )

    group3: list[str] = [
        f"📘 <b>{t(lang, 'label_how_to_claim')}:</b>\n{_val(detail.get('how_to_join'), lang)}",
        f"\n💡 <b>{t(lang, 'alpha_points_explainer_title')}</b>\n"
        f"{escape(t(lang, 'alpha_points_explainer'))}",
    ]
    _append_compact_join_guide(group3, detail, lang)

    group4: list[str] = [
        format_official_hyperlink(event.get("official_url"), lang, with_icon=True),
        f"🕐 <i>{t(lang, 'label_last_updated')}: "
        f"{escape(format_utc_dhaka(event.get('updated_at'), lang))}</i>",
    ]
    return "\n\n".join(
        "\n".join(g) for g in (group1, group2, group3, group4) if g
    )


def render_defi_event(
    event: dict[str, Any],
    detail: dict[str, Any],
    vault: dict[str, Any] | None,
    onchain_stats: dict[str, Any] | None,
    lang: str,
) -> str:
    """§4D DeFi Event template with on-chain participant stats & mandatory warnings."""
    extra = detail.get("extra_json") or {}
    group1: list[str] = [
        f"🌐 <b>{escape(detail.get('title') or '')}</b>",
        f"🏦 {t(lang, 'label_vault_name')}: <b>{_val(extra.get('vault_name'), lang)}</b>",
        f"🔗 {t(lang, 'label_protocol')}: <b>{_val(extra.get('protocol'), lang)}</b>",
        f"{t(lang, 'label_status')}: <b>{_status_label(event['status'], lang)}</b>",
        f"📅 <b>{t(lang, 'label_period')}:</b>\n"
        f"  • {t(lang, 'starts_label')}: {escape(format_utc_dhaka(event.get('start_at'), lang))}\n"
        f"  • {t(lang, 'ends_label')}: {escape(format_utc_dhaka(event.get('end_at'), lang))}",
    ]

    group2: list[str] = [
        f"🪙 {t(lang, 'label_deposit_token')}: "
        f"<b>{_val(extra.get('deposit_token') or (vault or {}).get('deposit_token'), lang)}</b>",
        f"🎯 {t(lang, 'label_min_deposit')}: <b>{_val(extra.get('min_deposit'), lang)}</b>",
        f"📈 {t(lang, 'label_apy')}: <b>{_val(extra.get('apy'), lang)}</b>",
        f"💰 {t(lang, 'label_reward_sharing')}: "
        f"<b>{_val(detail.get('reward_text') or event.get('prize_pool_text'), lang)}</b>",
        f"🔒 {t(lang, 'label_hold_lock')}: <b>{_val(extra.get('lock_period'), lang)}</b>",
        f"⏳ <b>{t(lang, 'label_redemption')}:</b>\n{_val(extra.get('redemption_rules'), lang)}",
    ]

    group3: list[str] = []
    if vault and vault.get("receipt_token"):
        token_name = extra.get("receipt_token_symbol") or ""
        name_part = f"{escape(token_name)} — " if token_name else ""
        group3.append(
            f"🧾 <b>{t(lang, 'label_receipt_token')}:</b> "
            f"{name_part}<code>{escape(str(vault['receipt_token']))}</code> "
            f"({vault.get('receipt_decimals')} decimals)"
        )
    elif extra.get("receipt_token"):
        group3.append(
            f"🧾 <b>{t(lang, 'label_receipt_token')}:</b> {_val(extra.get('receipt_token'), lang)}"
        )
    else:
        group3.append(
            f"🧾 <b>{t(lang, 'label_receipt_token')}:</b> {escape(t(lang, 'not_published'))}"
        )

    # On-chain participant count (§7.2: ONLY if vault metadata exists)
    if vault and onchain_stats and onchain_stats.get("mint_events", 0) > 0:
        uniq = int(onchain_stats["unique_participants"])
        mints = int(onchain_stats["mint_events"])
        receipt_sym = extra.get("receipt_token_symbol") or "receipt tokens"
        total_minted = format_decimal(onchain_stats["total_minted"], max_decimals=6)
        group3.append(
            f"👥 <b>{t(lang, 'label_participants')}:</b> <b>{uniq:,}</b> unique wallets "
            f"({mints:,} mints)\n"
            f"  <i>({escape(t(lang, 'onchain_estimate_label'))})</i>"
        )
        group3.append(
            f"📊 <b>{t(lang, 'label_total_deposited')}:</b> <b>{total_minted} {escape(receipt_sym)}</b>"
        )
        if onchain_stats.get("estimated_reward_per_person") is not None:
            est = format_decimal(onchain_stats["estimated_reward_per_person"], max_decimals=2)
            group3.append(f"🎁 <b>{t(lang, 'label_est_reward_per_user')}:</b> <b>~${est} USD</b>")
        group3.append(escape(t(lang, "defi_caveats")))
    else:
        group3.append(
            f"👥 <b>{t(lang, 'label_participants')}:</b> {escape(t(lang, 'onchain_not_available'))}"
        )

    group4: list[str] = [
        t(lang, "defi_risk_warning"),
        f"\n📘 <b>{t(lang, 'label_how_to_subscribe')}:</b>\n{_val(detail.get('how_to_join'), lang)}",
    ]
    _append_compact_join_guide(group4, detail, lang)

    group5: list[str] = [
        format_official_hyperlink(event.get("official_url"), lang, with_icon=True),
        f"🕐 <i>{t(lang, 'label_last_updated')}: "
        f"{escape(format_utc_dhaka(event.get('updated_at'), lang))}</i>",
    ]
    return "\n\n".join(
        "\n".join(g) for g in (group1, group2, group3, group4, group5) if g
    )


def render_booster_campaign(
    event: dict[str, Any],
    detail: dict[str, Any],
    lang: str,
) -> str:
    """§4E Booster Campaign template (consistent emoji + bold values + grouping)."""
    extra = detail.get("extra_json") or {}
    unlock_date = extra.get("unlock_date") or t(lang, "booster_unlock_unknown")
    group1: list[str] = [
        f"🚀 <b>{escape(detail.get('title') or '')}</b>",
        f"🧩 {t(lang, 'label_project')}: <b>{_val(extra.get('project'), lang)}</b>",
        f"🪙 {t(lang, 'label_token')}: <b>{_val(extra.get('token') or event.get('prize_token'), lang)}</b>",
        f"{t(lang, 'label_status')}: <b>{_status_label(event['status'], lang)}</b>",
        f"📍 <b>{t(lang, 'label_campaign_stages')}:</b> {_val(extra.get('stages'), lang)}",
        f"📅 <b>{t(lang, 'label_period')}:</b>\n"
        f"  • {t(lang, 'starts_label')}: {escape(format_utc_dhaka(event.get('start_at'), lang))}\n"
        f"  • {t(lang, 'ends_label')}: {escape(format_utc_dhaka(event.get('end_at'), lang))}",
    ]

    group2: list[str] = [
        f"🎯 {t(lang, 'label_alpha_threshold_join')}: <b>{_val(extra.get('alpha_threshold'), lang)}</b>",
        f"💰 {t(lang, 'label_prize_pool')}: "
        f"<b>{_val(detail.get('reward_text') or event.get('prize_pool_text'), lang)}</b>",
    ]
    quests = extra.get("quests") or []
    if quests:
        group2.append(f"✅ <b>{t(lang, 'label_quests')}:</b>")
        for idx, q in enumerate(quests, start=1):
            if isinstance(q, dict):
                action = escape(str(q.get("action", "")))
                verify = escape(str(q.get("verification", "")))
                v_part = f" <i>({verify})</i>" if verify else ""
                group2.append(f"  {idx}. {action}{v_part}")
            else:
                group2.append(f"  {idx}. {escape(str(q))}")
    else:
        group2.append(f"✅ <b>{t(lang, 'label_quests')}:</b> {escape(t(lang, 'not_published'))}")

    group3: list[str] = [
        f"🔒 <b>{t(lang, 'label_vesting')}:</b> {_val(extra.get('vesting'), lang)}",
        f"🔓 {t(lang, 'label_unlock_date')}: <b>{escape(str(unlock_date))}</b>",
        f"📅 <b>{t(lang, 'label_tge_date')}:</b> {_val(extra.get('tge_date'), lang)}",
    ]

    group4: list[str] = [
        f"📘 <b>{t(lang, 'label_how_to_claim')}:</b>\n{_val(detail.get('how_to_join'), lang)}",
        f"\n{t(lang, 'booster_claim_warning')}",
    ]
    _append_compact_join_guide(group4, detail, lang)

    group5: list[str] = [
        format_official_hyperlink(event.get("official_url"), lang, with_icon=True),
        f"🕐 <i>{t(lang, 'label_last_updated')}: "
        f"{escape(format_utc_dhaka(event.get('updated_at'), lang))}</i>",
    ]
    return "\n\n".join(
        "\n".join(g) for g in (group1, group2, group3, group4, group5) if g
    )


def render_event_join_guide_view(
    event: dict[str, Any],
    detail: dict[str, Any],
    lang: str,
    *,
    snapshot: dict[str, Any] | None = None,
    price_quote: TokenPriceQuote | None = None,
) -> str:
    """Render compact user-friendly 'How to Join & Earn' view for any event (BN + EN)."""
    norm = normalize_lang(lang)
    extra = detail.get("extra_json") or {}
    short_title = (detail.get("short_title") or detail.get("title") or "Binance Event").strip()
    heading = (
        f"📘 <b>কীভাবে অংশ নেবেন ও আয় করবেন</b> — {escape(short_title)}"
        if norm == "bn"
        else f"📘 <b>How to Join &amp; Earn</b> — {escape(short_title)}"
    )
    guide_text = str(extra.get("join_guide_text") or "").strip()
    lines: list[str] = [heading, ""]
    if guide_text:
        lines.append(escape(guide_text))
    else:
        how_raw = str(detail.get("how_to_join") or "").strip()
        if how_raw:
            lines.append(escape(how_raw))
        else:
            lines.append(escape(t(norm, "not_published")))
        lines.append(
            f"\n⏰ <b>{t(norm, 'ends_label')}:</b> "
            f"{escape(format_utc_dhaka(event.get('end_at'), norm))}"
        )

    # If Spot explanation mentions per-1,000 / proportional reward and live stats exist, show live value
    if event.get("event_type") == "spot_tournament":
        after_stats = get_cached_after_1000_stats(snapshot, detail, event)
        mentions_per_1000 = bool(
            re.search(r"(?:1,000|1000|প্রপোরশনাল|proportional)", guide_text, re.IGNORECASE)
        )
        if (
            mentions_per_1000
            and after_stats is not None
            and after_stats.get("status") != "under_1000"
            and after_stats.get("reward_per_1000") is not None
            and after_stats.get("token")
        ):
            val_text = escape(
                format_per_1000_reward_text(
                    after_stats["reward_per_1000"],
                    str(after_stats["token"]),
                    cap_per_user=after_stats.get("cap_per_user"),
                    price_quote=price_quote,
                    include_cap_usd=True,
                )
            )
            if norm == "bn":
                lines.append(f"\n📊 <b>বর্তমান হিসাব — প্রতি 1,000 volume-এ:</b> {val_text}")
            else:
                lines.append(f"\n📊 <b>Current estimate — Per 1,000 volume:</b> {val_text}")

        tok_for_note = str(
            (after_stats or {}).get("token") or event.get("prize_token") or ""
        ).strip()
        if tok_for_note and not is_stablecoin_token(tok_for_note):
            if norm == "bn":
                lines.append(
                    "\n<i>ℹ️ নোট: ≈ USD মান বর্তমান Binance Spot মার্কেট প্রাইস অনুযায়ী; "
                    "রিওয়ার্ড বিতরণের সময় প্রকৃত মূল্য ভিন্ন হতে পারে।</i>"
                )
            else:
                lines.append(
                    "\n<i>ℹ️ Note: ≈ USD values use the current Binance Spot market price; "
                    "actual reward value at distribution may differ.</i>"
                )

    lines.append("")
    lines.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True))
    return "\n".join(lines)


def _append_compact_join_guide(lines: list[str], detail: dict[str, Any], lang: str) -> None:
    """Append compact stored join guide on non-Spot cards when present and within size budget."""
    extra = detail.get("extra_json") or {}
    guide_text = str(extra.get("join_guide_text") or "").strip()
    if not guide_text:
        return
    current_len = sum(len(x) for x in lines)
    if current_len + len(guide_text) > 3500:
        return
    hdr = "📘 কীভাবে অংশ নেবেন ও আয় করবেন" if lang == "bn" else "📘 How to Join & Earn"
    lines.append(f"\n<b>{escape(hdr)}</b>\n{escape(guide_text)}")


def render_event_detail(
    event: dict[str, Any],
    detail: dict[str, Any],
    lang: str,
    snapshot: dict[str, Any] | None = None,
    vault: dict[str, Any] | None = None,
    onchain_stats: dict[str, Any] | None = None,
    price_quote: TokenPriceQuote | None = None,
) -> str:
    """Dispatch to the exact event-type template (§4)."""
    norm = normalize_lang(lang)
    etype = event.get("event_type")
    if etype == "spot_tournament":
        text = render_spot_tournament(event, detail, snapshot, norm, price_quote=price_quote)
    elif etype == "alpha_trading":
        text = render_alpha_trading(event, detail, snapshot, norm)
    elif etype == "alpha_points":
        text = render_alpha_points(event, detail, norm)
    elif etype == "defi":
        text = render_defi_event(event, detail, vault, onchain_stats, norm)
    elif etype == "booster":
        text = render_booster_campaign(event, detail, norm)
    else:
        text = render_spot_tournament(event, detail, snapshot, norm, price_quote=price_quote)

    if len(text) > TELEGRAM_MAX_LEN:
        # Preserve tail (official link + last updated) while truncating middle safely
        suffix = f"\n...\n{format_official_hyperlink(event.get('official_url'), norm, with_icon=True)}"
        limit = TELEGRAM_MAX_LEN - len(suffix) - 20
        text = text[:limit].rsplit("\n", 1)[0] + suffix
    return text
