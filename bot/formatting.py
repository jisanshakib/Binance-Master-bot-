"""UTC + Asia/Dhaka formatting, money formatting, and 5 distinct event templates (§4)."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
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
LEADERBOARD_DELAY_NOTE_THRESHOLD_MINUTES = 15
LEADERBOARD_STALE_THRESHOLD_HOURS = 2
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SEASON_EXTRACT_RE = re.compile(r"\bSeason\s+(\d+)\b", re.IGNORECASE)
_SEASON_SHORT_RE = re.compile(r"\bS(\d+)\b")
_BN_MONTHS_SHORT = (
    "",
    "জানু",
    "ফেব্রু",
    "মার্চ",
    "এপ্রি",
    "মে",
    "জুন",
    "জুলা",
    "আগ",
    "সেপ্টে",
    "অক্টো",
    "নভে",
    "ডিসে",
)
_KEYCAP_DIGITS = ("0️⃣", "1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣")
_DEFI_DIVIDER = "━━━━━━━━━━━━"
_BN_MONTHS = (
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


def format_dhaka_date_clock_alpha(dt: datetime | None, lang: str = "en") -> str:
    """Short Asia/Dhaka date + clock for locked Alpha Trading cards (no comma).

    EN: '15 Dec 19:00 Dhaka'
    BN: '15 Dec সন্ধ্যা ৭:০০'
    """
    norm = normalize_lang(lang)
    if dt is None:
        return t(norm, "not_published")
    dhaka_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    date_part = dhaka_dt.strftime("%d %b").lstrip("0")
    clock_part = format_dhaka_clock_only(dt, norm)
    if norm == "bn":
        return f"{date_part} {clock_part}"
    return f"{date_part} {clock_part} Dhaka"


def format_dhaka_date_only(dt: datetime | None) -> str:
    """Short Asia/Dhaka calendar date, e.g. '5 Jan' or '15 Dec'."""
    if dt is None:
        return ""
    dhaka_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    return dhaka_dt.strftime("%d %b").lstrip("0")


def format_dhaka_date_range_short(start_dt: datetime, end_dt: datetime) -> str:
    """Short Asia/Dhaka date range for Alpha rounds: '15–22 Dec' or '28 Dec–4 Jan'."""
    s_dhaka = ensure_utc(start_dt).astimezone(DHAKA_TZ)
    e_dhaka = ensure_utc(end_dt).astimezone(DHAKA_TZ)
    if s_dhaka.year == e_dhaka.year and s_dhaka.month == e_dhaka.month:
        return f"{s_dhaka.day}–{e_dhaka.day} {e_dhaka.strftime('%b')}"
    return f"{s_dhaka.day} {s_dhaka.strftime('%b')}–{e_dhaka.day} {e_dhaka.strftime('%b')}"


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


def _format_dhaka_24h_or_date(
    dt: datetime, today_dhaka: date, *, include_tz: bool = False
) -> str:
    """Format Dhaka 24h time ('10:59' or '14 Dec 10:59' when not today), optionally suffixed 'Dhaka'."""
    dhaka_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    hhmm = dhaka_dt.strftime("%H:%M")
    tz_tail = " Dhaka" if include_tz else ""
    if dhaka_dt.date() == today_dhaka:
        return f"{hhmm}{tz_tail}"
    return f"{dhaka_dt.day} {dhaka_dt.strftime('%b')} {hhmm}{tz_tail}"


def _format_dhaka_short_clock_or_date(
    dt: datetime, today_dhaka: date, norm: str
) -> str:
    """Format compact Asia/Dhaka time-of-day (with short date prefix only when not today).

    Same day: BN 'বিকাল ৫:৫৯', EN '17:59'
    Other day: BN '১৪ ডিসে রাত ১১:৫৯', EN '14 Dec 23:59'
    """
    dhaka_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    clock_str = format_dhaka_clock_only(dt, norm)
    if dhaka_dt.date() == today_dhaka:
        return clock_str
    if norm == "bn":
        day_bn = to_bn_digits(dhaka_dt.day)
        mon_bn = _BN_MONTHS_SHORT[dhaka_dt.month]
        return f"{day_bn} {mon_bn} {clock_str}"
    return f"{dhaka_dt.day} {dhaka_dt.strftime('%b')} {clock_str}"


def format_leaderboard_time_clarity(
    data_at: datetime | None,
    received_at: datetime | None,
    lang: str = "en",
    *,
    now_utc: datetime | None = None,
    manual_suffix: str = "",
    is_manual: bool = False,
    is_ended: bool = False,
    check_age_against_now: bool = True,
) -> list[str]:
    """Render owner-locked SINGLE short Spot leaderboard time line (BN + EN).

    Fresh (<= 2h old, or manual/ended):
      BN: 🕐 বিকাল ৫:৫৯-এর হিসাব
      EN: 🕐 Data as of 17:59
    Late (> 2h old at render):
      BN: 🕐 বিকাল ৫:৫৯-এর হিসাব · Binance দেরিতে দিয়েছে
      EN: 🕐 Data as of 17:59 · Binance published late

    Includes short Dhaka date prefix only when the stamp's Asia/Dhaka date is not today.
    Never prints received-time or a second stale-age / ~1h warning line.
    """
    norm = normalize_lang(lang)
    d_dt = _parse_iso_or_utc_dt(data_at)
    r_dt = _parse_iso_or_utc_dt(received_at)
    if d_dt is None and r_dt is None:
        return []
    if d_dt is None:
        d_dt = r_dt
    if r_dt is None:
        r_dt = d_dt
    assert d_dt is not None and r_dt is not None

    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    today_dhaka = now_dt.astimezone(DHAKA_TZ).date()

    time_str = escape(_format_dhaka_short_clock_or_date(d_dt, today_dhaka, norm))
    msuf = escape(manual_suffix) if manual_suffix else ""

    if norm == "bn":
        line = f"🕐 {time_str}-এর হিসাব{msuf}"
    else:
        line = f"🕐 Data as of {time_str}{msuf}"

    data_age = (now_dt - d_dt) if check_age_against_now else (r_dt - d_dt)
    if (
        not is_manual
        and not is_ended
        and data_age > timedelta(hours=LEADERBOARD_STALE_THRESHOLD_HOURS)
    ):
        if norm == "bn":
            line += " · Binance দেরিতে দিয়েছে"
        else:
            line += " · Binance published late"
    return [line]


def format_dhaka_event_datetime_short(
    dt: datetime | None,
    lang: str = "en",
    *,
    include_year: bool = False,
) -> str:
    """Compact Dhaka event date+time without trailing 'Dhaka' (for inline countdown tails).

    BN: '১৭ ডিসেম্বর বিকাল ৪:০০' (or '২৯ জানুয়ারি ২০২৭' when date-only / include_year)
    EN: '17 Dec 16:00'
    """
    norm = normalize_lang(lang)
    if dt is None:
        return t(norm, "not_published")
    dhaka_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    clock_str = format_dhaka_clock_only(dt, norm)
    if norm == "bn":
        day_bn = to_bn_digits(dhaka_dt.day)
        month_bn = _BN_MONTHS[dhaka_dt.month]
        year_part = f" {to_bn_digits(dhaka_dt.year)}" if include_year else ""
        return f"{day_bn} {month_bn}{year_part} {clock_str}"
    year_part = f" {dhaka_dt.year}" if include_year else ""
    return f"{dhaka_dt.day} {dhaka_dt.strftime('%b')}{year_part} {clock_str}"


def format_dhaka_date_with_year(dt: datetime | None, lang: str = "en") -> str:
    """Format Dhaka calendar date with year (e.g. '২৯ জানুয়ারি ২০২৭' / '29 Jan 2027')."""
    norm = normalize_lang(lang)
    if dt is None:
        return t(norm, "not_published")
    dhaka_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    if norm == "bn":
        return f"{to_bn_digits(dhaka_dt.day)} {_BN_MONTHS[dhaka_dt.month]} {to_bn_digits(dhaka_dt.year)}"
    return f"{dhaka_dt.day} {dhaka_dt.strftime('%b')} {dhaka_dt.year}"


def format_leaderboard_countdown_line(
    event: dict[str, Any],
    lang: str = "en",
    *,
    now_utc: datetime | None = None,
    is_final: bool = False,
) -> str | None:
    """Live single-line countdown for regular & final leaderboard notifications (computed at send time).

    BN running: '🟢 শেষ হতে বাকি ২ দিন ১ ঘণ্টা ৫৯ মিনিট · শেষ ১৭ ডিসেম্বর বিকাল ৪:০০'
    EN running: '🟢 Ends in 2d 1h 59m · Ends 17 Dec 16:00'
    BN ended/final: '⚪ শেষ হয়ে গেছে · শেষ ১৭ ডিসেম্বর বিকাল ৪:০০'
    EN ended/final: '⚪ Ended · Ends 17 Dec 16:00'
    """
    norm = normalize_lang(lang)
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    s_dt = _parse_iso_or_utc_dt(event.get("start_at"))
    e_dt = _parse_iso_or_utc_dt(event.get("end_at"))
    st = str(event.get("status") or "running").lower()

    include_yr = bool(
        e_dt is not None
        and e_dt.astimezone(DHAKA_TZ).year != now_dt.astimezone(DHAKA_TZ).year
    )

    if is_final or st == "ended" or (e_dt is not None and now_dt >= e_dt):
        if e_dt is not None:
            e_disp = escape(format_dhaka_event_datetime_short(e_dt, norm, include_year=include_yr))
            return (
                f"⚪ শেষ হয়ে গেছে · শেষ {e_disp}"
                if norm == "bn"
                else f"⚪ Ended · Ended {e_disp}"
            )
        return "⚪ শেষ হয়ে গেছে" if norm == "bn" else "⚪ Ended"

    if st == "upcoming" or (s_dt is not None and now_dt < s_dt):
        if s_dt is None:
            return None
        cd = escape(format_countdown_duration(s_dt - now_dt, norm))
        s_yr = s_dt.astimezone(DHAKA_TZ).year != now_dt.astimezone(DHAKA_TZ).year
        s_disp = escape(format_dhaka_event_datetime_short(s_dt, norm, include_year=s_yr))
        return (
            f"🟡 শুরু হতে বাকি {cd} · শুরু {s_disp}"
            if norm == "bn"
            else f"🟡 Starts in {cd} · Starts {s_disp}"
        )

    if e_dt is None:
        return None
    cd = escape(format_countdown_duration(e_dt - now_dt, norm))
    e_disp = escape(format_dhaka_event_datetime_short(e_dt, norm, include_year=include_yr))
    return (
        f"🟢 শেষ হতে বাকি {cd} · শেষ {e_disp}"
        if norm == "bn"
        else f"🟢 Ends in {cd} · Ends {e_disp}"
    )


def format_dhaka_event_datetime(dt: datetime | None, lang: str = "en") -> str:
    """Format event start/end time in Asia/Dhaka with Bengali month & numerals in BN.

    BN: '১৭ ডিসেম্বর বিকাল ৪:০০ Dhaka'
    EN: '17 Dec 16:00 Dhaka'
    """
    norm = normalize_lang(lang)
    if dt is None:
        return t(norm, "not_published")
    dhaka_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    clock_str = format_dhaka_clock_only(dt, norm)
    if norm == "bn":
        day_bn = to_bn_digits(dhaka_dt.day)
        month_bn = _BN_MONTHS[dhaka_dt.month]
        return f"{day_bn} {month_bn} {clock_str} Dhaka"
    return f"{dhaka_dt.day} {dhaka_dt.strftime('%b')} {clock_str} Dhaka"


def format_countdown_duration(
    delta: timedelta | float | int, lang: str = "en"
) -> str:
    """Format a live countdown duration per owner-locked rules (BN numerals in BN, EN in EN).

    >= 1 day : 'X দিন Y ঘণ্টা Z মিনিট' (BN) / 'Xd Yh Zm' (EN)
    < 1 day  : 'Y ঘণ্টা Z মিনিট' (BN) / 'Yh Zm' (EN)
    < 1 hour : 'Z মিনিট' (BN) / 'Zm' (EN)
    """
    norm = normalize_lang(lang)
    total_seconds = (
        int(delta.total_seconds()) if isinstance(delta, timedelta) else int(delta)
    )
    if total_seconds <= 0:
        total_minutes = 0
    else:
        total_minutes = max(1, total_seconds // 60)

    days = total_minutes // 1440
    hours = (total_minutes % 1440) // 60
    minutes = total_minutes % 60

    if norm == "bn":
        if days >= 1:
            return (
                f"{to_bn_digits(days)} দিন "
                f"{to_bn_digits(hours)} ঘণ্টা "
                f"{to_bn_digits(minutes)} মিনিট"
            )
        if hours >= 1:
            return f"{to_bn_digits(hours)} ঘণ্টা {to_bn_digits(minutes)} মিনিট"
        return f"{to_bn_digits(minutes)} মিনিট"

    if days >= 1:
        return f"{days}d {hours}h {minutes}m"
    if hours >= 1:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def build_event_countdown_lines(
    status: str,
    start_at: Any,
    end_at: Any,
    lang: str = "en",
    *,
    now_utc: datetime | None = None,
    running_label_bn: str = "চলছে",
    running_label_en: str = "Running",
    upcoming_label_bn: str = "আসন্ন",
    upcoming_label_en: str = "Upcoming",
    end_prefix_bn: str = "শেষ",
    end_prefix_en: str = "Ends",
    start_prefix_bn: str = "শুরু",
    start_prefix_en: str = "Starts",
    omit_when_unknown: bool = False,
) -> list[str]:
    """Compute fresh live status + countdown + Dhaka target-time lines at render/send time.

    BN running:
      🟢 চলছে · শেষ হতে বাকি ২ দিন ৫ ঘণ্টা ১২ মিনিট
      শেষ: ১৭ ডিসেম্বর বিকাল ৪:০০ Dhaka
    EN running:
      🟢 Running · Ends in 2d 5h 12m
      Ends: 17 Dec 16:00 Dhaka
    """
    norm = normalize_lang(lang)
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    s_dt = _parse_iso_or_utc_dt(start_at)
    e_dt = _parse_iso_or_utc_dt(end_at)
    st = str(status or "running").lower()

    def _ended_lines() -> list[str]:
        ended_line = "⚪ শেষ হয়ে গেছে" if norm == "bn" else "⚪ Ended"
        if e_dt is not None:
            e_disp = escape(format_dhaka_event_datetime(e_dt, norm))
            tail = (
                f"{end_prefix_bn}: {e_disp}"
                if norm == "bn"
                else f"{end_prefix_en}: {e_disp}"
            )
            return [ended_line, tail]
        if omit_when_unknown:
            return []
        return [ended_line]

    if st == "ended":
        return _ended_lines()

    if st == "upcoming" or (s_dt is not None and now_dt < s_dt):
        if s_dt is not None and s_dt > now_dt:
            cd = escape(format_countdown_duration(s_dt - now_dt, norm))
            s_disp = escape(format_dhaka_event_datetime(s_dt, norm))
            if norm == "bn":
                return [
                    f"🟡 {upcoming_label_bn} · শুরু হতে বাকি {cd}",
                    f"{start_prefix_bn}: {s_disp}",
                ]
            return [
                f"🟡 {upcoming_label_en} · Starts in {cd}",
                f"{start_prefix_en}: {s_disp}",
            ]
        if s_dt is None:
            if omit_when_unknown:
                return []
            return [f"🟡 {upcoming_label_bn}" if norm == "bn" else f"🟡 {upcoming_label_en}"]

    if e_dt is not None:
        if now_dt >= e_dt:
            return _ended_lines()
        cd = escape(format_countdown_duration(e_dt - now_dt, norm))
        e_disp = escape(format_dhaka_event_datetime(e_dt, norm))
        if norm == "bn":
            return [
                f"🟢 {running_label_bn} · শেষ হতে বাকি {cd}",
                f"{end_prefix_bn}: {e_disp}",
            ]
        return [
            f"🟢 {running_label_en} · Ends in {cd}",
            f"{end_prefix_en}: {e_disp}",
        ]

    if omit_when_unknown:
        return []
    return [f"🟢 {running_label_bn}" if norm == "bn" else f"🟢 {running_label_en}"]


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


def format_whole_usd(value: Decimal | int | float | str) -> str:
    """Format USD cutoff strictly as whole dollars with thousands separators and zero decimals (Section 3.2)."""
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    rounded = dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return f"${int(rounded):,}"


def format_after_1000_users_line(
    after_count: int,
    lang: str,
    *,
    rank_1001_volume: Decimal | int | float | str | None = None,
) -> str:
    """Pure renderer for the locked 👥 After Top 1,000 line with optional Rank 1,001 cutoff volume."""
    norm = normalize_lang(lang)
    cnt_int = int(after_count)
    r1001_dec: Decimal | None = None
    if rank_1001_volume is not None and str(rank_1001_volume).strip() != "":
        try:
            r1001_dec = (
                rank_1001_volume
                if isinstance(rank_1001_volume, Decimal)
                else Decimal(str(rank_1001_volume).replace(",", "").replace("$", "").strip())
            )
            if not r1001_dec.is_finite() or r1001_dec <= 0:
                r1001_dec = None
        except (InvalidOperation, ValueError):
            r1001_dec = None

    if r1001_dec is not None:
        cutoff_s = escape(format_whole_usd(r1001_dec))
        if norm == "bn":
            return f"👥 Top 1,000-এর পরে: <b>{cnt_int:,} জন</b> · Rank 1,001-এর volume: <b>{cutoff_s}</b>"
        return f"👥 After Top 1,000: <b>{cnt_int:,} users</b> · Rank 1,001 volume: <b>{cutoff_s}</b>"

    if norm == "bn":
        cnt_bn = escape(to_bn_digits(f"{cnt_int:,}"))
        return f"👥 Top 1,000-এর পরে: <b>{cnt_bn} জন</b>"
    return f"👥 After Top 1,000: <b>{cnt_int:,} users</b>"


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
    received_at: datetime | None = None,
    after_1000_count: int | None = None,
    after_1000_total_volume: Decimal | int | float | str | None = None,
    rank_1001_volume: Decimal | int | float | str | None = None,
    ranked_total: int | None = None,
    price_quote: TokenPriceQuote | None = None,
    is_final: bool = False,
    detail_en: dict[str, Any] | None = None,
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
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
    eff_r1001: Decimal | None = None
    if rank_1001_volume is not None and str(rank_1001_volume).strip() != "":
        try:
            eff_r1001 = (
                rank_1001_volume
                if isinstance(rank_1001_volume, Decimal)
                else Decimal(str(rank_1001_volume))
            )
        except (InvalidOperation, ValueError):
            eff_r1001 = None
    eff_updated = binance_updated_at
    eff_received = received_at
    pool_amt, token_sym, cap = extract_proportional_tier(det, event)
    if (pool_amt is None or not token_sym) and detail_en is not None and detail_en is not det:
        en_pool, en_tok, en_cap = extract_proportional_tier(detail_en, event)
        if pool_amt is None:
            pool_amt = en_pool
        if not token_sym:
            token_sym = en_tok
        if cap is None:
            cap = en_cap
    under_1000 = False

    cached_stats = get_cached_after_1000_stats(snapshot, det, event)
    if cached_stats is None and detail_en is not None and detail_en is not det:
        cached_stats = get_cached_after_1000_stats(snapshot, detail_en, event)
    cached_per_1000: Decimal | None = None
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
            if eff_r1001 is None and cached_stats.get("rank_1001_volume") is not None:
                eff_r1001 = cached_stats.get("rank_1001_volume")
            if eff_ranked is None:
                eff_ranked = cached_stats.get("ranked_total")
        if eff_updated is None:
            eff_updated = cached_stats.get("leaderboard_updated_at")
        if eff_received is None:
            eff_received = cached_stats.get("received_at")
        if cached_stats.get("reward_per_1000") is not None:
            cached_per_1000 = cached_stats.get("reward_per_1000")
            token_sym = token_sym or cached_stats.get("token")
            cap = cap if cap is not None else cached_stats.get("cap_per_user")

    if eff_updated is None and snapshot is not None:
        eff_updated = snapshot.get("binance_updated_at") or snapshot.get("fetched_at")
    if eff_received is None and snapshot is not None:
        eff_received = snapshot.get("received_at") or snapshot.get("fetched_at")
    if eff_received is None:
        eff_received = eff_updated

    if (
        not under_1000
        and (eff_count is None or eff_count == 0)
        and eff_ranked is not None
        and 0 < int(eff_ranked) <= 1000
    ):
        under_1000 = True

    if is_final:
        header_line = f"🏆 <b>{short_name} Final Leaderboard Update</b>"
    elif norm == "bn":
        header_line = f"🏆 <b>{short_name} লিডারবোর্ড আপডেট</b>"
    else:
        header_line = f"🏆 <b>{short_name} Leaderboard Updated</b>"

    countdown_line = format_leaderboard_countdown_line(
        event, norm, now_utc=now_utc, is_final=is_final
    )
    header_group = [header_line, countdown_line] if countdown_line else [header_line]
    if is_final:
        header_group.append(
            "Event শেষ হওয়ার পর Binance leaderboard আবার update করেছে।"
            if norm == "bn"
            else "Binance updated the leaderboard after the event ended."
        )

    stats_lines: list[str] = []
    if eff_count is not None and int(eff_count) > 0 and eff_vol is not None and eff_vol > 0:
        cnt_int = int(eff_count)
        vol_str = escape(format_usd_compact(eff_vol))
        stats_lines.append(format_after_1000_users_line(cnt_int, norm, rank_1001_volume=eff_r1001))
        if norm == "bn":
            stats_lines.append(f"📈 মোট volume: <b>{vol_str}</b>")
        else:
            stats_lines.append(f"📈 Total volume: <b>{vol_str}</b>")

        per_1000_val: Decimal | None = None
        if pool_amt is not None and pool_amt > 0 and token_sym:
            per_1000_val = (pool_amt / eff_vol) * Decimal("1000")
        elif cached_per_1000 is not None and cached_per_1000 > 0 and token_sym:
            per_1000_val = cached_per_1000

        if per_1000_val is not None and token_sym:
            per_val = escape(
                format_per_1000_value_only(
                    per_1000_val,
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
            if (
                show_price_unavailable
                and not is_stablecoin_token(str(token_sym))
                and not _is_fresh_non_stable_price_quote(price_quote, str(token_sym))
            ):
                stats_lines.append(format_price_unavailable_line(str(token_sym), norm))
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

    link_label = "অফিসিয়াল লিংক" if norm == "bn" else "Official Link"
    link_html = format_official_hyperlink(
        event.get("official_url"),
        norm,
        with_icon=True,
        label=link_label,
    )
    time_lines = format_leaderboard_time_clarity(
        eff_updated,
        eff_received,
        norm,
        now_utc=now_utc,
        is_ended=False,
        check_age_against_now=(now_utc is not None),
    )
    if not time_lines:
        time_lines = [f"🕐 {escape(t(norm, 'not_published'))}"]
    footer_lines = time_lines + [link_html]

    return "\n\n".join(["\n".join(header_group), "\n".join(stats_lines), "\n".join(footer_lines)])


def render_spot_countdown_alert(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    remaining_minutes: int,
    *,
    snapshot: dict[str, Any] | None = None,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    detail_en: dict[str, Any] | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Locked Internal (Spot) Ending Countdown alert template (2:00, 1:30, 1:00, 0:30 remaining).

    Latest snapshot & price at send time; hides $ if stale/unlisted;
    omits after-1,000 lines honestly if snapshot unavailable or under 1,000.
    """
    norm = normalize_lang(lang)
    det = detail or {}
    short_name = escape(extract_short_event_label(det, event))

    rem_labels_bn = {
        120: "২ ঘণ্টা",
        90: "১ ঘণ্টা ৩০ মিনিট",
        60: "১ ঘণ্টা",
        30: "৩০ মিনিট",
    }
    rem_labels_en = {
        120: "2 hours",
        90: "1 hour 30 minutes",
        60: "1 hour",
        30: "30 minutes",
    }
    rem_str = (
        rem_labels_bn.get(int(remaining_minutes), f"{to_bn_digits(int(remaining_minutes))} মিনিট")
        if norm == "bn"
        else rem_labels_en.get(int(remaining_minutes), f"{int(remaining_minutes)} minutes")
    )

    if norm == "bn":
        group1 = [f"⏰ <b>{short_name} শেষ হতে আর মাত্র {escape(rem_str)}!</b>"]
    else:
        group1 = [f"⏰ <b>Only {escape(rem_str)} left until {short_name} ends!</b>"]

    group2: list[str] = []
    after_stats = get_cached_after_1000_stats(snapshot, det, event)
    if (
        (after_stats is None or after_stats.get("reward_per_1000") is None)
        and detail_en is not None
        and detail_en is not det
    ):
        en_stats = get_cached_after_1000_stats(snapshot, detail_en, event)
        if en_stats is not None:
            after_stats = en_stats
    if (
        after_stats is not None
        and after_stats.get("status") != "under_1000"
        and after_stats.get("after_1000_count") is not None
        and int(after_stats["after_1000_count"]) > 0
        and after_stats.get("after_1000_total_volume") is not None
        and after_stats["after_1000_total_volume"] > 0
    ):
        cnt_int = int(after_stats["after_1000_count"])
        vol_str = escape(format_usd_compact(after_stats["after_1000_total_volume"]))
        if after_stats.get("reward_per_1000") is not None and after_stats.get("token"):
            tok_str = str(after_stats["token"])
            per_val = escape(
                format_per_1000_value_only(
                    after_stats["reward_per_1000"],
                    tok_str,
                    price_quote=price_quote,
                )
            )
            if norm == "bn":
                group2.append(f"🎁 প্রতি 1,000 volume-এ এখন <b>{per_val}</b>")
            else:
                group2.append(f"🎁 Per 1,000 volume now: <b>{per_val}</b>")
            cap = after_stats.get("cap_per_user")
            if cap is not None:
                cap_val = escape(
                    format_cap_value_only(cap, tok_str, price_quote=price_quote)
                )
                group2.append(f"🔒 Cap: {cap_val}")
            if (
                show_price_unavailable
                and not is_stablecoin_token(tok_str)
                and not _is_fresh_non_stable_price_quote(price_quote, tok_str)
            ):
                group2.append(format_price_unavailable_line(tok_str, norm))
        cd_r1001 = after_stats.get("rank_1001_volume")
        r1001_suffix = ""
        if cd_r1001 is not None and str(cd_r1001).strip() != "":
            try:
                cd_r1001_dec = cd_r1001 if isinstance(cd_r1001, Decimal) else Decimal(str(cd_r1001))
                if cd_r1001_dec.is_finite() and cd_r1001_dec > 0:
                    r1001_s = escape(format_whole_usd(cd_r1001_dec))
                    if norm == "bn":
                        r1001_suffix = f" · Rank 1,001-এর volume: <b>{r1001_s}</b>"
                    else:
                        r1001_suffix = f" · Rank 1,001 volume: <b>{r1001_s}</b>"
            except (InvalidOperation, ValueError):
                r1001_suffix = ""
        if norm == "bn":
            cnt_disp = f"{cnt_int:,}" if r1001_suffix else escape(to_bn_digits(f"{cnt_int:,}"))
            group2.append(f"👥 Top 1,000-এর পরে: {cnt_disp} জন · {vol_str} volume{r1001_suffix}")
        else:
            group2.append(f"👥 After Top 1,000: {cnt_int:,} users · {vol_str} volume{r1001_suffix}")

    end_at = event.get("end_at")
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    if isinstance(end_at, datetime):
        cd_lines = build_event_countdown_lines(
            str(event.get("status") or "running"),
            event.get("start_at"),
            end_at,
            norm,
            now_utc=now_dt,
            omit_when_unknown=True,
        )
        group2.extend(cd_lines)

    link_html = format_official_hyperlink(event.get("official_url"), norm, with_icon=True)
    if norm == "bn":
        group3 = [
            "⚡ দ্রুত Join করে volume বাড়াও, সময় শেষ হলেই হিসাব বন্ধ!",
            link_html,
        ]
    else:
        group3 = [
            "⚡ Join now and boost your volume before tracking closes!",
            link_html,
        ]

    return "\n\n".join("\n".join(g) for g in (group1, group2, group3) if g)


def render_event_ended_notification(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    *,
    snapshot: dict[str, Any] | None = None,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    detail_en: dict[str, Any] | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Immediate event-ended notification (all categories; shows ≈$ on non-stablecoin amounts when fresh)."""
    norm = normalize_lang(lang)
    det = detail or {}
    if event.get("event_type") == "alpha_trading":
        return render_alpha_trading_notification_short(
            event,
            det,
            norm,
            kind="ended",
            price_quote=price_quote,
            now_utc=now_utc,
            show_price_unavailable=show_price_unavailable,
        )

    is_spot = event.get("event_type") == "spot_tournament"
    display_name = escape(
        extract_short_event_label(det, event)
        if is_spot
        else str(det.get("title") or det.get("short_title") or "Binance Event").strip()
    )
    prize_raw = str(event.get("prize_pool_text") or "").strip() or t(norm, "not_published")
    prize_disp, parsed_pool_tok, pool_missing_usd = format_nonstable_reward_value(
        prize_raw,
        event.get("prize_pool_amount"),
        event.get("prize_token"),
        price_quote=price_quote,
    )

    end_str = escape(format_dhaka_date_clock_alpha(event.get("end_at"), norm))

    after_lines: list[str] = []
    if is_spot:
        after_stats = get_cached_after_1000_stats(snapshot, det, event)
        if (
            (after_stats is None or after_stats.get("reward_per_1000") is None)
            and detail_en is not None
            and detail_en is not det
        ):
            en_stats = get_cached_after_1000_stats(snapshot, detail_en, event)
            if en_stats is not None:
                after_stats = en_stats
        if (
            after_stats is not None
            and after_stats.get("status") != "under_1000"
            and after_stats.get("reward_per_1000") is not None
            and after_stats.get("token")
        ):
            tok_s = str(after_stats["token"])
            per_v = escape(
                format_per_1000_value_only(
                    after_stats["reward_per_1000"], tok_s, price_quote=price_quote
                )
            )
            if norm == "bn":
                after_lines.append(f"🎁 প্রতি 1,000 volume-এ: <b>{per_v}</b>")
            else:
                after_lines.append(f"🎁 Per 1,000 volume: <b>{per_v}</b>")
            cap_v = after_stats.get("cap_per_user")
            if cap_v is not None:
                cap_fmt = escape(format_cap_value_only(cap_v, tok_s, price_quote=price_quote))
                after_lines.append(f"🔒 Cap: {cap_fmt}")

    if norm == "bn":
        group1 = [f"🏁 <b>{display_name} শেষ হয়ে গেছে</b>"]
        group2 = [
            f"💰 প্রাইজ পুল: <b>{prize_disp}</b>",
            *after_lines,
            f"🕐 শেষ সময়: {end_str}",
        ]
        if is_spot:
            group2.append(
                "ℹ️ চূড়ান্ত লিডারবোর্ড এখনো আপডেট হতে পারে — চূড়ান্ত আপডেট এলে জানিয়ে দেওয়া হবে।"
            )
    else:
        group1 = [f"🏁 <b>{display_name} Has Ended</b>"]
        group2 = [
            f"💰 Prize Pool: <b>{prize_disp}</b>",
            *after_lines,
            f"🕐 Ended: {end_str}",
        ]
        if is_spot:
            group2.append(
                "ℹ️ Final leaderboard may still update — we'll notify you once it settles."
            )

    if show_price_unavailable:
        miss_tok = parsed_pool_tok
        if not miss_tok and is_spot:
            _, prop_t, _ = extract_proportional_tier(det, event)
            miss_tok = prop_t or event.get("prize_token")
        if miss_tok and not is_stablecoin_token(str(miss_tok)) and not _is_fresh_non_stable_price_quote(price_quote, str(miss_tok)):
            group2.append(format_price_unavailable_line(str(miss_tok), norm))

    group3 = [format_official_hyperlink(event.get("official_url"), norm, with_icon=True)]
    return "\n\n".join("\n".join(g) for g in (group1, group2, group3) if g)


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
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return str(value)
    if not dec.is_finite():
        return ""
    sign = "-" if dec < 0 else ""
    abs_dec = abs(dec)
    with localcontext() as ctx:
        ctx.prec = 50
        quant = Decimal(10) ** (-max_decimals)
        if abs_dec == abs_dec.to_integral_value():
            return f"{sign}{int(abs_dec):,}"
        normalized = abs_dec.quantize(quant).normalize()
    s = format(normalized, "f")
    if "." in s:
        whole, frac = s.split(".", 1)
        return f"{sign}{int(whole):,}.{frac}"
    return f"{sign}{int(s):,}"


def format_money(amount: Decimal | int | float | str | None, token: str | None, lang: str = "en") -> str:
    """Always keep the token symbol with the amount (§0.4)."""
    if amount is None or not token:
        return t(lang, "not_published")
    return f"{format_decimal(amount)} {token.strip()}"


def format_usd_amount(value: Decimal | int | float | str) -> str:
    """Format USD total volume cleanly with commas and zero scientific notation (e.g. $267,000)."""
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if not dec.is_finite():
        return "$0"
    sign = "-" if dec < 0 else ""
    abs_dec = abs(dec)
    with localcontext() as ctx:
        ctx.prec = 50
        if abs_dec == abs_dec.to_integral_value():
            return f"{sign}${int(abs_dec):,}"
        rounded = abs_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if rounded == rounded.to_integral_value():
        return f"{sign}${int(rounded):,}"
    s = format(rounded, "f")
    whole, frac = s.split(".", 1)
    return f"{sign}${int(whole):,}.{frac}"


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


def format_price_unavailable_line(token: str | None, lang: str = "en") -> str:
    """Explicit BN/EN unavailable-price line (Section 5.3) — never silently omit USDT."""
    norm = normalize_lang(lang)
    tok = str(token or "").strip().lstrip("$").upper() or "TOKEN"
    if norm == "bn":
        return f"💱 {escape(tok)}-এর দাম এখন পাওয়া যাচ্ছে না, USDT value একটু পরে আবার দেখুন"
    return f"💱 {escape(tok)} price unavailable right now, check the USDT value again shortly"


def _is_fresh_non_stable_price_quote(
    price_quote: TokenPriceQuote | None, token: str | None
) -> bool:
    """Return True ONLY when price_quote is a fresh (not stale), positive, non-stable quote."""
    if price_quote is None or price_quote.is_stable or price_quote.is_stale or price_quote.price_usdt <= 0:
        return False
    tok_norm = str(token or "").strip().lstrip("$").upper()
    if is_stablecoin_token(tok_norm):
        return False
    if tok_norm and price_quote.token and tok_norm != str(price_quote.token).strip().upper():
        return False
    return True


def extract_nonstable_amount_and_token(
    raw_text: Any,
    fallback_amt: Decimal | int | float | str | None = None,
    fallback_tok: str | None = None,
) -> tuple[Decimal | None, str | None]:
    """Extract (amount, non-stable token symbol) if raw_text denotes a token amount (not USD)."""
    txt = str(raw_text or "").strip()
    if txt and "$" not in txt:
        m = re.match(r"^\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([A-Za-z][A-Za-z0-9._-]{0,19})\b", txt)
        if m:
            try:
                dec = Decimal(m.group(1).replace(",", ""))
                tok = m.group(2).strip().upper()
                if dec > 0 and tok and not is_stablecoin_token(tok):
                    return dec, tok
            except InvalidOperation:
                pass
    if fallback_amt is not None and fallback_tok:
        tok = str(fallback_tok).strip().lstrip("$").upper()
        if tok and not is_stablecoin_token(tok):
            try:
                dec = fallback_amt if isinstance(fallback_amt, Decimal) else Decimal(str(fallback_amt))
                if dec > 0:
                    return dec, tok
            except InvalidOperation:
                pass
    return None, None


def format_nonstable_reward_value(
    raw_text: Any,
    fallback_amt: Decimal | int | float | str | None = None,
    fallback_tok: str | None = None,
    *,
    price_quote: TokenPriceQuote | None = None,
    paren: bool = False,
) -> tuple[str, str | None, bool]:
    """Return (escaped_text, nonstable_token, missing_usdt) attaching ≈ $ when fresh price matches."""
    disp = str(raw_text or "").strip()
    amt, tok = extract_nonstable_amount_and_token(raw_text, fallback_amt, fallback_tok)
    if amt is None or not tok:
        return escape(disp), None, False
    if _is_fresh_non_stable_price_quote(price_quote, tok) and price_quote is not None:
        usd = format_usd_value(amt * price_quote.price_usdt)
        if paren:
            return f"{escape(disp)} (≈ {escape(usd)})", tok, False
        return f"{escape(disp)} ≈ {escape(usd)}", tok, False
    return escape(disp), tok, True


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
    if not dec.is_finite():
        return "0"
    sign = "-" if dec < 0 else ""
    abs_dec = abs(dec)
    with localcontext() as ctx:
        ctx.prec = 50
        if abs_dec >= Decimal("100"):
            rounded = abs_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            return f"{sign}{int(rounded):,}"
        if abs_dec >= Decimal("1"):
            rounded = abs_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            s = format(rounded, "f")
        else:
            rounded = abs_dec.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            s = format(rounded, "f")
    if "." in s:
        whole, frac = s.split(".", 1)
        frac = frac.rstrip("0")
        return f"{sign}{int(whole):,}.{frac}" if frac else f"{sign}{int(whole):,}"
    return f"{sign}{int(s):,}"


def _val(value: Any, lang: str) -> str:
    if value is None:
        return escape(t(lang, "not_published"))
    s = str(value).strip()
    if not s:
        return escape(t(lang, "not_published"))
    return escape(s)


def _status_label(status: str, lang: str) -> str:
    return t(lang, f"status_{status}")


def get_defi_equal_share_sessions(
    event: dict[str, Any],
    detail: dict[str, Any] | None = None,
    vault: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Determine equal-share scope per session (never conflates 1 equal-share session with whole event).

    Returns (scope, equal_share_sessions):
      - ('all', eq_sessions)     : single-vault equal-share OR every session is equal-share
      - ('partial', eq_sessions) : multi-session DeFi where only some sessions are equal-share
      - ('none', [])             : no verified equal-share sessions
    """
    if str(event.get("event_type") or "").lower() != "defi":
        return "none", []
    extra = (detail or {}).get("extra_json") or {}
    raw_sessions = extra.get("sessions")
    sessions = [s for s in raw_sessions if isinstance(s, dict)] if isinstance(raw_sessions, list) else []
    if sessions:
        eq_sessions = [
            s
            for s in sessions
            if s.get("is_equal_share") is True
            or str(s.get("reward_mechanic") or "").strip().lower() == "equal_share"
        ]
        if not eq_sessions:
            return "none", []
        if len(eq_sessions) == len(sessions):
            return "all", eq_sessions
        return "partial", eq_sessions

    if extra.get("is_equal_share") is True:
        return "all", []
    mech = str(extra.get("reward_mechanic") or "").strip().lower()
    if mech == "equal_share":
        return "all", []
    if mech in ("proportional", "apr_boost"):
        return "none", []
    if vault is not None:
        sr = str(vault.get("share_rule") or "").strip().lower()
        if sr in ("equal", "equal_share", "equally_shared"):
            return "all", []
    return "none", []


def is_defi_equal_share(
    event: dict[str, Any],
    detail: dict[str, Any] | None = None,
    vault: dict[str, Any] | None = None,
) -> bool:
    """Return True iff a DeFi event has whole-event or per-session verified equal-share mechanics."""
    scope, _ = get_defi_equal_share_sessions(event, detail, vault)
    return scope in ("all", "partial")


def _clean_session_short_name(session: dict[str, Any], fallback_idx: int = 1) -> str:
    raw = str(session.get("name") or session.get("title") or f"Session {fallback_idx}").strip()
    cleaned = re.sub(
        r"^(?:Session|Promotion|Vault|Pool|Phase|Strategy)\s*[A-Z0-9]+\s*[:\-–—]\s*",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()
    return cleaned or raw


def _compact_defi_session_name(session: dict[str, Any], fallback_idx: int) -> str:
    """Short, readable session label for minimal DeFi cards/lists (e.g. 'Ember', 'BlackOpal', 'FALX')."""
    base = _clean_session_short_name(session, fallback_idx)
    low = base.lower()
    if "falx" in low:
        return "FALX"
    if "blackopal" in low:
        return "BlackOpal"
    if "ember" in low and ("bitwise" in low or "protocol" in low or low == "ember"):
        return "Ember"
    return base


def render_event_button_label(event: dict[str, Any], detail: dict[str, Any], lang: str) -> str:
    """Format button label per §2.3, pinning active equal-share DeFi events with ⭐⭐.

    For multi-session DeFi where only some sessions are equal-share (e.g. RWA Earn FALX):
      BN: '⭐⭐ RWA Earn · FALX সমান ভাগ'
      EN: '⭐⭐ RWA Earn · FALX Equal Share'
    """
    norm = normalize_lang(lang)
    short_title = (detail.get("short_title") or detail.get("title") or "Event").strip()
    if len(short_title) > 28:
        short_title = short_title[:25].rstrip() + "..."
    prize = (event.get("prize_pool_text") or "").strip() or t(norm, "not_published")
    status = event.get("status", "running")
    if status == "ended":
        prefix = f"⚪ [{t(norm, 'ended_prefix')}]"
        date_part = format_short_date(event.get("end_at"))
        return f"{prefix} {short_title} • {prize} • {date_part}"

    eq_scope, eq_sessions = get_defi_equal_share_sessions(event, detail)
    if eq_scope == "partial" and eq_sessions:
        eq_names = "/".join(
            _compact_defi_session_name(s, i) for i, s in enumerate(eq_sessions[:2], start=1)
        )
        if norm == "bn":
            tag = f"{eq_names} সমান ভাগ"
        else:
            tag = f"{eq_names} Equal Share"
        if status == "upcoming":
            return f"⭐⭐ 🟡 {short_title} · {tag}"
        return f"⭐⭐ {short_title} · {tag}"

    is_eq_all = eq_scope == "all"
    if is_eq_all:
        tag = "সমান ভাগ" if norm == "bn" else "Equal Share"
        if status == "upcoming":
            return f"⭐⭐ 🟡 {short_title} · {tag}"
        return f"⭐⭐ {short_title} · {tag}"

    if status == "upcoming":
        date_part = format_short_date(event.get("start_at"))
        return f"🟡 {short_title} • {prize} • {t(norm, 'starts_label')} {date_part}"
    date_part = format_short_date(event.get("end_at"))
    return f"🏆 {short_title} • {prize} • {t(norm, 'ends_label')} {date_part}"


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
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Locked Style 1 Spot Trading Tournament detail card (BN + EN, identical grouping)
    with live countdown and leaderboard time clarity.
    """
    norm = normalize_lang(lang)
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    extra = detail.get("extra_json") or {}

    # Group 1: Title, Prize, Live Status + Countdown + End Time
    short_title = extract_short_spot_title(detail, event, norm)
    prize_pool = str(event.get("prize_pool_text") or "").strip()
    if not prize_pool:
        prize_pool = format_money(
            event.get("prize_pool_amount"), event.get("prize_token"), norm
        )
    prize_disp, pool_tok, pool_missing_usd = format_nonstable_reward_value(
        prize_pool,
        event.get("prize_pool_amount"),
        event.get("prize_token"),
        price_quote=price_quote,
    )
    countdown_lines = build_event_countdown_lines(
        str(event.get("status") or "running"),
        event.get("start_at"),
        event.get("end_at"),
        norm,
        now_utc=now_dt,
    )

    group1 = [
        f"🏆 <b>{escape(short_title)}</b>",
        f"💰 Prize: {prize_disp}",
        *countdown_lines,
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
    lb_recv_ts: datetime | None = None
    is_manual = False
    manual_suffix = ""

    after_stats = get_cached_after_1000_stats(snapshot, detail, event)
    if after_stats is not None:
        is_manual = after_stats.get("source") == "admin_manual"
        manual_suffix = (" (অ্যাডমিন)" if norm == "bn" else " (admin)") if is_manual else ""
        lb_ts = after_stats.get("leaderboard_updated_at") or (
            snapshot.get("binance_updated_at") if snapshot else None
        ) or (snapshot.get("fetched_at") if snapshot else None)
        lb_recv_ts = after_stats.get("received_at") or (
            snapshot.get("received_at") if snapshot else None
        ) or (snapshot.get("fetched_at") if snapshot else None) or lb_ts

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
            group3.append(
                format_after_1000_users_line(
                    cnt_int,
                    norm,
                    rank_1001_volume=after_stats.get("rank_1001_volume"),
                )
            )
            if norm == "bn":
                group3.append(f"📈 মোট volume: <b>{vol_fmt}</b>")
            else:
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

    # Group 4: Leaderboard time clarity (with stale badge if >2h old) + Official link
    group4: list[str] = []
    if lb_ts is not None or lb_recv_ts is not None:
        group4.extend(
            format_leaderboard_time_clarity(
                lb_ts,
                lb_recv_ts,
                norm,
                now_utc=now_dt,
                manual_suffix=manual_suffix,
                is_manual=is_manual,
                is_ended=(str(event.get("status") or "").lower() == "ended"),
            )
        )

    if show_price_unavailable:
        miss_tok = None
        if after_stats is not None and after_stats.get("reward_per_1000") is not None and after_stats.get("token"):
            cand_t = str(after_stats["token"])
            if not is_stablecoin_token(cand_t) and not _is_fresh_non_stable_price_quote(price_quote, cand_t):
                miss_tok = cand_t
        elif pool_tok and pool_missing_usd:
            miss_tok = pool_tok
        if miss_tok:
            group4.append(format_price_unavailable_line(miss_tok, norm))

    group4.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True))

    return "\n\n".join(
        "\n".join(g) for g in (group1, group2, group3, group4) if g
    )


_ALPHA_PERIOD_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)\s*(?:\(?UTC\)?)?\s*"
    r"(?:to|-|–|—|until)\s*"
    r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)\s*(?:\(?UTC\)?)?",
    re.IGNORECASE,
)
_ALPHA_DAY_SPAN_RE = re.compile(
    r"^(?:days?\s+)?(\d+)(?:\s*[-–—]\s*(?:days?\s+)?(\d+))?$",
    re.IGNORECASE,
)
_ALPHA_DAY_PLUS_RE = re.compile(
    r"^(?:days?\s+)?(\d+)\s*(?:\+|onwards|and\s+after)$",
    re.IGNORECASE,
)
_ALPHA_AFTER_DAY_RE = re.compile(
    r"^after\s+days?\s+(\d+)$",
    re.IGNORECASE,
)
_ALPHA_THEREAFTER_RE = re.compile(
    r"^(?:thereafter|remaining\s+days?|rest\s+of\s+(?:the\s+)?(?:round|campaign|event|period)|তারপর)$",
    re.IGNORECASE,
)
_ALPHA_MONEY_RE = re.compile(
    r"^\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([A-Za-z][A-Za-z0-9._-]{0,19})?\b"
)


def _parse_iso_or_utc_dt(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return ensure_utc(raw)
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return ensure_utc(dt)
    except ValueError:
        pass
    no_utc = cleaned.replace("(UTC)", "").replace("UTC", "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(no_utc, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _normalize_alpha_mult(raw: str) -> tuple[Decimal | None, str]:
    """Normalize multiplier string ('2.0x' -> (Decimal('2'), '2x'), '1.8x' -> (Decimal('1.8'), '1.8x'))."""
    s = str(raw or "").strip().lower()
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)x", s)
    if not m:
        return None, s
    try:
        dec = Decimal(m.group(1))
    except InvalidOperation:
        return None, s
    if dec == dec.to_integral_value():
        return dec, f"{int(dec)}x"
    cleaned = format(dec.normalize(), "f").rstrip("0").rstrip(".")
    return dec, f"{cleaned}x"


def _format_alpha_mult_exact(dec: Decimal) -> str:
    """Format Alpha multiplier preserving decimal precision cleanly (2.0x, 1.75x, 1.5x, 1.25x, 1.0x)."""
    s = format(dec.normalize(), "f")
    if "." not in s:
        return f"{s}.0x"
    s = s.rstrip("0")
    if s.endswith("."):
        s += "0"
    return f"{s}x"


def parse_alpha_multiplier_steps(
    rows: list[Any] | None,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse ALL announced Alpha Early Bird multiplier steps without ever abbreviating or inventing.

    Returns (merged_steps, is_cleanly_parsed):
      - Each step dict has keys:
          start_day: int (1-based)
          end_day: int | None (None for open-ended 'Thereafter' / 'Day 8+')
          kind: 'days' | 'day_plus' | 'thereafter'
          multiplier: Decimal
          multiplier_str: str (e.g. '2.0x', '1.75x', '1.5x', '1.25x', '1.0x')
          raw_day: str
      - Merges ONLY contiguous bounded 'days' spans sharing the exact same multiplier.
      - If any non-empty row cannot be parsed cleanly, returns ([], False) so caller
        falls back to showing the raw announced text honestly.
    """
    if not rows:
        return [], True

    parsed: list[dict[str, Any]] = []
    last_end_day = 0

    for item in rows:
        if isinstance(item, dict):
            day_raw = str(item.get("day") or "").strip()
            mult_raw = str(item.get("multiplier") or "").strip()
        else:
            raw_s = str(item or "").strip()
            if not raw_s:
                continue
            m_pair = re.match(
                r"^(.*?)\s*[:|\-–—]\s*([0-9]+(?:\.[0-9]+)?x)\s*$",
                raw_s,
                re.IGNORECASE,
            )
            if not m_pair:
                return [], False
            day_raw, mult_raw = m_pair.group(1).strip(), m_pair.group(2).strip()

        if not day_raw or not mult_raw:
            return [], False

        m_dec, _ = _normalize_alpha_mult(mult_raw)
        if m_dec is None or not m_dec.is_finite() or m_dec <= 0:
            return [], False
        m_exact = _format_alpha_mult_exact(m_dec)

        dm = _ALPHA_DAY_SPAN_RE.match(day_raw)
        dp = _ALPHA_DAY_PLUS_RE.match(day_raw) if not dm else None
        ad = _ALPHA_AFTER_DAY_RE.match(day_raw) if (not dm and not dp) else None
        th = _ALPHA_THEREAFTER_RE.match(day_raw) if (not dm and not dp and not ad) else None

        if dm:
            d1 = int(dm.group(1))
            d2 = int(dm.group(2)) if dm.group(2) else d1
            if d1 < 1 or d2 < d1:
                return [], False
            parsed.append(
                {
                    "start_day": d1,
                    "end_day": d2,
                    "kind": "days",
                    "multiplier": m_dec,
                    "multiplier_str": m_exact,
                    "raw_day": day_raw,
                }
            )
            last_end_day = max(last_end_day, d2)
        elif dp:
            d1 = int(dp.group(1))
            if d1 < 1:
                return [], False
            parsed.append(
                {
                    "start_day": d1,
                    "end_day": None,
                    "kind": "day_plus",
                    "multiplier": m_dec,
                    "multiplier_str": m_exact,
                    "raw_day": day_raw,
                }
            )
        elif ad:
            after_d = int(ad.group(1))
            parsed.append(
                {
                    "start_day": max(1, after_d + 1),
                    "end_day": None,
                    "kind": "thereafter",
                    "multiplier": m_dec,
                    "multiplier_str": m_exact,
                    "raw_day": day_raw,
                }
            )
        elif th:
            parsed.append(
                {
                    "start_day": max(1, last_end_day + 1),
                    "end_day": None,
                    "kind": "thereafter",
                    "multiplier": m_dec,
                    "multiplier_str": m_exact,
                    "raw_day": day_raw,
                }
            )
        else:
            return [], False

    if not parsed:
        return [], False

    # Sort bounded day spans ascending; keep open-ended trailing steps ordered by start_day after bounded spans
    parsed.sort(key=lambda s: (0 if s["end_day"] is not None else 1, s["start_day"], s["end_day"] or 0))
    # If an open-ended 'thereafter' appeared before bounded spans were sorted, anchor its start_day after the max bounded end_day
    max_bounded_end = max((int(s["end_day"]) for s in parsed if s["end_day"] is not None), default=0)
    for s in parsed:
        if s["kind"] == "thereafter" and max_bounded_end > 0 and s["start_day"] <= max_bounded_end:
            s["start_day"] = max_bounded_end + 1

    merged: list[dict[str, Any]] = []
    for step in parsed:
        if (
            merged
            and merged[-1]["kind"] == "days"
            and step["kind"] == "days"
            and merged[-1]["multiplier"] == step["multiplier"]
            and merged[-1]["end_day"] is not None
            and step["start_day"] == merged[-1]["end_day"] + 1
        ):
            merged[-1] = {**merged[-1], "end_day": step["end_day"]}
        else:
            merged.append(dict(step))
    return merged, True


def _resolve_alpha_active_round_window(
    event: dict[str, Any],
    extra: dict[str, Any],
    now_dt: datetime,
) -> tuple[datetime | None, datetime | None, bool]:
    """Return (round_start_utc, round_end_utc, is_currently_running) for active 👉 marking & Dhaka dates."""
    status = str(event.get("status") or "running").lower()
    rounds = _parse_alpha_rounds(extra)
    if rounds:
        if status != "ended":
            for r in rounds:
                if r["start_at"] <= now_dt < r["end_at"]:
                    return r["start_at"], r["end_at"], True
            for r in rounds:
                if now_dt < r["start_at"]:
                    return r["start_at"], r["end_at"], False
        return rounds[-1]["start_at"], rounds[-1]["end_at"], False

    ev_start = _parse_iso_or_utc_dt(event.get("start_at"))
    ev_end = _parse_iso_or_utc_dt(event.get("end_at"))
    is_active = bool(
        status != "ended"
        and ev_start is not None
        and now_dt >= ev_start
        and (ev_end is None or now_dt < ev_end)
    )
    return ev_start, ev_end, is_active


def _format_alpha_step_dhaka_window(
    step: dict[str, Any],
    round_start: datetime | None,
    round_end: datetime | None,
    norm: str,
) -> str:
    """Format compact Dhaka date/time window for an Alpha multiplier step (empty if round_start unknown)."""
    if round_start is None:
        return ""
    s_day = int(step["start_day"])
    e_day = step["end_day"]
    step_start = ensure_utc(round_start) + timedelta(days=s_day - 1)
    s_d = step_start.astimezone(DHAKA_TZ)
    clk = format_dhaka_clock_only(step_start, norm)

    if e_day is None:
        if round_end is not None and step_start >= ensure_utc(round_end):
            return ""
        if norm == "bn":
            return f" ({to_bn_digits(s_d.day)} {_BN_MONTHS[s_d.month]} {clk} থেকে Dhaka)"
        return f" (from {s_d.day} {s_d.strftime('%b')} {clk} Dhaka)"

    step_end = ensure_utc(round_start) + timedelta(days=int(e_day))
    if round_end is not None and step_end > ensure_utc(round_end):
        step_end = ensure_utc(round_end)
    e_d = step_end.astimezone(DHAKA_TZ)
    if norm == "bn":
        if s_d.month == e_d.month:
            return (
                f" ({to_bn_digits(s_d.day)}–{to_bn_digits(e_d.day)} "
                f"{_BN_MONTHS[s_d.month]} {clk} Dhaka)"
            )
        return (
            f" ({to_bn_digits(s_d.day)} {_BN_MONTHS[s_d.month]}–"
            f"{to_bn_digits(e_d.day)} {_BN_MONTHS[e_d.month]} {clk} Dhaka)"
        )
    if s_d.month == e_d.month:
        return f" ({s_d.day}–{e_d.day} {s_d.strftime('%b')} {clk} Dhaka)"
    return (
        f" ({s_d.day} {s_d.strftime('%b')}–"
        f"{e_d.day} {e_d.strftime('%b')} {clk} Dhaka)"
    )


def _format_alpha_step_day_label(step: dict[str, Any], norm: str) -> str:
    kind = step["kind"]
    s_day = int(step["start_day"])
    e_day = step["end_day"]
    if kind == "thereafter":
        return "তারপর" if norm == "bn" else "Thereafter"
    if kind == "day_plus":
        return f"দিন {to_bn_digits(s_day)}+" if norm == "bn" else f"Day {s_day}+"
    if e_day is None or s_day == int(e_day):
        return f"দিন {to_bn_digits(s_day)}" if norm == "bn" else f"Day {s_day}"
    if norm == "bn":
        return f"দিন {to_bn_digits(s_day)}–{to_bn_digits(int(e_day))}"
    return f"Days {s_day}–{int(e_day)}"


def get_alpha_active_day_number(
    event: dict[str, Any],
    extra: dict[str, Any],
    *,
    now_utc: datetime | None = None,
) -> int | None:
    """Return 1-based current trading day within the active Alpha round (based on round start + now Dhaka), or None."""
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    round_start, _, is_active = _resolve_alpha_active_round_window(event, extra, now_dt)
    if not is_active or round_start is None:
        return None
    elapsed_s = (now_dt.astimezone(DHAKA_TZ) - ensure_utc(round_start).astimezone(DHAKA_TZ)).total_seconds()
    if elapsed_s < 0:
        return None
    return int(elapsed_s // 86400) + 1


def format_alpha_multiplier_schedule_lines(
    event: dict[str, Any],
    extra: dict[str, Any],
    lang: str = "en",
    *,
    now_utc: datetime | None = None,
) -> list[str]:
    """Render FULL Alpha Trading Volume Count Multiplier schedule (every announced step, active 👉 marker, Dhaka dates).

    Never abbreviates multi-step schedules and never invents/interpolates steps.
    If the schedule is marked unparsable or contains unparsable rows, renders raw parsed text honestly.
    """
    norm = normalize_lang(lang)
    rows = extra.get("early_bird_multipliers")
    raw_fallback = str(extra.get("early_bird_raw_text") or "").strip()

    if extra.get("early_bird_unparsable"):
        if raw_fallback:
            return ["⚖️ Volume count multiplier:", escape(raw_fallback)]
        return []

    if not rows:
        if raw_fallback:
            return ["⚖️ Volume count multiplier:", escape(raw_fallback)]
        return []

    steps, ok = parse_alpha_multiplier_steps(rows)
    if not ok or not steps:
        raw_lines: list[str] = []
        if raw_fallback:
            raw_lines.append(escape(raw_fallback))
        else:
            for item in rows:
                if isinstance(item, dict):
                    d_s = str(item.get("day") or "").strip()
                    m_s = str(item.get("multiplier") or "").strip()
                    piece = f"{d_s}: {m_s}" if (d_s and m_s) else (d_s or m_s)
                else:
                    piece = str(item or "").strip()
                if piece:
                    raw_lines.append(escape(piece))
        if not raw_lines:
            return []
        return ["⚖️ Volume count multiplier:"] + raw_lines

    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    round_start, round_end, is_active_round = _resolve_alpha_active_round_window(
        event, extra, now_dt
    )
    current_day: int | None = None
    if is_active_round and round_start is not None:
        elapsed_s = (
            now_dt.astimezone(DHAKA_TZ) - ensure_utc(round_start).astimezone(DHAKA_TZ)
        ).total_seconds()
        if elapsed_s >= 0:
            current_day = int(elapsed_s // 86400) + 1

    lines: list[str] = ["⚖️ Volume count multiplier:"]
    for step in steps:
        day_lbl = _format_alpha_step_day_label(step, norm)
        mult_str = step["multiplier_str"]
        win_suffix = _format_alpha_step_dhaka_window(step, round_start, round_end, norm)
        s_day = int(step["start_day"])
        e_day = step["end_day"]
        is_active_step = current_day is not None and (
            (s_day <= current_day <= int(e_day))
            if e_day is not None
            else (current_day >= s_day)
        )
        if is_active_step:
            lines.append(
                f"👉 {escape(day_lbl)}: <b>{escape(mult_str)}</b>{escape(win_suffix)}"
            )
        else:
            lines.append(f"{escape(day_lbl)}: {escape(mult_str)}{escape(win_suffix)}")
    return lines


def compress_alpha_early_bird_schedule(
    rows: list[Any] | None, lang: str = "en"
) -> str | None:
    """Format ALL parsed Early Bird multiplier steps (never abbreviates to 'then down to 1x').

    Preserved as a public helper for callers/tests without round context; renders every step
    from the announcement cleanly in BN or EN.
    """
    if not rows:
        return None
    norm = normalize_lang(lang)
    steps, ok = parse_alpha_multiplier_steps(rows)
    if not ok or not steps:
        raw_parts: list[str] = []
        for item in rows:
            if isinstance(item, dict):
                d_s = str(item.get("day") or "").strip()
                m_s = str(item.get("multiplier") or "").strip()
                piece = f"{d_s}: {m_s}" if (d_s and m_s) else (d_s or m_s)
            else:
                piece = str(item or "").strip()
            if piece:
                raw_parts.append(escape(piece))
        return "\n".join(raw_parts) if raw_parts else None

    out_lines: list[str] = []
    for step in steps:
        day_lbl = _format_alpha_step_day_label(step, norm)
        mult_str = step["multiplier_str"]
        out_lines.append(f"{escape(day_lbl)}: {escape(mult_str)}")
    return "\n".join(out_lines)


def resolve_alpha_top_n(extra: dict[str, Any]) -> int | None:
    raw_top_n = extra.get("top_n")
    if raw_top_n is not None:
        try:
            n = int(str(raw_top_n).replace(",", "").strip())
            if n > 0:
                return n
        except ValueError:
            pass
    wc = str(extra.get("winners_count") or "").strip()
    if wc:
        m = re.search(r"([0-9][0-9,]*)", wc)
        if m:
            try:
                n = int(m.group(1).replace(",", ""))
                if n > 0:
                    return n
            except ValueError:
                pass
    return None


def resolve_alpha_per_winner(
    event: dict[str, Any], detail: dict[str, Any]
) -> tuple[Decimal | None, str | None]:
    """Verify and resolve per-winner reward arithmetic (pool / top_n). Never invent."""
    extra = detail.get("extra_json") or {}
    if extra.get("per_winner_mismatch"):
        return None, None

    tok = str(extra.get("token") or event.get("prize_token") or "").strip().upper() or None

    # Resolve pool amount
    pool_amt: Decimal | None = None
    pool_raw = str(extra.get("pool_per_round") or event.get("prize_pool_text") or "").strip()
    if pool_raw:
        pm = _ALPHA_MONEY_RE.match(pool_raw)
        if pm:
            try:
                pool_amt = Decimal(pm.group(1).replace(",", ""))
                if not tok and pm.group(2):
                    tok = pm.group(2).strip().upper()
            except InvalidOperation:
                pool_amt = None
    if pool_amt is None and event.get("prize_pool_amount") is not None:
        try:
            pool_amt = Decimal(str(event["prize_pool_amount"]))
        except InvalidOperation:
            pool_amt = None

    top_n = resolve_alpha_top_n(extra)

    # Resolve stated per_winner amount (if present)
    stated_dec: Decimal | None = None
    if extra.get("per_winner_amount") is not None:
        try:
            stated_dec = Decimal(str(extra["per_winner_amount"]).replace(",", ""))
        except InvalidOperation:
            stated_dec = None
    if stated_dec is None and extra.get("per_winner"):
        pwm = _ALPHA_MONEY_RE.match(str(extra["per_winner"]).strip())
        if pwm:
            try:
                stated_dec = Decimal(pwm.group(1).replace(",", ""))
                if not tok and pwm.group(2):
                    tok = pwm.group(2).strip().upper()
            except InvalidOperation:
                stated_dec = None

    if pool_amt is not None and pool_amt > 0 and top_n is not None and top_n > 0:
        computed = pool_amt / Decimal(top_n)
        if stated_dec is not None:
            if abs(stated_dec - computed) > Decimal("0.01"):
                return None, tok
        return computed, tok

    if stated_dec is not None and stated_dec > 0:
        return stated_dec, tok
    return None, tok


def _format_alpha_prize_line(
    event: dict[str, Any],
    detail: dict[str, Any],
    lang: str,
    price_quote: TokenPriceQuote | None = None,
) -> str | None:
    """Format Alpha Trading prize line:
    BN: '💰 Prize: 25,000,000 BILL · প্রতি জনে 12,500 BILL ≈ $xx'
    EN: '💰 Prize: 25,000,000 BILL · 12,500 BILL each ≈ $xx'
    Stablecoin reward: $ only (no redundant '≈ $').
    Stale / unlisted price: omits '≈ $'.
    """
    norm = normalize_lang(lang)
    extra = detail.get("extra_json") or {}
    pool_text = str(extra.get("pool_per_round") or event.get("prize_pool_text") or "").strip()
    if not pool_text and event.get("prize_pool_amount") is not None and event.get("prize_token"):
        pool_text = f"{format_decimal(event['prize_pool_amount'])} {str(event['prize_token']).strip()}"
    if not pool_text:
        return None

    pw_dec, tok = resolve_alpha_per_winner(event, detail)
    is_stable = is_stablecoin_token(tok) or (price_quote is not None and price_quote.is_stable)

    # Normalize pool display for stablecoin rewards ($ only)
    pool_disp = escape(pool_text)
    if is_stable:
        pm = _ALPHA_MONEY_RE.match(pool_text)
        if pm:
            try:
                p_dec = Decimal(pm.group(1).replace(",", ""))
                pool_disp = escape(format_usd_amount(p_dec))
            except InvalidOperation:
                pass

    if pw_dec is None or not tok:
        pool_disp_val, _, _ = format_nonstable_reward_value(
            pool_text,
            event.get("prize_pool_amount"),
            event.get("prize_token"),
            price_quote=price_quote,
        )
        return f"💰 Prize: {pool_disp_val}"

    if is_stable:
        pw_val = (
            format_usd_amount(pw_dec)
            if pw_dec == pw_dec.to_integral_value()
            else format_usd_value(pw_dec)
        )
        if norm == "bn":
            return f"💰 Prize: {pool_disp} · প্রতি জনে {escape(pw_val)}"
        return f"💰 Prize: {pool_disp} · {escape(pw_val)} each"

    pw_fmt = format_decimal(pw_dec)
    usd_suffix = ""
    if _is_fresh_non_stable_price_quote(price_quote, tok) and price_quote is not None:
        usd_val = format_usd_value(pw_dec * price_quote.price_usdt)
        usd_suffix = f" ≈ {escape(usd_val)}"

    if norm == "bn":
        return f"💰 Prize: {pool_disp} · প্রতি জনে {escape(pw_fmt)} {escape(tok)}{usd_suffix}"
    return f"💰 Prize: {pool_disp} · {escape(pw_fmt)} {escape(tok)} each{usd_suffix}"


def _parse_alpha_rounds(extra: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse rounds_schedule items into sorted dicts with round_number, start_at, end_at."""
    raw_rounds = extra.get("rounds_schedule") or []
    parsed: list[dict[str, Any]] = []
    for idx, r in enumerate(raw_rounds, start=1):
        if not isinstance(r, dict):
            continue
        r_num = int(r.get("round_number") or idx)
        r_name = str(r.get("name") or f"Round {r_num}").strip()
        s_dt = _parse_iso_or_utc_dt(r.get("start_at"))
        e_dt = _parse_iso_or_utc_dt(r.get("end_at"))
        if (s_dt is None or e_dt is None) and r.get("period"):
            m = _ALPHA_PERIOD_RE.search(str(r["period"]))
            if m:
                s_dt = s_dt or _parse_iso_or_utc_dt(m.group(1))
                e_dt = e_dt or _parse_iso_or_utc_dt(m.group(2))
        if s_dt is not None and e_dt is not None and s_dt < e_dt:
            parsed.append(
                {
                    "round_number": r_num,
                    "name": r_name,
                    "start_at": s_dt,
                    "end_at": e_dt,
                }
            )
    parsed.sort(key=lambda x: x["start_at"])
    return parsed


def _format_alpha_claim_deadline(extra: dict[str, Any], lang: str) -> str | None:
    """Format verified claim deadline concisely (e.g. '5 Jan' or 'within 14 days'), or None to omit."""
    norm = normalize_lang(lang)
    cd_at = _parse_iso_or_utc_dt(extra.get("claim_deadline_at"))
    if cd_at is not None:
        return format_dhaka_date_only(cd_at)

    cd_txt = str(extra.get("claim_deadline_text") or "").strip()
    if cd_txt:
        return cd_txt

    cd_days = extra.get("claim_window_days")
    if cd_days is not None:
        try:
            d_int = int(cd_days)
            if d_int > 0:
                if norm == "bn":
                    return f"পাওয়ার {to_bn_digits(d_int)} দিনের মধ্যে"
                return f"within {d_int} days"
        except (TypeError, ValueError):
            pass

    claim_info = str(extra.get("claim_info") or "").strip()
    if not claim_info:
        return None

    m_iso = re.search(
        r"(?:by|before|until)\s+(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2})(?::\d{2})?)?",
        claim_info,
        re.IGNORECASE,
    )
    if m_iso:
        dt = _parse_iso_or_utc_dt(f"{m_iso.group(1)} {m_iso.group(2) or '23:59'}")
        if dt is not None:
            return format_dhaka_date_only(dt)

    m_days = re.search(r"within\s+(\d{1,3})\s+days?", claim_info, re.IGNORECASE)
    if m_days:
        d_int = int(m_days.group(1))
        if norm == "bn":
            return f"পাওয়ার {to_bn_digits(d_int)} দিনের মধ্যে"
        return f"within {d_int} days"

    return claim_info[:60].rstrip()


def _format_alpha_rising_trader_line(extra: dict[str, Any], lang: str) -> str | None:
    """Format Rising Trader boost (+ cap if present) from verified parsed values, or None to omit."""
    norm = normalize_lang(lang)
    mult_raw = extra.get("rising_trader_multiplier")
    cap_raw = extra.get("rising_trader_cap")
    boost_text = str(extra.get("rising_trader_boost") or "").strip()

    mult_norm: str | None = None
    if mult_raw:
        _, mult_norm = _normalize_alpha_mult(str(mult_raw))
    elif boost_text:
        mm = re.search(r"([0-9]+(?:\.[0-9]+)?x)\b", boost_text, re.IGNORECASE)
        if mm:
            _, mult_norm = _normalize_alpha_mult(mm.group(1))

    cap_str = str(cap_raw or "").strip() or None
    if not cap_str and boost_text:
        cm = re.search(
            r"(?:up\s+to|cap(?:ped)?(?:\s+(?:of|at))?)\s+(\$?[0-9][0-9,]*(?:\.[0-9]+)?(?:\s*(?:USDT|USDC|USD|BUSD|[A-Z]{2,10}))?)",
            boost_text,
            re.IGNORECASE,
        )
        if cm and any(ch.isdigit() for ch in cm.group(1)):
            cap_str = cm.group(1).strip()

    if mult_norm:
        if cap_str:
            if norm == "bn":
                return (
                    f"🌟 Rising Trader হলে আরো <b>{escape(mult_norm)}</b> boost "
                    f"(সর্বোচ্চ {escape(cap_str)})"
                )
            return (
                f"🌟 Rising Traders get extra <b>{escape(mult_norm)}</b> boost "
                f"(up to {escape(cap_str)})"
            )
        if norm == "bn":
            return f"🌟 Rising Trader হলে আরো <b>{escape(mult_norm)}</b> boost"
        return f"🌟 Rising Traders get extra <b>{escape(mult_norm)}</b> boost"

    if boost_text:
        return f"🌟 {escape(boost_text[:90].rstrip())}"
    return None


def _build_alpha_status_and_round_lines(
    event: dict[str, Any],
    extra: dict[str, Any],
    lang: str,
    *,
    now_utc: datetime | None = None,
) -> tuple[list[str], bool]:
    """Build clock-aware status & round lines for Alpha Trading.

    Handles: upcoming (starts), running round X, between rounds, ended.
    Returns (lines, is_ended).
    """
    norm = normalize_lang(lang)
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    status = str(event.get("status") or "running").lower()
    rounds = _parse_alpha_rounds(extra)
    ev_start = _parse_iso_or_utc_dt(event.get("start_at"))
    ev_end = _parse_iso_or_utc_dt(event.get("end_at"))

    lines: list[str] = []

    # 1. Ended variant
    if status == "ended" or (
        rounds and now_dt >= rounds[-1]["end_at"] and status != "upcoming"
    ):
        end_ref = rounds[-1]["end_at"] if rounds else ev_end
        lines.extend(
            build_event_countdown_lines(
                "ended",
                ev_start,
                end_ref,
                norm,
                now_utc=now_dt,
            )
        )
        return lines, True

    # 2. Rounds-aware variants (upcoming / running round X / between rounds)
    if rounds:
        if status == "upcoming" or now_dt < rounds[0]["start_at"]:
            r1 = rounds[0]
            lines.extend(
                build_event_countdown_lines(
                    "upcoming",
                    r1["start_at"],
                    r1["end_at"],
                    norm,
                    now_utc=now_dt,
                    upcoming_label_bn=f"Round {r1['round_number']} আসছে",
                    upcoming_label_en=f"Round {r1['round_number']} upcoming",
                )
            )
            for nxt in rounds[1:]:
                rng = escape(format_dhaka_date_range_short(nxt["start_at"], nxt["end_at"]))
                lines.append(f"🔄 Round {nxt['round_number']}: {rng}")
            return lines, False

        active_idx: int | None = None
        for idx, r in enumerate(rounds):
            if r["start_at"] <= now_dt < r["end_at"]:
                active_idx = idx
                break

        if active_idx is not None:
            cur = rounds[active_idx]
            lines.extend(
                build_event_countdown_lines(
                    "running",
                    cur["start_at"],
                    cur["end_at"],
                    norm,
                    now_utc=now_dt,
                    running_label_bn=f"Round {cur['round_number']} চলছে",
                    running_label_en=f"Round {cur['round_number']} running",
                )
            )
            for nxt in rounds[active_idx + 1 :]:
                rng = escape(format_dhaka_date_range_short(nxt["start_at"], nxt["end_at"]))
                lines.append(f"🔄 Round {nxt['round_number']}: {rng}")
            return lines, False

        # Between rounds: previous round ended, next round has not started yet
        next_idx: int | None = None
        for idx, r in enumerate(rounds):
            if now_dt < r["start_at"]:
                next_idx = idx
                break
        if next_idx is not None and next_idx > 0:
            prev_r = rounds[next_idx - 1]
            next_r = rounds[next_idx]
            cd = escape(format_countdown_duration(next_r["start_at"] - now_dt, norm))
            next_start = escape(format_dhaka_event_datetime(next_r["start_at"], norm))
            if norm == "bn":
                lines.append(
                    f"⏸️ Round {prev_r['round_number']} শেষ · Round {next_r['round_number']} শুরু হতে বাকি {cd}"
                )
                lines.append(f"শুরু: {next_start}")
            else:
                lines.append(
                    f"⏸️ Round {prev_r['round_number']} ended · Round {next_r['round_number']} starts in {cd}"
                )
                lines.append(f"Starts: {next_start}")
            for further in rounds[next_idx + 1 :]:
                rng = escape(format_dhaka_date_range_short(further["start_at"], further["end_at"]))
                lines.append(f"🔄 Round {further['round_number']}: {rng}")
            return lines, False

    # 3. Fallback without parsed round timestamps
    lines.extend(
        build_event_countdown_lines(
            status,
            ev_start,
            ev_end,
            norm,
            now_utc=now_dt,
            upcoming_label_bn="আসছে",
            upcoming_label_en="Upcoming",
        )
    )
    return lines, False


def _alpha_card_header(
    event: dict[str, Any], detail: dict[str, Any], lang: str
) -> tuple[str, str | None]:
    """Return (header_title_text_escaped, token_or_none) for Alpha Trading card."""
    norm = normalize_lang(lang)
    extra = detail.get("extra_json") or {}
    tok = str(extra.get("token") or event.get("prize_token") or "").strip().upper() or None
    locked = set(event.get("locked_fields") or [])
    if f"{norm}.title" in locked or "title" in locked:
        custom = str(detail.get("title") or "").strip()
        if custom:
            if len(custom) > 48:
                custom = custom[:45].rstrip() + "..."
            return escape(custom), tok
    if tok:
        return f"Alpha Trading — {escape(tok)}", tok
    raw = str(detail.get("short_title") or detail.get("title") or "Alpha Trading").strip()
    if len(raw) > 40:
        raw = raw[:37].rstrip() + "..."
    return escape(raw), None


def render_alpha_trading(
    event: dict[str, Any],
    detail: dict[str, Any],
    snapshot: dict[str, Any] | None,
    lang: str,
    *,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Locked Alpha Trading Competition card (BN + EN, identical compact 3-group layout).

    Never invents rules/numbers: every field comes from verified announcement parse;
    any missing/unparsed field is omitted cleanly. Join guide remains separate 📘 view.
    """
    _ = snapshot
    norm = normalize_lang(lang)
    extra = detail.get("extra_json") or {}

    header_title, tok = _alpha_card_header(event, detail, norm)
    claim_str = _format_alpha_claim_deadline(extra, norm)

    # Group 1: Title, Prize, Status / Rounds (claim deadline prominent here when ended)
    group1: list[str] = [f"🔺 <b>{header_title}</b>"]
    prize_line = _format_alpha_prize_line(event, detail, norm, price_quote=price_quote)
    if prize_line:
        group1.append(prize_line)

    status_lines, is_ended = _build_alpha_status_and_round_lines(
        event, extra, norm, now_utc=now_utc
    )
    group1.extend(status_lines)

    if is_ended and claim_str:
        if norm == "bn":
            group1.append(f"⏰ Reward claim শেষ: {escape(claim_str)}")
        else:
            group1.append(f"⏰ Reward claim by: {escape(claim_str)}")

    # Group 2: Verified participation rules, multipliers, Rising Trader, Top N, claim deadline
    group2: list[str] = []
    has_join_first = bool(extra.get("rule_join_first"))
    has_alpha_wallet = bool(extra.get("rule_alpha_wallet_only"))
    has_purchases_only = bool(extra.get("rule_purchases_only"))

    step_num = 1
    if has_join_first:
        group2.append("1️⃣ আগে Join চাপো" if norm == "bn" else "1️⃣ Tap Join first")
        step_num = 2

    if has_alpha_wallet:
        step_emoji = "1️⃣" if step_num == 1 else "2️⃣"
        tok_label = escape(tok) if tok else ("টোকেন" if norm == "bn" else "token")
        if norm == "bn":
            group2.append(f"{step_emoji} Binance Alpha/Wallet থেকে {tok_label} কেনো")
        else:
            group2.append(f"{step_emoji} Buy {tok_label} on Binance Alpha/Wallet")

    if has_purchases_only:
        group2.append(
            "📊 শুধু কেনা count, বেচা বাদ"
            if norm == "bn"
            else "📊 Purchases only count, sells excluded"
        )

    eb_lines = format_alpha_multiplier_schedule_lines(
        event, extra, norm, now_utc=now_utc
    )
    if eb_lines:
        group2.extend(eb_lines)

    rising_line = _format_alpha_rising_trader_line(extra, norm)
    if rising_line:
        group2.append(rising_line)

    top_n = resolve_alpha_top_n(extra)
    if top_n is not None:
        top_fmt = escape(f"{top_n:,}")
        if norm == "bn":
            group2.append(f"🏆 Top {top_fmt}-এ থাকলেই reward")
        else:
            group2.append(f"🏆 Finish in Top {top_fmt} to win")

    if not is_ended and claim_str:
        if norm == "bn":
            group2.append(f"⏰ Reward claim শেষ: {escape(claim_str)}")
        else:
            group2.append(f"⏰ Reward claim by: {escape(claim_str)}")

    # Group 3: Official Binance hyperlink (no raw URL, preview disabled)
    group3: list[str] = []
    if show_price_unavailable and tok and not is_stablecoin_token(tok) and not _is_fresh_non_stable_price_quote(price_quote, tok):
        group3.append(format_price_unavailable_line(tok, norm))
    group3.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True))

    return "\n\n".join("\n".join(g) for g in (group1, group2, group3) if g)


def render_alpha_trading_notification_short(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str = "en",
    kind: str = "new_event",
    *,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Compact Alpha Trading short notification matching locked card visual language (BN + EN)."""
    norm = normalize_lang(lang)
    det = detail or {}
    extra = det.get("extra_json") or {}
    header_title, tok = _alpha_card_header(event, det, norm)

    if kind == "ending_soon":
        title_line = (
            f"⏳ <b>{header_title} প্রায় শেষ!</b>"
            if norm == "bn"
            else f"⏳ <b>{header_title} Ending Soon!</b>"
        )
    elif kind == "ended":
        title_line = (
            f"🏁 <b>{header_title} শেষ হয়েছে</b>"
            if norm == "bn"
            else f"🏁 <b>{header_title} Ended</b>"
        )
    else:
        title_line = (
            f"🔺 <b>নতুন {header_title}</b>"
            if norm == "bn"
            else f"🔺 <b>New {header_title}</b>"
        )

    group1: list[str] = [title_line]
    prize_line = _format_alpha_prize_line(event, det, norm, price_quote=price_quote)
    if prize_line:
        group1.append(prize_line)

    claim_str = _format_alpha_claim_deadline(extra, norm)
    if kind == "ended":
        if claim_str:
            group1.append(
                f"⏰ Reward claim শেষ: {escape(claim_str)}"
                if norm == "bn"
                else f"⏰ Reward claim by: {escape(claim_str)}"
            )
    else:
        status_lines, _ = _build_alpha_status_and_round_lines(
            event, extra, norm, now_utc=now_utc
        )
        group1.extend(status_lines)

    group2: list[str] = []
    if kind == "new_event":
        eb_lines = format_alpha_multiplier_schedule_lines(
            event, extra, norm, now_utc=now_utc
        )
        if eb_lines:
            group2.extend(eb_lines)
        top_n = resolve_alpha_top_n(extra)
        if top_n is not None:
            top_fmt = escape(f"{top_n:,}")
            group2.append(
                f"🏆 Top {top_fmt}-এ থাকলেই reward"
                if norm == "bn"
                else f"🏆 Finish in Top {top_fmt} to win"
            )
    elif kind == "ending_soon" and claim_str:
        group2.append(
            f"⏰ Reward claim শেষ: {escape(claim_str)}"
            if norm == "bn"
            else f"⏰ Reward claim by: {escape(claim_str)}"
        )

    group3: list[str] = []
    if show_price_unavailable and tok and not is_stablecoin_token(tok) and not _is_fresh_non_stable_price_quote(price_quote, tok):
        group3.append(format_price_unavailable_line(tok, norm))
    group3.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True))
    return "\n\n".join("\n".join(g) for g in (group1, group2, group3) if g)


def get_alpha_early_bird_segments(
    rows: list[Any] | None,
) -> list[tuple[int, int, Decimal, str]]:
    """Return merged contiguous (start_day, end_day, mult_dec, mult_str) segments from Early Bird table."""
    if not rows:
        return []
    steps, ok = parse_alpha_multiplier_steps(rows)
    if ok and steps:
        return [
            (
                int(s["start_day"]),
                int(s["end_day"]) if s["end_day"] is not None else int(s["start_day"]),
                s["multiplier"],
                s["multiplier_str"],
            )
            for s in steps
        ]
    return []


def render_alpha_round_start_alert(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    round_info: dict[str, Any],
    *,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Alpha Trading Round Start notification (token, round no, countdown + Dhaka end, reward+≈$, active Early Bird, Join-first)."""
    norm = normalize_lang(lang)
    det = detail or {}
    extra = det.get("extra_json") or {}
    header_title, tok = _alpha_card_header(event, det, norm)
    r_num = int(round_info.get("round_number") or 1)

    if norm == "bn":
        group1 = [f"🚀 <b>{header_title} — Round {r_num} শুরু হয়েছে!</b>"]
    else:
        group1 = [f"🚀 <b>{header_title} — Round {r_num} Started!</b>"]

    prize_line = _format_alpha_prize_line(event, det, norm, price_quote=price_quote)
    if prize_line:
        group1.append(prize_line)
    group1.extend(
        build_event_countdown_lines(
            "running",
            round_info.get("start_at"),
            round_info.get("end_at"),
            norm,
            now_utc=now_utc,
            running_label_bn=f"Round {r_num} চলছে",
            running_label_en=f"Round {r_num} running",
        )
    )

    group2: list[str] = []
    segs = get_alpha_early_bird_segments(extra.get("early_bird_multipliers"))
    if segs:
        s1, e1, _, m_str = segs[0]
        if norm == "bn":
            span_txt = (
                f"দিন {to_bn_digits(s1)}"
                if s1 == e1
                else f"দিন {to_bn_digits(s1)}–{to_bn_digits(e1)}"
            )
            group2.append(f"⚖️ এখন চালু: {span_txt} <b>{escape(m_str)}</b>")
        else:
            span_txt = f"day {s1}" if s1 == e1 else f"days {s1}–{e1}"
            group2.append(f"⚖️ Active now: {span_txt} <b>{escape(m_str)}</b>")
    if extra.get("rule_join_first"):
        group2.append(
            "1️⃣ ট্রেড শুরু করার আগে অবশ্যই Join চাপো!"
            if norm == "bn"
            else "1️⃣ Remember to tap Join first before trading!"
        )

    group3: list[str] = []
    if show_price_unavailable and tok and not is_stablecoin_token(tok) and not _is_fresh_non_stable_price_quote(price_quote, tok):
        group3.append(format_price_unavailable_line(tok, norm))
    group3.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True))
    return "\n\n".join("\n".join(g) for g in (group1, group2, group3) if g)


def render_alpha_multiplier_drop_alert(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    round_num: int,
    current_mult: str,
    next_mult: str,
    drop_at: datetime,
) -> str:
    """Alpha Trading Early Bird multiplier step-down warning (current x -> next x + Dhaka time)."""
    norm = normalize_lang(lang)
    det = detail or {}
    header_title, _ = _alpha_card_header(event, det, norm)
    drop_str = escape(format_dhaka_date_clock_alpha(drop_at, norm))

    if norm == "bn":
        group1 = [f"📉 <b>{header_title} — Round {round_num} মাল্টিপ্লায়ার কমছে!</b>"]
        group2 = [
            f"⚖️ পরিবর্তন: <b>{escape(current_mult)} → {escape(next_mult)}</b>",
            f"⏰ সময়: {drop_str}",
        ]
    else:
        group1 = [f"📉 <b>{header_title} — Round {round_num} Multiplier Dropping Soon!</b>"]
        group2 = [
            f"⚖️ Step-down: <b>{escape(current_mult)} → {escape(next_mult)}</b>",
            f"⏰ Changes at: {drop_str}",
        ]

    group3 = [format_official_hyperlink(event.get("official_url"), norm, with_icon=True)]
    return "\n\n".join("\n".join(g) for g in (group1, group2, group3) if g)


def build_alpha_mult_drop_identity(
    round_num: int,
    current_mult: str,
    next_mult: str,
    drop_at: datetime,
    *,
    phase: str = "advance",
) -> str:
    """Canonical DB identity for an Alpha multiplier step transition (UTC whole-minute + Decimal scale)."""
    dt_utc = ensure_utc(drop_at).replace(second=0, microsecond=0)
    utc_min = dt_utc.strftime("%Y-%m-%dT%H:%MZ")
    cur_dec, cur_s = _normalize_alpha_mult(current_mult)
    nxt_dec, nxt_s = _normalize_alpha_mult(next_mult)
    cur_canon = _format_alpha_mult_exact(cur_dec) if cur_dec is not None else cur_s
    nxt_canon = _format_alpha_mult_exact(nxt_dec) if nxt_dec is not None else nxt_s
    phase_norm = "at_drop" if str(phase or "").strip().lower() == "at_drop" else "advance"
    return f"r{int(round_num)}|utc:{utc_min}|{cur_canon}->{nxt_canon}|{phase_norm}"


def render_alpha_multiplier_at_drop_alert(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    round_num: int,
    current_mult: str,
    next_mult: str,
    drop_at: datetime,
) -> str:
    """Alpha Trading Early Bird at-drop alert sent once when a multiplier step-down takes effect."""
    norm = normalize_lang(lang)
    det = detail or {}
    header_title, _ = _alpha_card_header(event, det, norm)
    drop_str = escape(format_dhaka_date_clock_alpha(drop_at, norm))

    if norm == "bn":
        group1 = [f"📉 <b>{header_title} — Round {round_num} মাল্টিপ্লায়ার কমে গেছে!</b>"]
        group2 = [
            f"⚖️ এখন চলছে: <b>{escape(current_mult)} → {escape(next_mult)}</b>",
            f"⏰ কার্যকর হয়েছে: {drop_str}",
        ]
    else:
        group1 = [f"📉 <b>{header_title} — Round {round_num} Multiplier Dropped!</b>"]
        group2 = [
            f"⚖️ Now active: <b>{escape(current_mult)} → {escape(next_mult)}</b>",
            f"⏰ Dropped at: {drop_str}",
        ]

    group3 = [format_official_hyperlink(event.get("official_url"), norm, with_icon=True)]
    return "\n\n".join("\n".join(g) for g in (group1, group2, group3) if g)


def render_alpha_round_end_alert(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    round_info: dict[str, Any],
    hours_left: int,
    *,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Alpha Trading Round End warning (24h or 1h before round end)."""
    norm = normalize_lang(lang)
    det = detail or {}
    header_title, tok = _alpha_card_header(event, det, norm)
    r_num = int(round_info.get("round_number") or 1)

    if norm == "bn":
        h_lbl = f"{to_bn_digits(hours_left)} ঘণ্টা"
        group1 = [f"⏳ <b>{header_title} — Round {r_num} শেষ হতে {h_lbl} বাকি!</b>"]
    else:
        h_lbl = "1 hour" if hours_left == 1 else f"{hours_left} hours"
        group1 = [f"⏳ <b>{header_title} — Round {r_num} Ends in {h_lbl}!</b>"]

    prize_line = _format_alpha_prize_line(event, det, norm, price_quote=price_quote)
    if prize_line:
        group1.append(prize_line)
    group1.extend(
        build_event_countdown_lines(
            "running",
            round_info.get("start_at"),
            round_info.get("end_at"),
            norm,
            now_utc=now_utc,
            running_label_bn=f"Round {r_num} চলছে",
            running_label_en=f"Round {r_num} running",
        )
    )

    group2: list[str] = []
    if show_price_unavailable and tok and not is_stablecoin_token(tok) and not _is_fresh_non_stable_price_quote(price_quote, tok):
        group2.append(format_price_unavailable_line(tok, norm))
    group2.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True))
    return "\n\n".join("\n".join(g) for g in (group1, group2) if g)


def render_alpha_claim_deadline_alert(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    claim_dt: datetime,
    hours_left: int,
    *,
    price_quote: TokenPriceQuote | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Alpha Trading Claim Deadline warning (48h or 24h before parsed claim expiry)."""
    norm = normalize_lang(lang)
    det = detail or {}
    header_title, tok = _alpha_card_header(event, det, norm)
    claim_str = escape(format_dhaka_date_clock_alpha(claim_dt, norm))

    if norm == "bn":
        h_lbl = f"{to_bn_digits(hours_left)} ঘণ্টা"
        group1 = [f"⏰ <b>{header_title} — Reward Claim শেষ হতে {h_lbl} বাকি!</b>"]
    else:
        h_lbl = f"{hours_left} hours"
        group1 = [f"⏰ <b>{header_title} — Reward Claim Expires in {h_lbl}!</b>"]

    prize_line = _format_alpha_prize_line(event, det, norm, price_quote=price_quote)
    if prize_line:
        group1.append(prize_line)
    group1.append(
        f"⏰ Reward claim শেষ: {claim_str}"
        if norm == "bn"
        else f"⏰ Reward claim by: {claim_str}"
    )

    group2: list[str] = []
    if show_price_unavailable and tok and not is_stablecoin_token(tok) and not _is_fresh_non_stable_price_quote(price_quote, tok):
        group2.append(format_price_unavailable_line(tok, norm))
    group2.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True))
    return "\n\n".join("\n".join(g) for g in (group1, group2) if g)


def _format_alpha_points_dhaka_clock(
    dt: datetime | None, norm: str, now_dt: datetime, *, include_tz_suffix: bool = False
) -> str:
    """Format Dhaka time as 'আজ রাত ৯:০০' / 'Today 21:00' when same Dhaka date, else '15 Dec রাত ৯:০০'."""
    if dt is None:
        return t(norm, "not_published")
    dt_dhaka = ensure_utc(dt).astimezone(DHAKA_TZ)
    now_dhaka = ensure_utc(now_dt).astimezone(DHAKA_TZ)
    clock_str = format_dhaka_clock_only(dt, norm)
    tz_tail = " Dhaka" if include_tz_suffix else ""
    if dt_dhaka.date() == now_dhaka.date():
        return f"আজ {clock_str}{tz_tail}" if norm == "bn" else f"Today {clock_str}{tz_tail}"
    date_str = dt_dhaka.strftime("%d %b").lstrip("0")
    return f"{date_str} {clock_str}{tz_tail}"


def _parse_alpha_points_per_user(
    event: dict[str, Any], extra: dict[str, Any]
) -> tuple[Decimal | None, str | None, str | None]:
    """Return (per_user_dec, token, fallback_raw_text) for an Alpha Points claim event (never invent)."""
    tok = str(extra.get("token") or event.get("prize_token") or "").strip().upper() or None
    raw_amt = extra.get("per_user_amount")
    if raw_amt is not None and str(raw_amt).strip():
        try:
            d = Decimal(str(raw_amt).replace(",", "").strip())
            if d > 0:
                return d, tok, str(extra.get("per_user_text") or "").strip() or None
        except InvalidOperation:
            pass
    for key in ("per_user_text", "allocation"):
        raw_txt = str(extra.get(key) or "").strip()
        if not raw_txt:
            continue
        m = re.match(r"^\$?([0-9][0-9,]*(?:\.[0-9]+)?)\s*([A-Za-z][A-Za-z0-9]{1,12})?\b", raw_txt)
        if m:
            try:
                d = Decimal(m.group(1).replace(",", ""))
                if d > 0:
                    parsed_tok = (m.group(2) or tok or "").upper() or None
                    return d, parsed_tok, raw_txt
            except InvalidOperation:
                pass
        return None, tok, raw_txt
    return None, tok, None


def _resolve_alpha_points_slots(
    extra: dict[str, Any], per_user_dec: Decimal | None
) -> int | None:
    """Resolve pure Decimal floor(total_pool / per_user) estimate, or None if pool/per_user unavailable."""
    est = extra.get("estimated_slots")
    if est is not None:
        try:
            v = int(est)
            if v > 0:
                return v
        except (TypeError, ValueError):
            pass
    raw_pool = extra.get("total_pool_amount")
    if raw_pool is None and extra.get("total_pool_text"):
        m = re.match(r"^\$?([0-9][0-9,]*(?:\.[0-9]+)?)", str(extra["total_pool_text"]).strip())
        if m:
            raw_pool = m.group(1)
    if raw_pool is None or per_user_dec is None or per_user_dec <= 0:
        return None
    try:
        pool_d = Decimal(str(raw_pool).replace(",", "").strip())
    except InvalidOperation:
        return None
    if pool_d <= 0 or pool_d < per_user_dec:
        return None
    slots = int((pool_d / per_user_dec).to_integral_value(rounding=ROUND_DOWN))
    return slots if slots > 0 else None


def _format_alpha_points_usd(usd_dec: Decimal) -> str:
    """Format ≈$ concisely ('$42' when exact integer >= $1, else '$42.50')."""
    if usd_dec >= Decimal("1") and usd_dec == usd_dec.to_integral_value():
        return f"${int(usd_dec):,}"
    rounded = usd_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if rounded >= Decimal("1") and rounded == rounded.to_integral_value():
        return f"${int(rounded):,}"
    return format_usd_value(usd_dec)


def _format_alpha_points_reward_line(
    event: dict[str, Any],
    extra: dict[str, Any],
    norm: str,
    *,
    price_quote: TokenPriceQuote | None = None,
    include_unlisted_note: bool = True,
) -> str | None:
    """Build '🎁 পাবে: 500 XYZ ≈ $42' / unlisted note / stale-hidden line, or None if unknown."""
    per_dec, tok, raw_txt = _parse_alpha_points_per_user(event, extra)
    if per_dec is None and not raw_txt:
        return None

    prefix = "🎁 পাবে:" if norm == "bn" else "🎁 You get:"
    if per_dec is None:
        return f"{prefix} {escape(raw_txt or '')}"

    amt_str = escape(format_decimal(per_dec))
    tok_str = escape(tok) if tok else ""
    base = f"{amt_str} {tok_str}".strip()

    if tok and is_stablecoin_token(tok):
        return f"{prefix} {base}"

    if tok and _is_fresh_non_stable_price_quote(price_quote, tok) and price_quote is not None:
        usd_fmt = escape(_format_alpha_points_usd(per_dec * price_quote.price_usdt))
        return f"{prefix} {base} ≈ {usd_fmt}"

    if price_quote is not None and price_quote.is_stale:
        # Stale price -> hide $ completely (no stale USD estimate)
        return f"{prefix} {base}"

    if include_unlisted_note and tok:
        if norm == "bn":
            return f"{prefix} {base} (দাম এখনো নেই, list হলে দেখানো হবে)"
        return f"{prefix} {base} (no price yet, will show once listed)"
    return f"{prefix} {base}"


def _parse_int_points(raw: Any) -> int | None:
    if raw is None:
        return None
    m = re.search(r"(\d{1,4})", str(raw))
    return int(m.group(1)) if m else None


def _resolve_alpha_points_phase_state(
    event: dict[str, Any],
    extra: dict[str, Any],
    now_dt: datetime,
) -> dict[str, Any]:
    """Compute active phase, active threshold, and key UTC timestamps for an Alpha Points claim event."""
    status = str(event.get("status") or "running").lower()
    start_at = _parse_iso_or_utc_dt(event.get("start_at"))
    end_at = _parse_iso_or_utc_dt(event.get("end_at"))
    p1_end = _parse_iso_or_utc_dt(extra.get("phase1_end_at"))
    p2_start = _parse_iso_or_utc_dt(extra.get("phase2_start_at"))
    p2_end = _parse_iso_or_utc_dt(extra.get("phase2_end_at")) or end_at
    if p1_end is None and p2_start is not None:
        p1_end = p2_start
    if p2_start is None and p1_end is not None and extra.get("has_two_phases"):
        p2_start = p1_end

    p1_thresh = _parse_int_points(extra.get("phase1_threshold")) or _parse_int_points(extra.get("threshold"))
    p2_thresh = _parse_int_points(extra.get("phase2_threshold"))
    cur_thresh = _parse_int_points(extra.get("current_threshold"))
    cost_pts = _parse_int_points(extra.get("cost_points"))

    if status == "ended" or (end_at is not None and now_dt >= end_at and status != "upcoming"):
        state = "ended"
        active_thresh = cur_thresh or p2_thresh or p1_thresh
    elif status == "upcoming" or (start_at is not None and now_dt < start_at):
        state = "upcoming"
        active_thresh = cur_thresh or p1_thresh
    elif p2_start is not None and now_dt >= p2_start:
        state = "phase2"
        active_thresh = cur_thresh or p2_thresh or p1_thresh
    elif p1_end is not None or extra.get("has_two_phases"):
        state = "phase1"
        active_thresh = cur_thresh or p1_thresh
    else:
        state = "live"
        active_thresh = cur_thresh or p1_thresh

    return {
        "state": state,
        "start_at": start_at,
        "end_at": end_at,
        "phase1_end_at": p1_end,
        "phase2_start_at": p2_start,
        "phase2_end_at": p2_end,
        "phase1_threshold": p1_thresh,
        "phase2_threshold": p2_thresh,
        "active_threshold": active_thresh,
        "cost_points": cost_pts,
    }


def _format_alpha_points_threshold_cost_line(
    active_thresh: int | None, cost_pts: int | None, norm: str
) -> str | None:
    """Render '🎯 লাগবে: <b>250+ points</b> · খরচ 15 points' (omit missing parts; None if both missing)."""
    if active_thresh is not None and cost_pts is not None:
        if norm == "bn":
            return f"🎯 লাগবে: <b>{active_thresh}+ points</b> · খরচ {cost_pts} points"
        return f"🎯 Needed: <b>{active_thresh}+ points</b> · Cost {cost_pts} points"
    if active_thresh is not None:
        if norm == "bn":
            return f"🎯 লাগবে: <b>{active_thresh}+ points</b>"
        return f"🎯 Needed: <b>{active_thresh}+ points</b>"
    if cost_pts is not None:
        if norm == "bn":
            return f"🎯 খরচ: <b>{cost_pts} points</b>"
        return f"🎯 Cost: <b>{cost_pts} points</b>"
    return None


def _alpha_points_card_header(
    event: dict[str, Any], detail: dict[str, Any], norm: str
) -> tuple[str, str | None]:
    extra = detail.get("extra_json") or {}
    tok = str(extra.get("token") or event.get("prize_token") or "").strip().upper() or None
    locked = set(event.get("locked_fields") or [])
    raw_title = str(detail.get("title") or detail.get("short_title") or "").strip()
    if raw_title and (f"{norm}.title" in locked or "title" in locked):
        return escape(raw_title), tok
    kind = str(extra.get("event_kind") or "Airdrop").strip()
    if tok:
        if kind.lower() == "alpha box":
            return f"Alpha Box — {escape(tok)}", tok
        return f"Alpha Points {escape(kind)} — {escape(tok)}", tok
    return escape(raw_title or "Alpha Points Claim"), None


def render_alpha_points(
    event: dict[str, Any],
    detail: dict[str, Any],
    lang: str,
    *,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Owner-locked Binance Alpha Points Airdrop / TGE / Box card (v1.9.0; BN + EN).

    Never invents threshold, cost, slots, or price. Omits unknown lines honestly.
    """
    norm = normalize_lang(lang)
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    extra = detail.get("extra_json") or {}
    header_title, tok = _alpha_points_card_header(event, detail, norm)
    ps = _resolve_alpha_points_phase_state(event, extra, now_dt)

    lines: list[str] = [f"🔺 <b>{header_title}</b>"]

    reward_line = _format_alpha_points_reward_line(
        event, extra, norm, price_quote=price_quote, include_unlisted_note=True
    )
    if reward_line:
        lines.append(reward_line)

    tc_line = _format_alpha_points_threshold_cost_line(
        ps["active_threshold"], ps["cost_points"], norm
    )
    if tc_line:
        lines.append(tc_line)

    # Status & Phase 1 / Phase 2 live countdown lines
    state = ps["state"]
    if state == "upcoming":
        lines.extend(
            build_event_countdown_lines(
                "upcoming",
                ps["start_at"],
                ps["end_at"],
                norm,
                now_utc=now_dt,
                upcoming_label_bn="আসছে",
                upcoming_label_en="Upcoming",
            )
        )
    elif state == "phase1":
        p1_end = ps["phase1_end_at"] or ps["end_at"]
        lines.extend(
            build_event_countdown_lines(
                "running",
                ps["start_at"],
                p1_end,
                norm,
                now_utc=now_dt,
                running_label_bn="Phase 1 চলছে",
                running_label_en="Phase 1 live",
            )
        )
    elif state == "phase2":
        p2_end = ps["phase2_end_at"] or ps["end_at"]
        lines.extend(
            build_event_countdown_lines(
                "running",
                ps["phase2_start_at"] or ps["start_at"],
                p2_end,
                norm,
                now_utc=now_dt,
                running_label_bn="Phase 2 চলছে",
                running_label_en="Phase 2 live",
            )
        )
    elif state == "live":
        lines.extend(
            build_event_countdown_lines(
                "running",
                ps["start_at"],
                ps["end_at"],
                norm,
                now_utc=now_dt,
                running_label_bn="Claim চলছে",
                running_label_en="Claim live",
            )
        )
    else:
        lines.extend(
            build_event_countdown_lines(
                "ended",
                ps["start_at"],
                ps["end_at"],
                norm,
                now_utc=now_dt,
            )
        )

    # Phase 2 upcoming / threshold drop line (when before Phase 2)
    p2_start = ps["phase2_start_at"]
    if state in ("upcoming", "phase1") and p2_start is not None:
        p2_clock = escape(format_dhaka_clock_only(p2_start, norm))
        p2_dt_d = ensure_utc(p2_start).astimezone(DHAKA_TZ)
        now_d = now_dt.astimezone(DHAKA_TZ)
        p2_when = (
            p2_clock
            if p2_dt_d.date() == now_d.date()
            else f"{escape(p2_dt_d.strftime('%d %b').lstrip('0'))} {p2_clock}"
        )
        p2_th = ps["phase2_threshold"]
        if p2_th is not None:
            if norm == "bn":
                lines.append(f"🔄 Phase 2: {p2_when} থেকে, threshold {p2_th}+ points")
            else:
                lines.append(f"🔄 Phase 2: from {p2_when}, threshold {p2_th}+ points")
        else:
            if norm == "bn":
                lines.append(f"🔄 Phase 2: {p2_when} থেকে, threshold কমবে")
            else:
                lines.append(f"🔄 Phase 2: from {p2_when}, threshold drops")
    elif state != "ended" and extra.get("threshold_drop_rule"):
        drop_txt = escape(str(extra["threshold_drop_rule"]).strip()[:90])
        if norm == "bn":
            lines.append(f"🔄 Threshold কমার নিয়ম: {drop_txt}")
        else:
            lines.append(f"🔄 Threshold drop: {drop_txt}")

    # Estimated total slots (ONLY when both pool & per-user are verified positive Decimals)
    per_dec, _, _ = _parse_alpha_points_per_user(event, extra)
    est_slots = _resolve_alpha_points_slots(extra, per_dec)
    if est_slots is not None:
        if norm == "bn":
            lines.append(f"🎟️ মোট slot: আনুমানিক {est_slots:,} জন (pool ÷ প্রতি জনে)")
        else:
            lines.append(f"🎟️ Total slots: approx. {est_slots:,} users (pool ÷ per user)")

    # Honest Binance remaining-slot disclaimer (never fake live remaining slots)
    if norm == "bn":
        lines.append("⚠️ বাকি slot Binance প্রকাশ করে না — App-এ দেখো")
    else:
        lines.append("⚠️ Binance does not publish remaining slots — check in the App")

    if (
        show_price_unavailable
        and reward_line is not None
        and tok
        and not is_stablecoin_token(tok)
        and not _is_fresh_non_stable_price_quote(price_quote, tok)
        and (price_quote is not None and price_quote.is_stale)
    ):
        lines.append(format_price_unavailable_line(tok, norm))

    lines.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True))
    return "\n".join(lines)


def render_alpha_points_details_alert(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    *,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Stage 1 Alpha Points notification ('নতুন Alpha Claim আসছে' / 'New Alpha Claim Coming')."""
    norm = normalize_lang(lang)
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    det = detail or {}
    extra = det.get("extra_json") or {}
    header_title, tok = _alpha_points_card_header(event, det, norm)
    ps = _resolve_alpha_points_phase_state(event, extra, now_dt)

    if norm == "bn":
        title_line = (
            f"🔺 <b>নতুন Alpha Claim আসছে — {escape(tok)}</b>"
            if tok
            else f"🔺 <b>নতুন Alpha Claim আসছে — {header_title}</b>"
        )
    else:
        title_line = (
            f"🔺 <b>New Alpha Claim Coming — {escape(tok)}</b>"
            if tok
            else f"🔺 <b>New Alpha Claim Coming — {header_title}</b>"
        )

    group1 = [title_line]
    reward_line = _format_alpha_points_reward_line(
        event, extra, norm, price_quote=price_quote, include_unlisted_note=True
    )
    if reward_line:
        group1.append(reward_line)
    tc_line = _format_alpha_points_threshold_cost_line(
        ps["active_threshold"], ps["cost_points"], norm
    )
    if tc_line:
        group1.append(tc_line)

    if ps["state"] == "upcoming" and ps["start_at"] is not None:
        group1.extend(
            build_event_countdown_lines(
                "upcoming",
                ps["start_at"],
                ps["end_at"],
                norm,
                now_utc=now_dt,
                upcoming_label_bn="আসছে",
                upcoming_label_en="Upcoming",
            )
        )
    elif ps["state"] in ("phase1", "phase2", "live"):
        target_end = (
            (ps["phase1_end_at"] or ps["end_at"])
            if ps["state"] == "phase1"
            else (ps["phase2_end_at"] or ps["end_at"])
            if ps["state"] == "phase2"
            else ps["end_at"]
        )
        group1.extend(
            build_event_countdown_lines(
                "running",
                ps["start_at"],
                target_end,
                norm,
                now_utc=now_dt,
                running_label_bn=(
                    "Phase 1 চলছে"
                    if ps["state"] == "phase1"
                    else "Phase 2 চলছে"
                    if ps["state"] == "phase2"
                    else "Claim চলছে"
                ),
                running_label_en=(
                    "Phase 1 live"
                    if ps["state"] == "phase1"
                    else "Phase 2 live"
                    if ps["state"] == "phase2"
                    else "Claim live"
                ),
            )
        )
    elif ps["start_at"] is not None:
        live_str = escape(
            _format_alpha_points_dhaka_clock(
                ps["start_at"], norm, now_dt, include_tz_suffix=True
            )
        )
        group1.append(
            f"⏰ Live সময়: {live_str}" if norm == "bn" else f"⏰ Goes live: {live_str}"
        )

    group2: list[str] = []
    if show_price_unavailable and tok and not is_stablecoin_token(tok) and not _is_fresh_non_stable_price_quote(price_quote, tok):
        group2.append(format_price_unavailable_line(tok, norm))
    group2.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True))
    return "\n\n".join("\n".join(g) for g in (group1, group2) if g)


def render_alpha_points_live_alert(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    *,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    is_catchup: bool = False,
    show_price_unavailable: bool = False,
) -> str:
    """Stage 2 Alpha Points notification ('Claim এখন live, দ্রুত করো, slot সীমিত')."""
    norm = normalize_lang(lang)
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    det = detail or {}
    extra = det.get("extra_json") or {}
    header_title, tok = _alpha_points_card_header(event, det, norm)
    ps = _resolve_alpha_points_phase_state(event, extra, now_dt)

    if norm == "bn":
        hdr = (
            f"🚨 <b>{escape(tok)} — Claim এখন live, দ্রুত করো, slot সীমিত!</b>"
            if tok
            else f"🚨 <b>{header_title} — Claim এখন live, দ্রুত করো, slot সীমিত!</b>"
        )
    else:
        hdr = (
            f"🚨 <b>{escape(tok)} — Claim is LIVE now, act fast, slots are limited!</b>"
            if tok
            else f"🚨 <b>{header_title} — Claim is LIVE now, act fast, slots are limited!</b>"
        )

    group1 = [hdr]
    if is_catchup and ps["start_at"] is not None:
        started_str = escape(
            _format_alpha_points_dhaka_clock(
                ps["start_at"], norm, now_dt, include_tz_suffix=True
            )
        )
        group1.append(
            f"🕐 শুরু হয়েছে: {started_str}"
            if norm == "bn"
            else f"🕐 Started: {started_str}"
        )

    reward_line = _format_alpha_points_reward_line(
        event, extra, norm, price_quote=price_quote, include_unlisted_note=False
    )
    if reward_line:
        group1.append(reward_line)

    tc_line = _format_alpha_points_threshold_cost_line(
        ps["active_threshold"], ps["cost_points"], norm
    )
    if tc_line:
        group1.append(tc_line)

    phase_end = ps["phase1_end_at"] if ps["state"] == "phase1" else ps["end_at"]
    if phase_end is not None:
        group1.extend(
            build_event_countdown_lines(
                "running",
                ps["start_at"],
                phase_end,
                norm,
                now_utc=now_dt,
                running_label_bn="Phase 1 চলছে" if ps["state"] == "phase1" else "Claim চলছে",
                running_label_en="Phase 1 live" if ps["state"] == "phase1" else "Claim live",
            )
        )

    group2: list[str] = []
    if show_price_unavailable and tok and not is_stablecoin_token(tok) and not _is_fresh_non_stable_price_quote(price_quote, tok):
        group2.append(format_price_unavailable_line(tok, norm))
    group2.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True))
    return "\n\n".join("\n".join(g) for g in (group1, group2) if g)


def render_alpha_points_phase_alert(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    *,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    is_catchup: bool = False,
    show_price_unavailable: bool = False,
) -> str:
    """Phase 1 -> Phase 2 threshold drop alert for Alpha Points claim events."""
    norm = normalize_lang(lang)
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    det = detail or {}
    extra = det.get("extra_json") or {}
    header_title, tok = _alpha_points_card_header(event, det, norm)
    ps = _resolve_alpha_points_phase_state(event, extra, now_dt)
    label = escape(tok) if tok else header_title

    if norm == "bn":
        hdr = f"🔄 <b>{label} — Phase 2 শুরু! Threshold কমেছে</b>"
    else:
        hdr = f"🔄 <b>{label} — Phase 2 Live! Threshold Dropped</b>"

    group1 = [hdr]
    if is_catchup and ps["phase2_start_at"] is not None:
        st_str = escape(
            _format_alpha_points_dhaka_clock(
                ps["phase2_start_at"], norm, now_dt, include_tz_suffix=True
            )
        )
        group1.append(
            f"🕐 Phase 2 শুরু হয়েছে: {st_str}"
            if norm == "bn"
            else f"🕐 Phase 2 started: {st_str}"
        )

    p1_th = ps["phase1_threshold"]
    p2_th = ps["phase2_threshold"]
    cost_pts = ps["cost_points"]
    if p1_th is not None and p2_th is not None:
        if norm == "bn":
            line = f"🎯 Threshold: {p1_th}+ → <b>{p2_th}+ points</b>"
        else:
            line = f"🎯 Threshold: {p1_th}+ → <b>{p2_th}+ points</b>"
        if cost_pts is not None:
            line += f" · খরচ {cost_pts} points" if norm == "bn" else f" · Cost {cost_pts} points"
        group1.append(line)
    else:
        if norm == "bn":
            line = "🎯 Phase 2-এ threshold কমেছে (App-এ লাইভ threshold দেখো)"
        else:
            line = "🎯 Phase 2 threshold is dropping (check live threshold in the App)"
        if cost_pts is not None:
            line += f" · খরচ {cost_pts} points" if norm == "bn" else f" · Cost {cost_pts} points"
        group1.append(line)

    reward_line = _format_alpha_points_reward_line(
        event, extra, norm, price_quote=price_quote, include_unlisted_note=False
    )
    if reward_line:
        group1.append(reward_line)

    p2_end = ps["phase2_end_at"] or ps["end_at"]
    if p2_end is not None:
        group1.extend(
            build_event_countdown_lines(
                "running",
                ps["phase2_start_at"] or ps["start_at"],
                p2_end,
                norm,
                now_utc=now_dt,
                running_label_bn="Phase 2 চলছে",
                running_label_en="Phase 2 live",
            )
        )

    group2: list[str] = []
    if show_price_unavailable and tok and not is_stablecoin_token(tok) and not _is_fresh_non_stable_price_quote(price_quote, tok):
        group2.append(format_price_unavailable_line(tok, norm))
    group2.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True))
    return "\n\n".join("\n".join(g) for g in (group1, group2) if g)


def render_alpha_points_ending_alert(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    hours_left: int = 1,
    *,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Alpha Points claim-end warning (e.g. 1h before claim window closes)."""
    norm = normalize_lang(lang)
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    det = detail or {}
    extra = det.get("extra_json") or {}
    header_title, tok = _alpha_points_card_header(event, det, norm)
    ps = _resolve_alpha_points_phase_state(event, extra, now_dt)
    label = escape(tok) if tok else header_title

    if norm == "bn":
        hdr = f"⏳ <b>{label} Alpha Claim শেষ হতে আর মাত্র {to_bn_digits(int(hours_left))} ঘণ্টা!</b>"
    else:
        h_word = "hour" if int(hours_left) == 1 else "hours"
        hdr = f"⏳ <b>Only {int(hours_left)} {h_word} left to claim {label} Alpha Points!</b>"

    group1 = [hdr]
    reward_line = _format_alpha_points_reward_line(
        event, extra, norm, price_quote=price_quote, include_unlisted_note=False
    )
    if reward_line:
        group1.append(reward_line)
    tc_line = _format_alpha_points_threshold_cost_line(
        ps["active_threshold"], ps["cost_points"], norm
    )
    if tc_line:
        group1.append(tc_line)
    if ps["end_at"] is not None:
        group1.extend(
            build_event_countdown_lines(
                "running",
                ps["start_at"],
                ps["end_at"],
                norm,
                now_utc=now_dt,
                running_label_bn="Claim চলছে",
                running_label_en="Claim live",
            )
        )

    group2: list[str] = []
    if show_price_unavailable and tok and not is_stablecoin_token(tok) and not _is_fresh_non_stable_price_quote(price_quote, tok):
        group2.append(format_price_unavailable_line(tok, norm))
    group2.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True))
    return "\n\n".join("\n".join(g) for g in (group1, group2) if g)


def _clean_defi_prize_display(raw_text: Any, norm: str) -> str | None:
    """Normalize DeFi prize pool text cleanly (e.g. '1,000,000 USD' -> '$1,000,000'), or None if unpublished."""
    s = str(raw_text or "").strip()
    if not s:
        return None
    low = s.lower()
    if low in ("not published", "প্রকাশিত হয়নি", "tbd", "tba", "n/a", "none"):
        return None
    m_usd = re.match(r"^\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:USD)\s*$", s, re.IGNORECASE)
    if m_usd:
        return f"${m_usd.group(1)}"
    return s


def _format_dhaka_short_date_with_year(dt: datetime, norm: str) -> str:
    """Short Dhaka date with year: BN '৩০ জানু ২০২৭', EN '30 Jan 2027'."""
    dhaka_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    if norm == "bn":
        day_bn = to_bn_digits(dhaka_dt.day)
        mon_bn = _BN_MONTHS_SHORT[dhaka_dt.month]
        yr_bn = to_bn_digits(dhaka_dt.year)
        return f"{day_bn} {mon_bn} {yr_bn}"
    return f"{dhaka_dt.day} {dhaka_dt.strftime('%b')} {dhaka_dt.year}"


def _format_defi_short_countdown(delta: timedelta, norm: str) -> str:
    """Compact non-negative countdown for minimal DeFi header: '46d' / '৪৬ দিন' when >=1d, else '5h 20m'."""
    total_s = max(0, int(delta.total_seconds()))
    days = total_s // 86400
    if days >= 1:
        return f"{to_bn_digits(days)} দিন" if norm == "bn" else f"{days}d"
    return format_countdown_duration(timedelta(seconds=total_s), norm)


def _format_defi_min_deposit_plus(min_dep: str, dep_tok: str) -> str:
    """Format compact minimum deposit with trailing '+', e.g. '100 USDC+'."""
    raw = (min_dep or "").strip()
    if raw:
        cleaned = re.sub(r"^(?:min(?:imum)?\.?\s*|at\s+least\s+)", "", raw, flags=re.IGNORECASE).strip()
        if cleaned and not cleaned.endswith("+"):
            return f"{cleaned}+"
        return cleaned
    return (dep_tok or "").strip()


def _format_defi_reward_compact(rew_pool: str) -> str:
    """Normalize shorthand k pools cleanly (e.g. '$350k BNB' -> '$350,000 BNB')."""
    raw = (rew_pool or "").strip()
    if not raw:
        return ""
    m_k = re.match(r"^(\$?)(\d+(?:\.\d+)?)k(\s+[A-Za-z0-9]+)?$", raw, re.IGNORECASE)
    if m_k:
        prefix, num_s, tail = m_k.group(1), m_k.group(2), m_k.group(3) or ""
        try:
            expanded = int(Decimal(num_s) * 1000)
            return f"{prefix}{expanded:,}{tail}"
        except (InvalidOperation, ValueError):
            pass
    return raw


def _session_keycap(idx: int) -> str:
    if 1 <= idx <= 9:
        return _KEYCAP_DIGITS[idx]
    return f"{idx}."


def _build_defi_status_line(
    event: dict[str, Any],
    extra: dict[str, Any],
    norm: str,
    *,
    now_utc: datetime | None = None,
) -> str | None:
    """Single compact live status + countdown + end date line for Booster / Pre-TGE / DeFi alerts."""
    if bool(extra.get("dates_missing")):
        return None
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    deposit_close = _parse_iso_or_utc_dt(extra.get("deposit_close_at"))
    s_dt = _parse_iso_or_utc_dt(event.get("start_at"))
    e_dt = deposit_close or _parse_iso_or_utc_dt(event.get("end_at"))
    st = str(event.get("status") or "running").lower()

    if st == "ended" or (e_dt is not None and now_dt >= e_dt and st != "upcoming"):
        if e_dt is None:
            return None
        end_d = escape(format_dhaka_date_with_year(e_dt, norm))
        return (
            f"⚪ শেষ হয়ে গেছে · শেষ {end_d}"
            if norm == "bn"
            else f"⚪ Ended · Ended {end_d}"
        )

    if st == "upcoming" or (s_dt is not None and now_dt < s_dt):
        if s_dt is None:
            return None
        cd = escape(format_countdown_duration(s_dt - now_dt, norm))
        start_d = escape(format_dhaka_date_with_year(s_dt, norm))
        return (
            f"🟡 আসন্ন · শুরু হতে বাকি {cd} · শুরু {start_d}"
            if norm == "bn"
            else f"🟡 Upcoming · Starts in {cd} · Starts {start_d}"
        )

    if e_dt is None:
        return None
    cd = escape(format_countdown_duration(e_dt - now_dt, norm))
    end_d = escape(format_dhaka_date_with_year(e_dt, norm))
    return (
        f"🟢 চলছে · শেষ হতে বাকি {cd} · শেষ {end_d}"
        if norm == "bn"
        else f"🟢 Running · Ends in {cd} · Ends {end_d}"
    )


def _build_defi_minimal_status_line(
    event: dict[str, Any],
    extra: dict[str, Any],
    norm: str,
    *,
    now_utc: datetime | None = None,
    prize_disp: str | None = None,
) -> str | None:
    """Single compact live status + fresh non-negative countdown + Dhaka end date (+ optional prize).

    BN: '🟢 চলছে · বাকি ৪৬ দিন · শেষ ৩০ জানু ২০২৭ · 💰 $1,000,000'
    EN: '🟢 Running · 46d left · Ends 30 Jan 2027 · 💰 $1,000,000'
    Returns None when dates are missing/unknown (never invents fake dates).
    """
    prize_tail = f" · 💰 {escape(prize_disp)}" if prize_disp else ""
    if bool(extra.get("dates_missing")):
        return f"💰 {escape(prize_disp)}" if prize_disp else None
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    deposit_close = _parse_iso_or_utc_dt(extra.get("deposit_close_at"))
    s_dt = _parse_iso_or_utc_dt(event.get("start_at"))
    e_dt = deposit_close or _parse_iso_or_utc_dt(event.get("end_at"))
    st = str(event.get("status") or "running").lower()

    if st == "ended" or (e_dt is not None and now_dt >= e_dt and st != "upcoming"):
        if e_dt is None:
            return f"💰 {escape(prize_disp)}" if prize_disp else None
        end_d = escape(_format_dhaka_short_date_with_year(e_dt, norm))
        base = (
            f"⚪ শেষ হয়ে গেছে · শেষ {end_d}"
            if norm == "bn"
            else f"⚪ Ended · Ended {end_d}"
        )
        return f"{base}{prize_tail}"

    if st == "upcoming" or (s_dt is not None and now_dt < s_dt):
        if s_dt is None:
            return f"💰 {escape(prize_disp)}" if prize_disp else None
        cd = escape(_format_defi_short_countdown(s_dt - now_dt, norm))
        start_d = escape(_format_dhaka_short_date_with_year(s_dt, norm))
        base = (
            f"🟡 আসন্ন · শুরু হতে বাকি {cd} · শুরু {start_d}"
            if norm == "bn"
            else f"🟡 Upcoming · Starts in {cd} · Starts {start_d}"
        )
        return f"{base}{prize_tail}"

    if e_dt is None:
        return f"💰 {escape(prize_disp)}" if prize_disp else None
    cd = escape(_format_defi_short_countdown(e_dt - now_dt, norm))
    end_d = escape(_format_dhaka_short_date_with_year(e_dt, norm))
    base = (
        f"🟢 চলছে · বাকি {cd} · শেষ {end_d}"
        if norm == "bn"
        else f"🟢 Running · {cd} left · Ends {end_d}"
    )
    return f"{base}{prize_tail}"


def _format_defi_compact_session_line(
    session: dict[str, Any],
    idx: int,
    norm: str,
    *,
    is_equal_share: bool = False,
) -> str:
    """Single compact numbered session line for minimal DeFi card & notifications."""
    short_name = _compact_defi_session_name(session, idx)
    num_badge = f"⭐{_session_keycap(idx)}" if is_equal_share else _session_keycap(idx)
    parts: list[str] = [f"{num_badge} {escape(short_name)}"]

    min_part = _format_defi_min_deposit_plus(
        str(session.get("min_deposit") or ""),
        str(session.get("deposit_token") or ""),
    )
    if min_part:
        parts.append(escape(min_part))

    rew_part = _format_defi_reward_compact(str(session.get("reward_pool") or ""))
    if rew_part:
        parts.append(escape(rew_part))

    if not is_equal_share:
        apy = str(session.get("apy") or "").strip()
        s_mech = str(session.get("reward_mechanic") or "").strip().lower()
        if apy:
            parts.append(f"APY {escape(apy)}")
        elif s_mech == "apr_boost":
            parts.append("Boosted APR")
        elif s_mech == "proportional":
            parts.append("আনুপাতিক" if norm == "bn" else "Proportional")

    return " · ".join(parts)


def _build_defi_equal_share_priority_block(
    equal_rows: list[str], norm: str
) -> list[str]:
    """Owner-locked unique eye-catching equal-share priority block (per-session only).

    NEVER promises everyone / first-come / no conditions — always eligible participants.
    """
    if norm == "bn":
        hdr = "⭐⭐ <b>সমান ভাগের সুযোগ</b> ⭐⭐"
        benefit = "👉 যোগ্য অংশগ্রহণকারীদের মধ্যে সমান ভাগ"
    else:
        hdr = "⭐⭐ <b>Equal-Share Opportunity</b> ⭐⭐"
        benefit = "👉 Split equally among eligible participants"
    return [_DEFI_DIVIDER, hdr, *equal_rows, benefit, _DEFI_DIVIDER]


def _extract_short_defi_title(detail: dict[str, Any], event: dict[str, Any]) -> str:
    short_t = str(detail.get("short_title") or "").strip()
    raw_t = str(detail.get("title") or event.get("source_event_id") or "DeFi Event").strip()
    # Reject mid-word prefix truncations like "Introducing RWA Earn: Explor" when full title exists
    if short_t and raw_t and len(raw_t) > len(short_t) and raw_t.startswith(short_t):
        return raw_t
    if short_t and len(short_t) <= 36:
        return short_t
    if raw_t:
        return raw_t
    return "DeFi Event"


def render_defi_event(
    event: dict[str, Any],
    detail: dict[str, Any],
    vault: dict[str, Any] | None,
    onchain_stats: dict[str, Any] | None,
    lang: str,
    *,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Owner-locked MINIMAL DeFi Event card (BN + EN).

    - Short, scannable, fresh Dhaka countdown (never negative or cache-frozen)
    - Plain numbered lines for non-equal sessions
    - Unique eye-catching divider+stars+benefit priority block ONLY for equal-share session(s)
    - Full lock/receipt/min/eligibility/redemption details live in the Join Guide / Details screen
    """
    norm = normalize_lang(lang)
    extra = detail.get("extra_json") or {}
    eq_scope, _ = get_defi_equal_share_sessions(event, detail, vault)

    title_disp = _extract_short_defi_title(detail, event)
    prize_raw = _clean_defi_prize_display(
        event.get("prize_pool_text") or detail.get("reward_text"), norm
    )
    prize_disp = prize_raw
    defi_pool_tok: str | None = None
    defi_missing_usd = False
    if prize_raw:
        p_amt, p_tok = extract_nonstable_amount_and_token(
            prize_raw, event.get("prize_pool_amount"), event.get("prize_token")
        )
        if p_amt is not None and p_tok:
            defi_pool_tok = p_tok
            if _is_fresh_non_stable_price_quote(price_quote, p_tok) and price_quote is not None:
                prize_disp = f"{prize_raw} ≈ {format_usd_value(p_amt * price_quote.price_usdt)}"
            else:
                defi_missing_usd = True
    lines: list[str] = [f"🌐 <b>{escape(title_disp)}</b>"]
    status_line = _build_defi_minimal_status_line(
        event, extra, norm, now_utc=now_utc, prize_disp=prize_disp
    )
    if status_line:
        lines.append(status_line)

    raw_sessions = extra.get("sessions")
    sessions = [s for s in raw_sessions if isinstance(s, dict)] if isinstance(raw_sessions, list) else []
    if sessions:
        pending_eq_rows: list[str] = []
        for idx, sess in enumerate(sessions[:8], start=1):
            s_eq = (
                bool(sess.get("is_equal_share"))
                or str(sess.get("reward_mechanic") or "").strip().lower() == "equal_share"
            )
            if s_eq:
                pending_eq_rows.append(
                    _format_defi_compact_session_line(sess, idx, norm, is_equal_share=True)
                )
            else:
                if pending_eq_rows:
                    lines.extend(_build_defi_equal_share_priority_block(pending_eq_rows, norm))
                    pending_eq_rows = []
                lines.append(
                    _format_defi_compact_session_line(sess, idx, norm, is_equal_share=False)
                )
        if pending_eq_rows:
            lines.extend(_build_defi_equal_share_priority_block(pending_eq_rows, norm))
    else:
        # Single-vault compact summary
        v_name = str(extra.get("vault_name") or extra.get("protocol") or title_disp).strip()
        min_part = _format_defi_min_deposit_plus(
            str(extra.get("min_deposit") or ""),
            str(extra.get("deposit_token") or (vault or {}).get("deposit_token") or ""),
        )
        apy = str(extra.get("apy") or "").strip()
        parts: list[str] = [escape(v_name)]
        if min_part:
            parts.append(escape(min_part))
        if prize_disp and not status_line:
            parts.append(escape(prize_disp))
        if eq_scope == "all":
            row_txt = f"⭐1️⃣ {' · '.join(parts)}"
            lines.extend(_build_defi_equal_share_priority_block([row_txt], norm))
        else:
            if apy:
                parts.append(f"APY {escape(apy)}")
            elif str(extra.get("reward_mechanic") or "").strip().lower() == "apr_boost":
                parts.append("Boosted APR")
            if len(parts) > 1 or extra.get("vault_name"):
                lines.append(f"1️⃣ {' · '.join(parts)}")

    # Compact on-chain estimate ONLY when live mint events exist
    if vault and onchain_stats and onchain_stats.get("mint_events", 0) > 0:
        uniq = int(onchain_stats["unique_participants"])
        est_raw = onchain_stats.get("estimated_reward_per_person")
        est_lbl = escape(t(norm, "onchain_estimate_label"))
        if norm == "bn":
            oc_line = f"👥 {uniq:,} ওয়ালেট <i>({est_lbl})</i>"
            if est_raw is not None:
                oc_line += f" · ~${format_decimal(est_raw, max_decimals=2)}/জন"
        else:
            oc_line = f"👥 {uniq:,} wallets <i>({est_lbl})</i>"
            if est_raw is not None:
                oc_line += f" · ~${format_decimal(est_raw, max_decimals=2)}/user"
        lines.append(oc_line)

    if show_price_unavailable and defi_pool_tok and defi_missing_usd:
        lines.append(format_price_unavailable_line(defi_pool_tok, norm))

    link_label = "অফিসিয়াল লিংক" if norm == "bn" else "Official Link"
    link_html = format_official_hyperlink(
        event.get("official_url"), norm, with_icon=True, label=link_label
    )
    risk_short = "⚠️ মূলধন সুরক্ষিত নয়" if norm == "bn" else "⚠️ Principal is NOT protected"
    lines.append(f"{risk_short} · {link_html}")
    return "\n".join(lines)


def render_defi_equal_share_notification(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    *,
    vault: dict[str, Any] | None = None,
    onchain_stats: dict[str, Any] | None = None,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Priority BN/EN notification for Equal-Share DeFi events using the exact locked priority block.

    Highlights ONLY equal-share session(s) inside the divider+stars+benefit block;
    never promises everyone / first-come / no conditions.
    """
    norm = normalize_lang(lang)
    det = detail or {}
    extra = det.get("extra_json") or {}
    title_disp = _extract_short_defi_title(det, event)
    prize_raw = _clean_defi_prize_display(
        event.get("prize_pool_text") or det.get("reward_text"), norm
    )
    prize_disp = prize_raw
    defi_n_tok: str | None = None
    defi_n_missing = False
    if prize_raw:
        p_amt, p_tok = extract_nonstable_amount_and_token(
            prize_raw, event.get("prize_pool_amount"), event.get("prize_token")
        )
        if p_amt is not None and p_tok:
            defi_n_tok = p_tok
            if _is_fresh_non_stable_price_quote(price_quote, p_tok) and price_quote is not None:
                prize_disp = f"{prize_raw} ≈ {format_usd_value(p_amt * price_quote.price_usdt)}"
            else:
                defi_n_missing = True
    eq_scope, eq_sessions = get_defi_equal_share_sessions(event, det, vault)

    lines: list[str] = [f"🌐 <b>{escape(title_disp)}</b>"]
    status_line = _build_defi_minimal_status_line(
        event, extra, norm, now_utc=now_utc, prize_disp=prize_disp
    )
    if status_line:
        lines.append(status_line)

    raw_sessions = extra.get("sessions")
    sessions = [s for s in raw_sessions if isinstance(s, dict)] if isinstance(raw_sessions, list) else []
    eq_rows: list[str] = []
    if eq_scope == "partial" and eq_sessions:
        for s_item in eq_sessions[:4]:
            orig_idx = next(
                (i for i, orig in enumerate(sessions, start=1) if orig is s_item), 1
            )
            eq_rows.append(
                _format_defi_compact_session_line(s_item, orig_idx, norm, is_equal_share=True)
            )
    elif sessions:
        for idx, sess in enumerate(sessions[:4], start=1):
            eq_rows.append(
                _format_defi_compact_session_line(sess, idx, norm, is_equal_share=True)
            )
    else:
        v_name = str(extra.get("vault_name") or extra.get("protocol") or title_disp).strip()
        min_part = _format_defi_min_deposit_plus(
            str(extra.get("min_deposit") or ""),
            str(extra.get("deposit_token") or (vault or {}).get("deposit_token") or ""),
        )
        parts = [escape(v_name)]
        if min_part:
            parts.append(escape(min_part))
        if prize_disp:
            parts.append(escape(prize_disp))
        eq_rows.append(f"⭐1️⃣ {' · '.join(parts)}")

    lines.extend(_build_defi_equal_share_priority_block(eq_rows, norm))

    if vault and onchain_stats and onchain_stats.get("mint_events", 0) > 0:
        uniq = int(onchain_stats["unique_participants"])
        est_raw = onchain_stats.get("estimated_reward_per_person")
        if norm == "bn":
            oc_line = f"👥 {to_bn_digits(f'{uniq:,}')} ওয়ালেট (অন-চেইন আনুমানিক)"
            if est_raw is not None:
                oc_line += f" · ~${format_decimal(est_raw, max_decimals=2)}/জন"
        else:
            oc_line = f"👥 {uniq:,} wallets (on-chain est.)"
            if est_raw is not None:
                oc_line += f" · ~${format_decimal(est_raw, max_decimals=2)}/user"
        lines.append(oc_line)

    if show_price_unavailable and defi_n_tok and defi_n_missing:
        lines.append(format_price_unavailable_line(defi_n_tok, norm))

    link_label = "অফিসিয়াল লিংক" if norm == "bn" else "Official Link"
    link_html = format_official_hyperlink(
        event.get("official_url"), norm, with_icon=True, label=link_label
    )
    risk_short = "⚠️ মূলধন সুরক্ষিত নয়" if norm == "bn" else "⚠️ Principal is NOT protected"
    lines.append(f"{risk_short} · {link_html}")
    return "\n".join(lines)


def render_defi_equal_share_update_notification(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    onchain_stats: dict[str, Any],
    lang: str,
    *,
    now_utc: datetime | None = None,
) -> str:
    """Material-change on-chain participant & per-person reward update for Equal-Share DeFi."""
    norm = normalize_lang(lang)
    det = detail or {}
    extra = det.get("extra_json") or {}
    short_t = str(det.get("short_title") or "").strip()
    raw_t = str(det.get("title") or "DeFi Event").strip()
    title = raw_t if (not short_t or (len(raw_t) > len(short_t) and raw_t.startswith(short_t))) else short_t
    uniq = int(onchain_stats.get("unique_participants") or 0)
    est_raw = onchain_stats.get("estimated_reward_per_person")
    est_str = format_decimal(est_raw, max_decimals=2) if est_raw is not None else None

    if norm == "bn":
        hdr = f"⭐ <b>{escape(title)} — সমান ভাগ আপডেট</b>"
    else:
        hdr = f"⭐ <b>{escape(title)} — Equal Share Update</b>"

    group1: list[str] = [hdr]
    status_line = _build_defi_status_line(event, extra, norm, now_utc=now_utc)
    if status_line:
        group1.append(status_line)

    group2: list[str] = []
    if norm == "bn":
        group2.append(
            f"👥 অংশগ্রহণকারী: <b>{to_bn_digits(f'{uniq:,}')}</b> ওয়ালেট "
            f"<i>({escape(t(norm, 'onchain_estimate_label'))})</i>"
        )
        if est_str is not None:
            group2.append(f"🎁 জনপ্রতি আনুমানিক (পুল ÷ অংশগ্রহণকারী): <b>~${est_str} USD</b>")
    else:
        group2.append(
            f"👥 Participants: <b>{uniq:,}</b> wallets "
            f"<i>({escape(t(norm, 'onchain_estimate_label'))})</i>"
        )
        if est_str is not None:
            group2.append(f"🎁 Est. per person (pool ÷ participants): <b>~${est_str} USD</b>")

    link_label = "অফিসিয়াল লিংক" if norm == "bn" else "Official Link"
    link_html = format_official_hyperlink(
        event.get("official_url"), norm, with_icon=True, label=link_label
    )
    risk_short = "⚠️ মূলধন সুরক্ষিত নয়" if norm == "bn" else "⚠️ Principal is NOT protected"
    group3 = [f"{risk_short} · {link_html}"]
    return "\n\n".join("\n".join(g) for g in (group1, group2, group3) if g)


def _format_booster_count(n: int, norm: str) -> str:
    return f"{n:,}"


def render_booster_campaign(
    event: dict[str, Any],
    detail: dict[str, Any],
    lang: str,
    *,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Owner-locked Booster Campaign template (BN + EN) with live participant counts,
    optional verified eligible count, optional slots/remaining math, grouped sectors/tasks,
    honest stale indicator, and zero invented counts/slots.
    """
    norm = normalize_lang(lang)
    extra = detail.get("extra_json") or {}
    dates_unknown = bool(extra.get("dates_missing"))
    deposit_close = _parse_iso_or_utc_dt(extra.get("deposit_close_at"))
    target_start = None if dates_unknown else event.get("start_at")
    target_end = None if dates_unknown else (deposit_close or event.get("end_at"))

    raw_title = str(detail.get("title") or extra.get("project") or "Booster Campaign").strip()
    if not raw_title.lower().startswith("booster"):
        hdr_title = f"Booster Campaign — {raw_title}"
    else:
        hdr_title = raw_title

    group1: list[str] = [f"🚀 <b>{escape(hdr_title)}</b>"]

    status_line = _build_defi_status_line(event, extra, norm, now_utc=now_utc)
    if status_line:
        group1.append(status_line)

    reward_disp = _clean_defi_prize_display(
        detail.get("reward_text") or event.get("prize_pool_text"), norm
    )
    booster_tok: str | None = None
    booster_missing_usd = False
    if reward_disp:
        rew_html, booster_tok, booster_missing_usd = format_nonstable_reward_value(
            reward_disp,
            event.get("prize_pool_amount"),
            extra.get("token") or event.get("prize_token"),
            price_quote=price_quote,
        )
        if norm == "bn":
            group1.append(f"🎁 মোট reward: <b>{rew_html}</b>")
        else:
            group1.append(f"🎁 Total reward: <b>{rew_html}</b>")

    joined = extra.get("joined_count")
    data_at = _parse_iso_or_utc_dt(extra.get("booster_data_at"))
    is_stale = bool(extra.get("booster_stale"))
    if joined is not None:
        try:
            joined_int = int(joined)
        except (TypeError, ValueError):
            joined_int = None
        if joined_int is not None and joined_int >= 0:
            time_tail = ""
            if data_at is not None:
                d_str = escape(format_dhaka_time_short(data_at, norm))
                time_tail = f" (Binance data {d_str})"
            if norm == "bn":
                group1.append(
                    f"👥 Join করেছে: <b>{joined_int:,} জন</b>{time_tail}"
                )
            else:
                group1.append(
                    f"👥 Joined: <b>{joined_int:,}</b>{time_tail}"
                )

    eligible = extra.get("eligible_count")
    if eligible is not None:
        try:
            elig_int = int(eligible)
        except (TypeError, ValueError):
            elig_int = None
        if elig_int is not None and elig_int >= 0:
            if norm == "bn":
                group1.append(f"✅ সব task শেষ করে eligible: <b>{elig_int:,} জন</b>")
            else:
                group1.append(f"✅ Eligible (all tasks done): <b>{elig_int:,}</b>")

    total_slots = extra.get("total_slots")
    if total_slots is not None:
        try:
            ts_int = int(total_slots)
        except (TypeError, ValueError):
            ts_int = 0
        if ts_int > 0:
            rem_raw = extra.get("remaining_slots")
            if rem_raw is None and joined is not None:
                try:
                    rem_int: int | None = max(0, ts_int - int(joined))
                except (TypeError, ValueError):
                    rem_int = None
            else:
                try:
                    rem_int = max(0, int(rem_raw)) if rem_raw is not None else None
                except (TypeError, ValueError):
                    rem_int = None
            if rem_int is not None:
                if rem_int == 0:
                    if norm == "bn":
                        group1.append(f"🎟️ মোট slot: <b>{ts_int:,}</b> · <b>Slot পূর্ণ!</b>")
                    else:
                        group1.append(f"🎟️ Total slots: <b>{ts_int:,}</b> · <b>Slots Full!</b>")
                else:
                    if norm == "bn":
                        group1.append(f"🎟️ মোট slot: <b>{ts_int:,}</b> · বাকি: <b>{rem_int:,}</b>")
                    else:
                        group1.append(f"🎟️ Total slots: <b>{ts_int:,}</b> · Remaining: <b>{rem_int:,}</b>")
            else:
                if norm == "bn":
                    group1.append(f"🎟️ মোট slot: <b>{ts_int:,}</b>")
                else:
                    group1.append(f"🎟️ Total slots: <b>{ts_int:,}</b>")

    if show_price_unavailable and booster_tok and booster_missing_usd:
        group1.append(format_price_unavailable_line(booster_tok, norm))

    if is_stale:
        group1.append(
            "⚠️ <i>ডেটা পুরোনো (সর্বশেষ যাচাই ব্যর্থ, আগের সঠিক সংখ্যা দেখানো হচ্ছে)</i>"
            if norm == "bn"
            else "⚠️ <i>Stale data (latest check failed, showing last verified count)</i>"
        )

    groups: list[list[str]] = [group1]

    # Grouped Sectors / Tasks (or flat quests fallback)
    sectors = extra.get("booster_sectors")
    quests = extra.get("quests") or []
    task_group: list[str] = []
    if isinstance(sectors, list) and sectors:
        task_group.append("📋 <b>সেক্টর ও টাস্ক:</b>" if norm == "bn" else "📋 <b>Sectors &amp; Tasks:</b>")
        for s_idx, sec in enumerate(sectors[:6], start=1):
            if not isinstance(sec, dict):
                continue
            s_name = str(sec.get("name") or f"Sector {s_idx}").strip()
            s_meta: list[str] = []
            if sec.get("reward_text"):
                s_meta.append(f"🎁 {escape(str(sec['reward_text']))}")
            if sec.get("joined_count") is not None:
                s_meta.append(f"👥 {int(sec['joined_count']):,}")
            if sec.get("eligible_count") is not None:
                elig_lbl = "Eligible" if norm == "en" else "Eligible"
                s_meta.append(f"✅ {elig_lbl}: {int(sec['eligible_count']):,}")
            meta_tail = f" ({' · '.join(s_meta)})" if s_meta else ""
            task_group.append(f"• <b>{escape(s_name)}</b>{meta_tail}")
            for t_idx, tk in enumerate((sec.get("tasks") or [])[:8], start=1):
                if not isinstance(tk, dict):
                    continue
                t_title = escape(str(tk.get("title") or "").strip())
                if not t_title:
                    continue
                pts_str = f" (+{int(tk['points'])} pts)" if tk.get("points") is not None else ""
                task_group.append(f"  {t_idx}. {t_title}{pts_str}")
    elif isinstance(quests, list) and quests:
        task_group.append("📋 <b>টাস্ক তালিকা:</b>" if norm == "bn" else "📋 <b>Task List:</b>")
        for idx, q in enumerate(quests[:10], start=1):
            if isinstance(q, dict):
                action = escape(str(q.get("action", "")).strip())
                pts_str = f" (+{int(q['points'])} pts)" if q.get("points") is not None else ""
                verify = escape(str(q.get("verification", "")).strip())
                v_part = f" <i>({verify})</i>" if verify else ""
                task_group.append(f"  {idx}. {action}{pts_str}{v_part}")
            else:
                task_group.append(f"  {idx}. {escape(str(q))}")
    if task_group:
        groups.append(task_group)

    # Lock / Vesting · Alpha Points requirement/cost · Claim deadline (verified fields only)
    meta_parts: list[str] = []
    vesting = str(extra.get("vesting") or "").strip()
    unlock_date = str(extra.get("unlock_date") or "").strip()
    if vesting:
        meta_parts.append(f"🔒 {escape(vesting)}")
    if unlock_date and unlock_date.lower() not in ("not published", "প্রকাশিত হয়নি"):
        meta_parts.append(f"🔓 {escape(unlock_date)}")

    alpha_req = str(extra.get("alpha_threshold") or "").strip()
    if not alpha_req:
        a_th = extra.get("alpha_points_threshold")
        a_cost = extra.get("alpha_points_cost")
        if a_th is not None and a_cost is not None:
            alpha_req = (
                f"{a_th}+ Alpha Points (খরচ {a_cost})"
                if norm == "bn"
                else f"{a_th}+ Alpha Points (cost {a_cost})"
            )
        elif a_th is not None:
            alpha_req = f"{a_th}+ Alpha Points"
    if alpha_req and alpha_req.lower() not in ("not published", "প্রকাশিত হয়নি"):
        meta_parts.append(f"🎯 {escape(alpha_req)}")

    claim_dt = _parse_iso_or_utc_dt(extra.get("claim_deadline_at"))
    if claim_dt is not None:
        c_disp = escape(format_dhaka_event_datetime(claim_dt, norm))
        meta_parts.append(
            f"⏰ Claim শেষ: {c_disp}" if norm == "bn" else f"⏰ Claim by: {c_disp}"
        )

    if meta_parts:
        groups.append([" · ".join(meta_parts)])

    # Compact curated join guide if present
    guide_group: list[str] = []
    _append_compact_join_guide(guide_group, detail, norm)
    if guide_group:
        groups.append([g.lstrip("\n") for g in guide_group])

    # Honest data disclaimer + official hyperlink footer
    link_label = "অফিসিয়াল লিংক" if norm == "bn" else "Official Link"
    link_html = format_official_hyperlink(
        event.get("official_url"), norm, with_icon=True, label=link_label
    )
    if norm == "bn":
        footer = [
            "ℹ️ সংখ্যা Binance-এর সর্বশেষ data, আসল সংখ্যা বেশি হতে পারে",
            f"{link_html} · নিজের progress শুধু Wallet-এ",
        ]
    else:
        footer = [
            "ℹ️ Counts reflect latest Binance data; actual numbers may be higher",
            f"{link_html} · Personal progress in Binance Wallet only",
        ]
    groups.append(footer)

    return "\n\n".join("\n".join(g) for g in groups if g)


def _pre_tge_display_name(event: dict[str, Any], detail: dict[str, Any]) -> str:
    extra = detail.get("extra_json") or {}
    proj = str(extra.get("project") or "").strip()
    tok = str(extra.get("token") or event.get("prize_token") or "").strip()
    if proj:
        proj_clean = re.sub(r"^Pre[- ]?TGE\s*[—–\-:]\s*", "", proj, flags=re.IGNORECASE).strip()
        if tok and f"({tok.lower()})" not in proj_clean.lower():
            return f"{proj_clean} ({tok})"
        return proj_clean
    raw_t = str(detail.get("short_title") or detail.get("title") or "Pre-TGE").strip()
    cleaned = re.sub(r"^Pre[- ]?TGE\s*[—–\-:]\s*", "", raw_t, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"\s+(?:Exclusive\s+)?Pre[- ]?TGE$", "", cleaned, flags=re.IGNORECASE).strip() or cleaned or raw_t
    if tok and f"({tok.lower()})" not in cleaned.lower():
        return f"{cleaned} ({tok})"
    return cleaned


def _pre_tge_status_line(
    event: dict[str, Any], extra: dict[str, Any], norm: str, *, now_utc: datetime | None = None
) -> str | None:
    if bool(extra.get("dates_missing")):
        return None
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    s_dt = _parse_iso_or_utc_dt(extra.get("commit_start_at")) or _parse_iso_or_utc_dt(event.get("start_at"))
    e_dt = _parse_iso_or_utc_dt(extra.get("commit_end_at")) or _parse_iso_or_utc_dt(event.get("end_at"))
    st = str(event.get("status") or "running").lower()

    if st == "ended" or (e_dt is not None and now_dt >= e_dt and st != "upcoming"):
        return "⚪ শেষ হয়েছে" if norm == "bn" else "⚪ Ended"
    if st == "upcoming" or (s_dt is not None and now_dt < s_dt):
        if s_dt is None:
            return None
        cd = escape(_format_defi_short_countdown(s_dt - now_dt, norm))
        return (
            f"🟡 আসন্ন · শুরু হতে বাকি {cd}"
            if norm == "bn"
            else f"🟡 Upcoming · Starts in {cd}"
        )
    if e_dt is None:
        return None
    cd = escape(_format_defi_short_countdown(e_dt - now_dt, norm))
    return (
        f"🟢 চলছে · শেষ হতে বাকি {cd}"
        if norm == "bn"
        else f"🟢 Running · Ends in {cd}"
    )


def _format_pre_tge_raise_line(extra: dict[str, Any], norm: str) -> str | None:
    usd = str(extra.get("total_raise_usd") or "").strip()
    asset = str(extra.get("raise_asset") or "BNB").strip()
    raw = str(extra.get("total_raise_text") or "").strip()
    if usd:
        if norm == "bn":
            return f"💰 মোট তোলা হবে: {escape(usd)} {escape(asset)}-তে"
        return f"💰 Total raise: {escape(usd)} in {escape(asset)}"
    if raw:
        if norm == "bn":
            return f"💰 মোট তোলা হবে: {escape(raw)}"
        return f"💰 Total raise: {escape(raw)}"
    return None


def _format_pre_tge_cap_alloc_line(extra: dict[str, Any], norm: str) -> str | None:
    cap = str(extra.get("per_user_cap") or "").strip()
    alloc = str(extra.get("allocation_rule") or "").strip().lower()
    parts: list[str] = []
    if cap:
        parts.append(f"👤 সর্বোচ্চ: {escape(cap)}" if norm == "bn" else f"👤 Max: {escape(cap)}")
    if alloc == "pro_rata":
        parts.append("ভাগ: জমা অনুযায়ী" if norm == "bn" else "Allocation: Pro-rata")
    if not parts:
        return None
    return " · ".join(parts)


def render_pre_tge_event(
    event: dict[str, Any],
    detail: dict[str, Any],
    lang: str,
    *,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Owner-locked minimal Web3 Pre-TGE event card (BN + EN, strictly separate from Booster)."""
    norm = normalize_lang(lang)
    extra = detail.get("extra_json") or {}
    name = _pre_tge_display_name(event, detail)
    lines: list[str] = [f"🌱 <b>Pre-TGE — {escape(name)}</b>"]

    status_line = _pre_tge_status_line(event, extra, norm, now_utc=now_utc)
    if status_line:
        lines.append(status_line)

    raise_line = _format_pre_tge_raise_line(extra, norm)
    if raise_line:
        lines.append(raise_line)

    pre_missing_tokens: list[str] = []
    tokens_txt = str(
        extra.get("total_tokens_text") or detail.get("reward_text") or event.get("prize_pool_text") or ""
    ).strip()
    if tokens_txt and tokens_txt.lower() not in ("not published", "প্রকাশিত হয়নি") and tokens_txt != str(extra.get("total_raise_text") or "").strip():
        tok_html, pre_tok, pre_tok_miss = format_nonstable_reward_value(
            tokens_txt,
            None,
            extra.get("token") or event.get("prize_token"),
            price_quote=price_quote,
        )
        if pre_tok and pre_tok_miss:
            pre_missing_tokens.append(pre_tok)
        lines.append(
            f"🪙 মোট token: {tok_html}"
            if norm == "bn"
            else f"🪙 Total tokens: {tok_html}"
        )

    cap_raw = str(extra.get("per_user_cap") or "").strip()
    alloc_raw = str(extra.get("allocation_rule") or "").strip().lower()
    cap_parts: list[str] = []
    if cap_raw:
        cap_html, cap_tok, cap_miss = format_nonstable_reward_value(
            cap_raw, None, extra.get("raise_asset"), price_quote=price_quote
        )
        if cap_tok and cap_miss and cap_tok not in pre_missing_tokens:
            pre_missing_tokens.append(cap_tok)
        cap_parts.append(f"👤 সর্বোচ্চ: {cap_html}" if norm == "bn" else f"👤 Max: {cap_html}")
    if alloc_raw == "pro_rata":
        cap_parts.append("ভাগ: জমা অনুযায়ী" if norm == "bn" else "Allocation: Pro-rata")
    if cap_parts:
        lines.append(" · ".join(cap_parts))

    alpha_raw = str(extra.get("alpha_threshold") or "").strip()
    if not alpha_raw and extra.get("alpha_points_threshold") is not None:
        alpha_raw = f"{int(extra['alpha_points_threshold'])}+"
    if alpha_raw and alpha_raw.lower() not in ("not published", "প্রকাশিত হয়নি"):
        clean_ap = re.sub(r"\s*Alpha\s+Points.*$", "", alpha_raw, flags=re.IGNORECASE).strip()
        lines.append(f"🎯 Alpha Points: {escape(clean_ap or alpha_raw)}")

    s_dt = _parse_iso_or_utc_dt(extra.get("commit_start_at")) or _parse_iso_or_utc_dt(event.get("start_at"))
    e_dt = _parse_iso_or_utc_dt(extra.get("commit_end_at")) or _parse_iso_or_utc_dt(event.get("end_at"))
    if s_dt is not None and e_dt is not None and not extra.get("dates_missing"):
        s_dh = escape(format_dhaka_event_datetime_short(s_dt, norm))
        e_dh = escape(format_dhaka_event_datetime_short(e_dt, norm))
        if norm == "bn":
            lines.append(f"🕐 Commit শুরু: {s_dh} · শেষ: {e_dh}")
        else:
            lines.append(f"🕐 Commit starts: {s_dh} · Ends: {e_dh}")

    alloc_res = extra.get("allocation_result")
    if isinstance(alloc_res, dict) and (alloc_res.get("total_committed_bnb") or alloc_res.get("oversubscription")):
        res_parts: list[str] = []
        if alloc_res.get("total_committed_bnb"):
            lbl_c = "মোট জমা" if norm == "bn" else "Total committed"
            res_parts.append(f"{lbl_c}: {escape(str(alloc_res['total_committed_bnb']))}")
        if alloc_res.get("oversubscription"):
            res_parts.append(f"Oversubscribed: {escape(str(alloc_res['oversubscription']))}")
        if res_parts:
            lines.append(f"📊 {' · '.join(res_parts)}")

    if extra.get("tokens_locked") or extra.get("vesting"):
        lines.append(
            "🔒 Token lock থাকবে, সাথে সাথে বিক্রি নয়"
            if norm == "bn"
            else "🔒 Tokens stay locked, not immediately tradable"
        )

    if show_price_unavailable and pre_missing_tokens:
        lines.append(format_price_unavailable_line(pre_missing_tokens[0], norm))

    link_label = "অফিসিয়াল লিংক" if norm == "bn" else "Official Link"
    lines.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True, label=link_label))
    return "\n".join(lines)


def render_pre_tge_new_notification(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    *,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Notification 1: New Pre-TGE detected (BN + EN)."""
    norm = normalize_lang(lang)
    det = detail or {}
    card = render_pre_tge_event(
        event,
        det,
        norm,
        price_quote=price_quote,
        now_utc=now_utc,
        show_price_unavailable=show_price_unavailable,
    )
    name = _pre_tge_display_name(event, det)
    new_hdr = (
        f"🌱 <b>নতুন Pre-TGE — {escape(name)}</b>"
        if norm == "bn"
        else f"🌱 <b>New Pre-TGE — {escape(name)}</b>"
    )
    parts = card.splitlines()
    if parts:
        parts[0] = new_hdr
    return "\n".join(parts)


def render_pre_tge_commit_started_notification(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    *,
    now_utc: datetime | None = None,
) -> str:
    """Notification 2: Pre-TGE Commit Started (BN + EN)."""
    norm = normalize_lang(lang)
    det = detail or {}
    extra = det.get("extra_json") or {}
    name = _pre_tge_display_name(event, det)
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    e_dt = _parse_iso_or_utc_dt(extra.get("commit_end_at")) or _parse_iso_or_utc_dt(event.get("end_at"))

    lines: list[str] = [
        f"🟢 <b>Pre-TGE Commit শুরু হয়েছে — {escape(name)}</b>"
        if norm == "bn"
        else f"🟢 <b>Pre-TGE Commit Live — {escape(name)}</b>"
    ]
    cap_line = _format_pre_tge_cap_alloc_line(extra, norm)
    if cap_line:
        if extra.get("unused_bnb_refund"):
            cap_line += " (অব্যবহৃত BNB ফেরত)" if norm == "bn" else " (unused BNB refunded)"
        lines.append(cap_line)
    alpha_raw = str(extra.get("alpha_threshold") or "").strip()
    if not alpha_raw and extra.get("alpha_points_threshold") is not None:
        alpha_raw = f"{int(extra['alpha_points_threshold'])}+"
    if alpha_raw:
        clean_ap = re.sub(r"\s*Alpha\s+Points.*$", "", alpha_raw, flags=re.IGNORECASE).strip()
        lines.append(f"🎯 Alpha Points: {escape(clean_ap or alpha_raw)}")
    if e_dt is not None:
        e_dh = escape(format_dhaka_event_datetime_short(e_dt, norm))
        cd = escape(_format_defi_short_countdown(e_dt - now_dt, norm)) if e_dt > now_dt else ""
        if norm == "bn":
            tail = f" (বাকি {cd})" if cd else ""
            lines.append(f"🕐 Commit শেষ: {e_dh} Dhaka{tail}")
        else:
            tail = f" ({cd} left)" if cd else ""
            lines.append(f"🕐 Commit ends: {e_dh} Dhaka{tail}")
    if extra.get("tokens_locked") or extra.get("vesting"):
        lines.append(
            "🔒 Token lock থাকবে, সাথে সাথে বিক্রি নয়"
            if norm == "bn"
            else "🔒 Tokens stay locked, not immediately tradable"
        )
    link_label = "অফিসিয়াল লিংক" if norm == "bn" else "Official Link"
    lines.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True, label=link_label))
    return "\n".join(lines)


def render_pre_tge_commit_ended_notification(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    *,
    now_utc: datetime | None = None,
) -> str:
    """Notification 3: Pre-TGE Commit Ended (BN + EN)."""
    _ = now_utc
    norm = normalize_lang(lang)
    det = detail or {}
    extra = det.get("extra_json") or {}
    name = _pre_tge_display_name(event, det)
    e_dt = _parse_iso_or_utc_dt(extra.get("commit_end_at")) or _parse_iso_or_utc_dt(event.get("end_at"))

    lines: list[str] = [
        f"⚪ <b>Pre-TGE Commit শেষ হয়েছে — {escape(name)}</b>"
        if norm == "bn"
        else f"⚪ <b>Pre-TGE Commit Ended — {escape(name)}</b>"
    ]
    if e_dt is not None:
        e_dh = escape(format_dhaka_event_datetime_short(e_dt, norm))
        lines.append(f"🕐 শেষ হয়েছে: {e_dh} Dhaka" if norm == "bn" else f"🕐 Ended: {e_dh} Dhaka")
    lines.append(
        "ℹ️ অব্যবহৃত BNB ফেরত ও নিজের বরাদ্দ দেখতে Binance Wallet > Assets চেক করুন।"
        if norm == "bn"
        else "ℹ️ Check Binance Wallet > Assets for your unused BNB refund and allocation."
    )
    link_label = "অফিসিয়াল লিংক" if norm == "bn" else "Official Link"
    lines.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True, label=link_label))
    return "\n".join(lines)


def render_pre_tge_allocation_notification(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    *,
    allocation_result: dict[str, Any] | None = None,
) -> str:
    """Notification 4: Pre-TGE Official Allocation Result (total only; personal allocation unknown -> check Wallet Assets)."""
    norm = normalize_lang(lang)
    det = detail or {}
    extra = det.get("extra_json") or {}
    res = allocation_result or extra.get("allocation_result") or {}
    name = _pre_tge_display_name(event, det)

    lines: list[str] = [
        f"📊 <b>Pre-TGE বরাদ্দ ফলাফল — {escape(name)}</b>"
        if norm == "bn"
        else f"📊 <b>Pre-TGE Allocation Result — {escape(name)}</b>"
    ]
    stat_parts: list[str] = []
    if res.get("total_committed_bnb"):
        lbl_c = "মোট জমা" if norm == "bn" else "Total committed"
        stat_parts.append(f"💰 {lbl_c}: <b>{escape(str(res['total_committed_bnb']))}</b>")
    if res.get("oversubscription"):
        stat_parts.append(f"Oversubscribed: <b>{escape(str(res['oversubscription']))}</b>")
    if res.get("total_participants"):
        lbl_p = "অংশগ্রহণকারী" if norm == "bn" else "Participants"
        stat_parts.append(f"👥 {lbl_p}: <b>{escape(str(res['total_participants']))}</b>")
    if stat_parts:
        lines.append(" · ".join(stat_parts))
    lines.append(
        "ℹ️ ব্যক্তিগত বরাদ্দ বট জানে না — নিজের বরাদ্দ দেখতে Binance Wallet > Assets চেক করুন।"
        if norm == "bn"
        else "ℹ️ Personal allocation is unknown — check Binance Wallet > Assets for your share."
    )
    if extra.get("tokens_locked") or extra.get("vesting"):
        lines.append(
            "🔒 Token lock থাকবে, সাথে সাথে বিক্রি নয়"
            if norm == "bn"
            else "🔒 Tokens stay locked, not immediately tradable"
        )
    link_label = "অফিসিয়াল লিংক" if norm == "bn" else "Official Link"
    lines.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True, label=link_label))
    return "\n".join(lines)


def render_booster_slots_low_notification(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    *,
    joined_count: int,
    total_slots: int,
    remaining_slots: int,
    data_at: Any = None,
    now_utc: datetime | None = None,
) -> str:
    """Booster slot-low warning notification (<=10% or <=1,000 slots remaining)."""
    norm = normalize_lang(lang)
    det = detail or {}
    extra = det.get("extra_json") or {}
    title = str(det.get("short_title") or det.get("title") or "Booster Campaign").strip()
    d_dt = _parse_iso_or_utc_dt(data_at) or _parse_iso_or_utc_dt(extra.get("booster_data_at"))
    time_tail = f" (Binance data {escape(format_dhaka_time_short(d_dt, norm))})" if d_dt else ""

    if norm == "bn":
        hdr = f"⚠️ <b>{escape(title)} — Booster Slot প্রায় শেষ!</b>"
        stat_lines = [
            f"🎟️ মোট slot: <b>{total_slots:,}</b> · বাকি: <b>{remaining_slots:,}</b>",
            f"👥 Join করেছে: <b>{joined_count:,} জন</b>{time_tail}",
        ]
    else:
        hdr = f"⚠️ <b>{escape(title)} — Booster Slots Running Low!</b>"
        stat_lines = [
            f"🎟️ Total slots: <b>{total_slots:,}</b> · Remaining: <b>{remaining_slots:,}</b>",
            f"👥 Joined: <b>{joined_count:,}</b>{time_tail}",
        ]

    group1 = [hdr]
    status_line = _build_defi_status_line(event, extra, norm, now_utc=now_utc)
    if status_line:
        group1.append(status_line)

    link_label = "অফিসিয়াল লিংক" if norm == "bn" else "Official Link"
    group3 = [format_official_hyperlink(event.get("official_url"), norm, with_icon=True, label=link_label)]
    return "\n\n".join("\n".join(g) for g in (group1, stat_lines, group3) if g)


def render_booster_slots_full_notification(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    *,
    joined_count: int,
    total_slots: int,
    data_at: Any = None,
    now_utc: datetime | None = None,
) -> str:
    """Booster slots-full alert notification (remaining == 0)."""
    norm = normalize_lang(lang)
    det = detail or {}
    extra = det.get("extra_json") or {}
    title = str(det.get("short_title") or det.get("title") or "Booster Campaign").strip()
    d_dt = _parse_iso_or_utc_dt(data_at) or _parse_iso_or_utc_dt(extra.get("booster_data_at"))
    time_tail = f" (Binance data {escape(format_dhaka_time_short(d_dt, norm))})" if d_dt else ""

    if norm == "bn":
        hdr = f"🚫 <b>{escape(title)} — Booster Slot পূর্ণ হয়ে গেছে!</b>"
        stat_lines = [
            f"🎟️ মোট slot: <b>{total_slots:,}</b> · বাকি: <b>0</b>",
            f"👥 Join করেছে: <b>{joined_count:,} জন</b>{time_tail}",
        ]
    else:
        hdr = f"🚫 <b>{escape(title)} — Booster Slots Are Full!</b>"
        stat_lines = [
            f"🎟️ Total slots: <b>{total_slots:,}</b> · Remaining: <b>0</b>",
            f"👥 Joined: <b>{joined_count:,}</b>{time_tail}",
        ]

    link_label = "অফিসিয়াল লিংক" if norm == "bn" else "Official Link"
    group3 = [format_official_hyperlink(event.get("official_url"), norm, with_icon=True, label=link_label)]
    return "\n\n".join("\n".join(g) for g in ([hdr], stat_lines, group3) if g)


def render_booster_claim_ending_notification(
    event: dict[str, Any],
    detail: dict[str, Any] | None,
    lang: str,
    *,
    claim_deadline_at: datetime,
    now_utc: datetime | None = None,
) -> str:
    """Booster reward claim deadline warning (24h before claim expires)."""
    norm = normalize_lang(lang)
    det = detail or {}
    title = str(det.get("short_title") or det.get("title") or "Booster Campaign").strip()
    now_dt = ensure_utc(now_utc) if now_utc is not None else datetime.now(timezone.utc)
    rem_s = escape(format_countdown_duration(claim_deadline_at - now_dt, norm))
    c_disp = escape(format_dhaka_event_datetime(claim_deadline_at, norm))

    if norm == "bn":
        lines = [
            f"⏰ <b>{escape(title)} — Booster Reward Claim শেষ হতে বাকি {rem_s}!</b>",
            f"শেষ: {c_disp}",
            "⚡ Binance Wallet > Booster থেকে সময় শেষ হওয়ার আগেই reward claim করুন।",
        ]
    else:
        lines = [
            f"⏰ <b>{escape(title)} — Booster Reward Claim Ends in {rem_s}!</b>",
            f"Deadline: {c_disp}",
            "⚡ Claim your rewards in Binance Wallet > Booster before the deadline closes.",
        ]
    link_label = "অফিসিয়াল লিংক" if norm == "bn" else "Official Link"
    lines.append(format_official_hyperlink(event.get("official_url"), norm, with_icon=True, label=link_label))
    return "\n\n".join([lines[0] + "\n" + lines[1], lines[2], lines[3]])


def render_event_join_guide_view(
    event: dict[str, Any],
    detail: dict[str, Any],
    lang: str,
    *,
    snapshot: dict[str, Any] | None = None,
    price_quote: TokenPriceQuote | None = None,
    now_utc: datetime | None = None,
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

    if event.get("event_type") == "alpha_trading":
        eb_lines = format_alpha_multiplier_schedule_lines(
            event, extra, norm, now_utc=now_utc
        )
        rising_line = _format_alpha_rising_trader_line(extra, norm)
        if eb_lines or rising_line:
            lines.append("")
            lines.extend(eb_lines)
            if rising_line:
                lines.append(rising_line)

    if event.get("event_type") == "alpha_points":
        rules_block = t(norm, "alpha_points_join_guide_rules")
        # Keep total Join Guide concise (under 1,800 chars even with Gemini text)
        # Always trim RAW unescaped text before escaping so HTML tags/entities are NEVER sliced!
        if sum(len(x) for x in lines) + len(rules_block) <= 1650:
            lines.append("")
            lines.append(rules_block)
        else:
            raw_source = guide_text if guide_text else str(detail.get("how_to_join") or "").strip()
            body_idx = 2 if len(lines) > 2 else len(lines) - 1
            other_len = sum(len(x) for idx_i, x in enumerate(lines) if idx_i != body_idx)
            max_body = max(160, 1550 - other_len - len(rules_block))
            if raw_source and len(raw_source) > max_body:
                lines[body_idx] = escape(raw_source[: max_body - 3].rstrip() + "...")
            lines.append("")
            lines.append(rules_block)

    if event.get("event_type") == "defi":
        np = escape(t(norm, "not_published"))
        raw_sessions = extra.get("sessions")
        sess_list = [s for s in raw_sessions if isinstance(s, dict)] if isinstance(raw_sessions, list) else []
        lock_vals = [str(s.get("lock_period") or "").strip() for s in sess_list if str(s.get("lock_period") or "").strip()]
        receipt_vals = [str(s.get("receipt_token_symbol") or "").strip() for s in sess_list if str(s.get("receipt_token_symbol") or "").strip()]
        min_vals = [str(s.get("min_deposit") or "").strip() for s in sess_list if str(s.get("min_deposit") or "").strip()]
        redemp_vals = [str(s.get("redemption_rules") or "").strip() for s in sess_list if str(s.get("redemption_rules") or "").strip()]

        lock_disp = escape(str(extra.get("lock_period") or "").strip() or (", ".join(dict.fromkeys(lock_vals)))) if (str(extra.get("lock_period") or "").strip() or lock_vals) else np
        receipt_disp = escape(str(extra.get("receipt_token_symbol") or "").strip() or (", ".join(dict.fromkeys(receipt_vals)))) if (str(extra.get("receipt_token_symbol") or "").strip() or receipt_vals) else np
        min_disp = escape(str(extra.get("min_deposit") or "").strip() or (", ".join(dict.fromkeys(min_vals)))) if (str(extra.get("min_deposit") or "").strip() or min_vals) else np
        elig_raw = str(extra.get("eligibility") or "").strip()
        elig_disp = escape(elig_raw) if elig_raw else np
        redemp_disp = escape(str(extra.get("redemption_rules") or "").strip() or ("; ".join(dict.fromkeys(redemp_vals)))) if (str(extra.get("redemption_rules") or "").strip() or redemp_vals) else np

        lines.append("")
        if norm == "bn":
            lines.append("📋 <b>মূল শর্ত ও বিবরণ:</b>")
            lines.append(f"• 🔒 লক সময়কাল: {lock_disp}")
            lines.append(f"• 🧾 রিসিট টোকেন: {receipt_disp}")
            lines.append(f"• 🪙 সর্বনিম্ন ডিপোজিট: {min_disp}")
            lines.append(f"• ✅ যোগ্যতা: {elig_disp}")
            lines.append(f"• ⏳ রিডেম্পশন সতর্কতা: {redemp_disp}")
        else:
            lines.append("📋 <b>Key Rules &amp; Details:</b>")
            lines.append(f"• 🔒 Lock period: {lock_disp}")
            lines.append(f"• 🧾 Receipt token: {receipt_disp}")
            lines.append(f"• 🪙 Minimum deposit: {min_disp}")
            lines.append(f"• ✅ Eligibility: {elig_disp}")
            lines.append(f"• ⏳ Redemption warning: {redemp_disp}")
        if sess_list:
            for idx_s, s_it in enumerate(sess_list[:8], start=1):
                s_nm = escape(_clean_session_short_name(s_it, idx_s))
                s_min = escape(str(s_it.get("min_deposit") or "").strip()) or np
                s_lock = escape(str(s_it.get("lock_period") or "").strip()) or np
                s_rcpt = escape(str(s_it.get("receipt_token_symbol") or "").strip()) or np
                if norm == "bn":
                    lines.append(f"  {_session_keycap(idx_s)} <b>{s_nm}</b> — কমপক্ষে {s_min} · লক: {s_lock} · রিসিট: {s_rcpt}")
                else:
                    lines.append(f"  {_session_keycap(idx_s)} <b>{s_nm}</b> — Min {s_min} · Lock: {s_lock} · Receipt: {s_rcpt}")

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
    now_utc: datetime | None = None,
    show_price_unavailable: bool = False,
) -> str:
    """Dispatch to the exact event-type template (§4)."""
    norm = normalize_lang(lang)
    etype = event.get("event_type")
    if etype == "spot_tournament":
        text = render_spot_tournament(
            event,
            detail,
            snapshot,
            norm,
            price_quote=price_quote,
            now_utc=now_utc,
            show_price_unavailable=show_price_unavailable,
        )
    elif etype == "alpha_trading":
        text = render_alpha_trading(
            event,
            detail,
            snapshot,
            norm,
            price_quote=price_quote,
            now_utc=now_utc,
            show_price_unavailable=show_price_unavailable,
        )
    elif etype == "alpha_points":
        text = render_alpha_points(
            event,
            detail,
            norm,
            price_quote=price_quote,
            now_utc=now_utc,
            show_price_unavailable=show_price_unavailable,
        )
    elif etype == "defi":
        text = render_defi_event(
            event,
            detail,
            vault,
            onchain_stats,
            norm,
            price_quote=price_quote,
            now_utc=now_utc,
            show_price_unavailable=show_price_unavailable,
        )
    elif etype == "booster":
        text = render_booster_campaign(
            event,
            detail,
            norm,
            price_quote=price_quote,
            now_utc=now_utc,
            show_price_unavailable=show_price_unavailable,
        )
    elif etype == "pre_tge":
        text = render_pre_tge_event(
            event,
            detail,
            norm,
            price_quote=price_quote,
            now_utc=now_utc,
            show_price_unavailable=show_price_unavailable,
        )
    else:
        text = render_spot_tournament(
            event,
            detail,
            snapshot,
            norm,
            price_quote=price_quote,
            now_utc=now_utc,
            show_price_unavailable=show_price_unavailable,
        )

    if len(text) > TELEGRAM_MAX_LEN:
        # Preserve tail (official link) while closing any open HTML tags safely
        suffix = f"\n...\n{format_official_hyperlink(event.get('official_url'), norm, with_icon=True)}"
        limit = TELEGRAM_MAX_LEN - len(suffix) - 36
        cut = text[:limit]
        if "\n" in cut:
            cut = cut.rsplit("\n", 1)[0]
        last_lt = cut.rfind("<")
        last_gt = cut.rfind(">")
        if last_lt > last_gt:
            cut = cut[:last_lt]
        cut = re.sub(r"&[A-Za-z0-9#]{0,10}$", "", cut)
        tag_stack: list[str] = []
        for m_tag in re.finditer(r"<(/?)(b|i|u|s|code|pre|a)\b[^>]*>", cut, re.IGNORECASE):
            if m_tag.group(1) != "/":
                tag_stack.append(m_tag.group(2).lower())
            elif tag_stack and m_tag.group(2).lower() in tag_stack:
                while tag_stack:
                    if tag_stack.pop() == m_tag.group(2).lower():
                        break
        if tag_stack:
            cut += "".join(f"</{tg}>" for tg in reversed(tag_stack))
        text = cut + suffix
    return text
