"""Accuracy engine: validation (§0.4, §12), core-field hashing (§0.5), locking (§0.3), publish."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.config import EVENT_RETENTION_DAYS
from bot.security import is_safe_official_binance_url

logger = logging.getLogger(__name__)

PLACEHOLDER_RE = re.compile(r"\b(TBD|TBA|TODO|PLACEHOLDER|XXX)\b", re.IGNORECASE)
MONEY_RE = re.compile(
    r"^\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*([A-Za-z][A-Za-z0-9._-]{0,19})\b"
)
AMOUNT_TOKEN_IN_TEXT_RE = re.compile(
    r"\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s+([A-Za-z][A-Za-z0-9._-]{0,19})\b"
)

EVENT_TYPE_TO_SUBCATEGORY_KEY = {
    "spot_tournament": "spot_trading_tournament",
    "defi": "defi_event",
    "booster": "booster_campaign",
    "pre_tge": "pre_tge",
    "alpha_points": "alpha_points_events",
    "alpha_trading": "alpha_trading_competition",
}

# Owner-locked Pending Review sector layout (Internal, Alpha, Web3 > DeFi/Booster/Pre-TGE/Unclassified)
REVIEW_SECTOR_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("internal", "🏦", "Internal", "Internal"),
    ("alpha", "⭐", "Alpha", "Alpha"),
    ("web3_defi", "🌐", "Web3 > DeFi", "Web3 > DeFi"),
    ("web3_booster", "🚀", "Web3 > Booster", "Web3 > Booster"),
    ("web3_pre_tge", "🌱", "Web3 > Pre-TGE", "Web3 > Pre-TGE"),
    ("web3_unclassified", "❓", "Web3 > Unclassified", "Web3 > Unclassified"),
)


def classify_review_sector(
    event: dict[str, Any],
    *,
    category_key: str | None = None,
    subcategory_key: str | None = None,
    detail: dict[str, Any] | None = None,
) -> str:
    """Classify a pending-review event into its exact review sector.

    Web3 events with unknown/unclassified subtype NEVER drop and NEVER guess into DeFi/Booster/Pre-TGE:
    they route strictly to 'web3_unclassified' until classified by an admin.
    """
    extra = (detail.get("extra_json") or {}) if isinstance(detail, dict) else {}
    if not extra and isinstance(event.get("extra_json"), dict):
        extra = event["extra_json"]

    cat = str(category_key or event.get("category_key") or "").strip().lower()
    sub = str(subcategory_key or event.get("subcategory_key") or "").strip().lower()
    etype = str(event.get("event_type") or "").strip().lower()
    src = str(event.get("source") or "").strip().lower()

    if bool(extra.get("web3_subtype_unknown")) or bool(event.get("web3_subtype_unknown")):
        return "web3_unclassified"

    if cat == "binance_internal" or etype == "spot_tournament" or sub == "spot_trading_tournament":
        return "internal"
    if (
        cat == "binance_alpha"
        or etype in ("alpha_trading", "alpha_points")
        or sub in ("alpha_trading_competition", "alpha_points_events")
    ):
        return "alpha"
    if (
        cat == "binance_web3"
        or etype in ("defi", "booster", "pre_tge", "web3_unclassified", "web3_unknown")
        or sub in ("defi_event", "defi_events", "booster_campaign", "pre_tge")
        or "web3" in src
    ):
        if etype == "defi":
            return "web3_defi"
        if etype == "booster":
            return "web3_booster"
        if etype == "pre_tge":
            return "web3_pre_tge"
        return "web3_unclassified"
    return "web3_unclassified" if not etype else "internal"


def review_sector_display(sector_key: str, lang: str = "en") -> tuple[str, str]:
    """Return (icon, sector_name) for a Pending Review sector key (also maps legacy category keys)."""
    legacy_map = {
        "binance_internal": ("🏦", "Internal"),
        "binance_alpha": ("⭐", "Alpha"),
        "binance_web3": ("🌐", "Web3"),
    }
    for key, icon, name_en, name_bn in REVIEW_SECTOR_SPECS:
        if key == sector_key:
            return icon, (name_bn if lang == "bn" else name_en)
    if sector_key in legacy_map:
        return legacy_map[sector_key]
    return "📂", sector_key

LEGACY_REVIEW_REASON_EN = "flagged before reason tracking — check details"
LEGACY_REVIEW_REASON_BN = "কারণ ট্র্যাকিংয়ের আগে ফ্ল্যাগ করা হয়েছে — বিস্তারিত যাচাই করুন"


def format_review_reason(raw_reason: str | None, lang: str = "en") -> str:
    """Return human-readable review_reason, using BN/EN backfill text when empty or legacy."""
    cleaned = str(raw_reason or "").strip()
    if not cleaned or cleaned.lower() == LEGACY_REVIEW_REASON_EN.lower():
        return LEGACY_REVIEW_REASON_BN if str(lang).lower() == "bn" else LEGACY_REVIEW_REASON_EN
    return cleaned


def is_official_binance_url(url: str | None) -> bool:
    """Only https:// official Binance domains (binance.com, web3.binance.com, *.binance.com)."""
    return is_safe_official_binance_url(url)


def parse_money_amount_and_token(text: str | None) -> tuple[Decimal | None, str | None]:
    """Parse '400 BNB' or '1,000,000 STRN' or '$50,000 BNB' -> (Decimal, token)."""
    if not text:
        return None, None
    cleaned = text.strip()
    m = MONEY_RE.match(cleaned)
    if not m:
        m = AMOUNT_TOKEN_IN_TEXT_RE.search(cleaned)
    if not m:
        return None, None
    try:
        amount = Decimal(m.group(1).replace(",", ""))
    except InvalidOperation:
        return None, None
    token = m.group(2).strip().upper()
    return amount, token


import weakref

_SHARED_EVENT_DETAIL_LOCKS: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()


def get_shared_event_detail_lock(event_id: str) -> asyncio.Lock:
    """Shared per-event asyncio.Lock used by EventService, EventTranslationService, and EventExplanationService.

    Prevents concurrent lost-update races when updating `event_details(en/bn)` rows,
    and automatically reclaims unused locks via WeakValueDictionary.
    """
    key = str(event_id)
    lock = _SHARED_EVENT_DETAIL_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _SHARED_EVENT_DETAIL_LOCKS[key] = lock
    return lock


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_event_already_ended(
    end_at: datetime | None,
    *,
    now_utc: datetime | None = None,
) -> bool:
    """Return True iff end_at is present and already at or before now_utc.

    Used to ensure the bot NEVER adds an already-ended event as new (no card, no needs_review, no notify).
    """
    e_utc = _ensure_utc(end_at)
    if e_utc is None:
        return False
    now_dt = _ensure_utc(now_utc) or datetime.now(timezone.utc)
    return e_utc <= now_dt


def is_past_retention_window(
    end_at: datetime | None,
    *,
    now_utc: datetime | None = None,
    retention_days: int = EVENT_RETENTION_DAYS,
) -> bool:
    """Return True iff end_at is at least retention_days (default 20) in the past.

    Running/upcoming events (end_at > now_utc) and events without end_at ALWAYS return False.
    """
    e_utc = _ensure_utc(end_at)
    if e_utc is None:
        return False
    now_dt = _ensure_utc(now_utc) or datetime.now(timezone.utc)
    cutoff = now_dt - timedelta(days=max(1, int(retention_days)))
    return e_utc <= cutoff


def compute_status_from_dates(
    start_at: datetime, end_at: datetime, now_utc: datetime | None = None
) -> str:
    now_dt = _ensure_utc(now_utc) or datetime.now(timezone.utc)
    s_dt = _ensure_utc(start_at)
    e_dt = _ensure_utc(end_at)
    assert s_dt is not None and e_dt is not None
    if now_dt < s_dt:
        return "upcoming"
    if now_dt < e_dt:
        return "running"
    return "ended"


def compute_core_hash(
    title_en: str,
    start_at: datetime | None,
    end_at: datetime | None,
    prize_pool_text: str,
    pairs_or_token: Any,
) -> str:
    """SHA256 of canonical core fields (§0.5)."""
    s_str = (
        (start_at.astimezone(timezone.utc) if start_at.tzinfo else start_at.replace(tzinfo=timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if start_at is not None
        else "missing"
    )
    e_str = (
        (end_at.astimezone(timezone.utc) if end_at.tzinfo else end_at.replace(tzinfo=timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if end_at is not None
        else "missing"
    )
    if isinstance(pairs_or_token, list):
        norm_pt = sorted(str(x).strip().upper() for x in pairs_or_token)
    else:
        norm_pt = str(pairs_or_token or "").strip().upper()
    payload = {
        "title_en": title_en.strip(),
        "start_at": s_str,
        "end_at": e_str,
        "prize_pool_text": prize_pool_text.strip(),
        "pairs_or_token": norm_pt,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def sum_rank_table_rewards(
    rank_table: list[dict[str, Any]],
    expected_token: str | None = None,
    sprint_rounds: list[dict[str, Any]] | None = None,
) -> tuple[Decimal, list[str]]:
    """Sum numeric rewards across rank table rows + optional sprint rounds (§0.4).

    Returns (total_sum, list_of_errors).
    """
    total = Decimal("0")
    errors: list[str] = []
    exp_tok = expected_token.upper() if expected_token else None

    for idx, row in enumerate(rank_table, start=1):
        row_amount: Decimal | None = None
        row_token: str | None = None
        if row.get("amount") is not None:
            try:
                row_amount = Decimal(str(row["amount"]))
            except InvalidOperation:
                errors.append(f"Rank row {idx} has invalid numeric amount")
                continue
            row_token = (row.get("token") or exp_tok or "").upper() or None
        else:
            row_amount, row_token = parse_money_amount_and_token(str(row.get("reward", "")))
        if row_amount is None or not row_amount.is_finite() or row_amount < 0:
            errors.append(f"Rank row {idx} ('{row.get('rank_range', '')}') is missing a valid non-negative numeric reward")
            continue
        if exp_tok and row_token and row_token != exp_tok:
            errors.append(
                f"Rank row {idx} uses token '{row_token}' instead of prize token '{exp_tok}'"
            )
            continue
        total += row_amount

    for idx, sr in enumerate(sprint_rounds or [], start=1):
        sr_amount: Decimal | None = None
        sr_token: str | None = None
        if sr.get("amount") is not None:
            try:
                sr_amount = Decimal(str(sr["amount"]))
            except InvalidOperation:
                errors.append(f"Sprint round {idx} has invalid amount")
                continue
            sr_token = (sr.get("token") or exp_tok or "").upper() or None
        else:
            sr_amount, sr_token = parse_money_amount_and_token(str(sr.get("reward", "")))
        if sr_amount is not None:
            if not sr_amount.is_finite() or sr_amount < 0:
                errors.append(f"Sprint round {idx} has negative/invalid amount")
                continue
            if exp_tok and sr_token and sr_token != exp_tok:
                errors.append(
                    f"Sprint round {idx} uses token '{sr_token}' instead of '{exp_tok}'"
                )
                continue
            total += sr_amount

    return total, errors


def calculate_equal_tier_payout(
    pool_amount: Decimal | str, participants_in_tier: int
) -> Decimal:
    """Compute exact per-winner payout for an equal-split tier (§4A, §4B)."""
    if participants_in_tier <= 0:
        raise ValueError("participants_in_tier must be positive")
    pool = pool_amount if isinstance(pool_amount, Decimal) else Decimal(str(pool_amount))
    if pool < 0:
        raise ValueError("pool_amount cannot be negative")
    return pool / Decimal(participants_in_tier)


def calculate_proportional_payout(
    user_volume: Decimal | str,
    total_eligible_volume: Decimal | str,
    pool_amount: Decimal | str,
    cap_per_user: Decimal | str | None = None,
) -> Decimal:
    """Compute exact proportional pool share with optional per-user cap (§4A).

    Formula: min((user_volume / total_eligible_volume) * pool_amount, cap_per_user)
    """
    u_vol = user_volume if isinstance(user_volume, Decimal) else Decimal(str(user_volume))
    t_vol = (
        total_eligible_volume
        if isinstance(total_eligible_volume, Decimal)
        else Decimal(str(total_eligible_volume))
    )
    pool = pool_amount if isinstance(pool_amount, Decimal) else Decimal(str(pool_amount))
    if u_vol <= 0 or t_vol <= 0 or pool <= 0:
        return Decimal("0")
    share = (u_vol / t_vol) * pool
    if cap_per_user is not None:
        cap = cap_per_user if isinstance(cap_per_user, Decimal) else Decimal(str(cap_per_user))
        if cap < 0:
            return Decimal("0")
        if share > cap:
            return cap
    return share


def calculate_alpha_effective_volume(
    daily_volumes: list[tuple[Decimal | str, Decimal | str]],
    *,
    rising_trader_boost: Decimal | str = Decimal("0"),
    rising_trader_cap: Decimal | str = Decimal("0"),
) -> Decimal:
    """Compute Alpha Trading Competition total Effective Trading Volume (§4B).

    Matches official Binance STRN formula:
      Daily Effective Volume = Actual * EarlyBirdMultiplier
                               + min(Actual, RemainingRisingCap) * RisingTraderBoost
    """
    boost = (
        rising_trader_boost
        if isinstance(rising_trader_boost, Decimal)
        else Decimal(str(rising_trader_boost))
    )
    remaining_cap = (
        rising_trader_cap
        if isinstance(rising_trader_cap, Decimal)
        else Decimal(str(rising_trader_cap))
    )
    total = Decimal("0")
    for raw_vol, raw_mult in daily_volumes:
        vol = raw_vol if isinstance(raw_vol, Decimal) else Decimal(str(raw_vol))
        mult = raw_mult if isinstance(raw_mult, Decimal) else Decimal(str(raw_mult))
        if vol <= 0:
            continue
        day_eff = vol * mult
        if boost > 0 and remaining_cap > 0:
            boosted_vol = min(vol, remaining_cap)
            day_eff += boosted_vol * boost
            remaining_cap -= boosted_vol
        total += day_eff
    return total


@dataclass
class EventCandidate:
    """Normalized event payload produced by any checker or manual wizard."""

    source: str
    source_event_id: str
    event_type: str
    start_at: datetime | None
    end_at: datetime | None
    prize_pool_text: str
    official_url: str
    detail_en: dict[str, Any]
    detail_bn: dict[str, Any] | None = None
    prize_pool_amount: Decimal | None = None
    prize_token: str | None = None
    is_manual: bool = False
    leaderboard_url: str | None = None
    defi_vault: dict[str, Any] | None = None


@dataclass
class ValidationResult:
    ok: bool
    errors: list[str] = field(default_factory=list)


def validate_event_candidate(
    candidate: EventCandidate,
    now_utc: datetime | None = None,
    allow_ended: bool = False,
) -> ValidationResult:
    """Pre-publish checklist (§0.4, §12). Must pass ALL checks before publishing."""
    errors: list[str] = []

    # 1. Official Binance link
    if not is_official_binance_url(candidate.official_url):
        errors.append(
            "Official Binance link must start with https://www.binance.com/ or https://web3.binance.com/"
        )

    # 2. Bilingual titles
    title_en = (candidate.detail_en.get("title") or "").strip()
    if not title_en:
        errors.append("English title is required")
    detail_bn = candidate.detail_bn or {}
    title_bn = (detail_bn.get("title") or "").strip()
    if not title_bn:
        errors.append("Bengali title is required (or English title marked translation pending)")

    # 3. Dates: start < end, UTC valid
    extra_en_pre = candidate.detail_en.get("extra_json") or {}
    if candidate.start_at is None or candidate.end_at is None or extra_en_pre.get("dates_missing"):
        errors.append("Start and end timestamps are required (dates not found in announcement)")
    else:
        s_utc = (
            candidate.start_at.astimezone(timezone.utc)
            if candidate.start_at.tzinfo
            else candidate.start_at.replace(tzinfo=timezone.utc)
        )
        e_utc = (
            candidate.end_at.astimezone(timezone.utc)
            if candidate.end_at.tzinfo
            else candidate.end_at.replace(tzinfo=timezone.utc)
        )
        if s_utc >= e_utc:
            errors.append("Start date/time must be strictly before End date/time")
        now_dt = now_utc or datetime.now(timezone.utc)
        if not allow_ended and e_utc <= now_dt:
            errors.append("Event end date/time is already in the past")

    # 4. Prize pool amount + token symbol (§0.4)
    pool_text = (candidate.prize_pool_text or "").strip()
    if not pool_text:
        errors.append("Prize pool text is required")
    parsed_amt, parsed_tok = parse_money_amount_and_token(pool_text)
    amt = candidate.prize_pool_amount if candidate.prize_pool_amount is not None else parsed_amt
    tok = (candidate.prize_token or parsed_tok or "").strip().upper() or None
    if amt is None or amt <= 0:
        errors.append("Prize pool must include a positive numeric amount")
    if not tok:
        errors.append("Prize pool must include a token symbol (e.g. '400 BNB')")
    elif parsed_tok and parsed_tok != tok:
        errors.append(
            f"Prize pool token mismatch: text has '{parsed_tok}' vs prize_token '{tok}'"
        )

    # 5. Placeholder / TBD check (§12)
    extra_en = candidate.detail_en.get("extra_json") or {}
    check_texts = [title_en, title_bn, pool_text, candidate.detail_en.get("how_to_join") or ""]
    for txt in check_texts:
        if txt and PLACEHOLDER_RE.search(txt):
            errors.append(f"Placeholder / TBD text detected in '{txt[:40]}'")

    # 6. Type-specific required fields & rank-table reconciliation (§0.4, §12)
    etype = candidate.event_type
    if etype == "spot_tournament":
        pairs = extra_en.get("pairs")
        if not pairs or (isinstance(pairs, list) and len(pairs) == 0):
            errors.append("Spot tournament requires eligible trading pairs")
        if not extra_en.get("min_volume"):
            errors.append("Spot tournament requires minimum volume")
        rank_table = candidate.detail_en.get("rank_table_json") or []
        is_team = extra_en.get("variant") == "team"
        if not is_team:
            if not rank_table:
                errors.append("Spot tournament requires a rank table")
            elif amt is not None:
                sprint_rounds = extra_en.get("sprint_rounds") or []
                total_sum, sum_errors = sum_rank_table_rewards(
                    rank_table, expected_token=tok, sprint_rounds=sprint_rounds
                )
                errors.extend(sum_errors)
                if not sum_errors and abs(total_sum - amt) > Decimal("0.01"):
                    errors.append(
                        f"Rank table sum ({total_sum} {tok or ''}) does not reconcile "
                        f"with stated prize pool ({amt} {tok or ''})"
                    )
    elif etype == "alpha_trading":
        if not extra_en.get("rounds") and not extra_en.get("rounds_schedule"):
            errors.append("Alpha Trading requires rounds information")
        if not extra_en.get("pool_per_round"):
            errors.append("Alpha Trading requires pool_per_round")
        if extra_en.get("per_winner_mismatch"):
            errors.append("Alpha Trading stated per_winner does not match pool / top_n arithmetic")
        elif not extra_en.get("per_winner"):
            errors.append("Alpha Trading requires per_winner reward")
        unparsed_rules = extra_en.get("unparsed_rules")
        if (
            not candidate.is_manual
            and isinstance(unparsed_rules, list)
            and set(unparsed_rules) >= {"join_first", "alpha_wallet_only", "purchases_only"}
        ):
            errors.append(
                "Alpha Trading announcement did not confirm standard participation rules "
                "(join-first, Alpha/Wallet, purchases-only)"
            )
        if extra_en.get("early_bird_unparsable"):
            errors.append(
                "Alpha Trading Early Bird multiplier schedule could not be parsed cleanly — verify raw text"
            )
    elif etype == "alpha_points":
        if extra_en.get("threshold") is None or str(extra_en.get("threshold")).strip() == "":
            errors.append("Alpha Points event requires threshold")
        if extra_en.get("cost_points") is None or str(extra_en.get("cost_points")).strip() == "":
            errors.append("Alpha Points event requires cost in points")
    elif etype == "defi":
        from bot.checkers.announcements import _is_garbage_redemption_or_lock

        if extra_en.get("fallback_conflict"):
            conflict_detail = str(extra_en.get("fallback_conflict_reason") or "data mismatch")
            errors.append(
                f"Conflict between live announcement and curated fallback ({conflict_detail}) — manual review required"
            )
        has_ts_err = any("start and end timestamps" in e.lower() for e in errors)
        if extra_en.get("dates_missing"):
            if not has_ts_err:
                errors.append("Start and end timestamps are required")
        elif (
            not candidate.is_manual
            and candidate.start_at is not None
            and candidate.end_at is not None
        ):
            s_d = _ensure_utc(candidate.start_at)
            e_d = _ensure_utc(candidate.end_at)
            if s_d is not None and e_d is not None and e_d > s_d:
                dur_s = (e_d - s_d).total_seconds()
                if dur_s < 12 * 3600 or (86100 <= dur_s <= 86700) or dur_s > 730 * 86400:
                    errors.append(
                        "Implausible DeFi campaign duration — verify start/end dates"
                    )
        raw_sessions = extra_en.get("sessions") if isinstance(extra_en.get("sessions"), list) else []
        sessions = [s for s in raw_sessions if isinstance(s, dict)]
        if len(sessions) >= 2:
            # Multi-session DeFi: passes publish when EVERY session has deposit_token + min_deposit
            # (does NOT require a global deposit_token, min_deposit, or global lock_period).
            missing_tok = [
                str(s.get("name") or f"Session {i}")
                for i, s in enumerate(sessions, start=1)
                if not str(s.get("deposit_token") or "").strip()
            ]
            missing_min = [
                str(s.get("name") or f"Session {i}")
                for i, s in enumerate(sessions, start=1)
                if not str(s.get("min_deposit") or "").strip()
            ]
            if missing_tok:
                errors.append(
                    f"DeFi multi-session requires deposit_token in every session (missing: {', '.join(missing_tok)})"
                )
            if missing_min:
                errors.append(
                    f"DeFi multi-session requires min_deposit in every session (missing: {', '.join(missing_min)})"
                )
        else:
            valid_sessions = [
                s
                for s in sessions
                if (s.get("min_deposit") or s.get("reward_pool"))
            ]
            has_dep_tok = bool(
                str(extra_en.get("deposit_token") or "").strip()
                or any(str(s.get("deposit_token") or "").strip() for s in valid_sessions)
            )
            has_min_dep = bool(
                str(extra_en.get("min_deposit") or "").strip()
                or any(str(s.get("min_deposit") or "").strip() for s in valid_sessions)
            )
            if not has_dep_tok:
                errors.append("DeFi event requires deposit_token")
            if not has_min_dep:
                errors.append("DeFi event requires min_deposit")
            raw_lock = str(extra_en.get("lock_period") or "").strip()
            raw_red = str(extra_en.get("redemption_rules") or "").strip()
            has_real_lock_or_red = bool(
                (raw_lock and not _is_garbage_redemption_or_lock(raw_lock))
                or (raw_red and not _is_garbage_redemption_or_lock(raw_red))
            )
            if not has_real_lock_or_red and not valid_sessions:
                errors.append("DeFi event requires lock/redemption period")
    elif etype == "booster":
        if bool(extra_en.get("dates_missing")) and not any(
            "start and end timestamps" in e.lower() for e in errors
        ):
            errors.append("Booster campaign requires verified start and end timestamps")
        prize_clean = str(candidate.prize_pool_text or "").strip().lower()
        if not prize_clean or prize_clean in ("not published", "প্রকাশিত হয়নি"):
            errors.append("Booster campaign requires a reward pool")
        quests = extra_en.get("quests") or []
        sectors = extra_en.get("booster_sectors") or []
        has_sector_tasks = isinstance(sectors, list) and any(
            isinstance(s, dict) and bool(s.get("tasks")) for s in sectors
        )
        if not ((isinstance(quests, list) and len(quests) >= 1) or has_sector_tasks):
            errors.append("Booster campaign requires at least 1 quest/task")
    elif etype == "pre_tge":
        if bool(extra_en.get("dates_missing")) and not any(
            "start and end timestamps" in e.lower() for e in errors
        ):
            errors.append("Pre-TGE event requires verified commit start and end timestamps")
        prize_clean = str(candidate.prize_pool_text or "").strip().lower()
        has_raise = bool(str(extra_en.get("total_raise_text") or extra_en.get("total_raise_usd") or "").strip())
        has_tokens = bool(str(extra_en.get("total_tokens_text") or "").strip()) or (
            bool(prize_clean) and prize_clean not in ("not published", "প্রকাশিত হয়নি")
        )
        if not has_tokens and not has_raise and not extra_en.get("token"):
            errors.append("Pre-TGE event requires token or allocation details")
    else:
        errors.append(f"Unsupported event_type: {etype}")

    deduped_errors = list(dict.fromkeys(errors))
    return ValidationResult(ok=len(deduped_errors) == 0, errors=deduped_errors)


class EventService:
    """Orchestrates event deduplication, validation, field-locking, cache invalidation, and publish."""

    def __init__(
        self,
        db: Any,
        notifier: Any | None = None,
        cache: Any | None = None,
        error_log: Any | None = None,
        explanation_service: Any | None = None,
        translation_service: Any | None = None,
    ) -> None:
        self.db = db
        self.notifier = notifier
        self.cache = cache
        self.error_log = error_log
        self.explanation_service = explanation_service
        self.translation_service = translation_service
        self._ingest_locks: dict[str, asyncio.Lock] = {}

    def _get_ingest_lock(self, key: str) -> asyncio.Lock:
        lock = self._ingest_locks.get(key)
        if lock is None:
            if len(self._ingest_locks) >= 512:
                unlocked = [k for k, lk in self._ingest_locks.items() if not lk.locked()]
                for k in unlocked[: max(1, len(unlocked) // 2)]:
                    self._ingest_locks.pop(k, None)
            lock = asyncio.Lock()
            self._ingest_locks[key] = lock
        return lock

    def _invalidate_event_cache(
        self, event_id: str, subcategory_id: int | None = None
    ) -> None:
        if self.cache is not None:
            self.cache.invalidate_event(str(event_id), subcategory_id)
        try:
            from bot.services.advisor_analytics import invalidate_advisor_snapshot_cache

            invalidate_advisor_snapshot_cache()
        except Exception:  # noqa: BLE001
            pass

    def _prepare_bn_detail(self, candidate: EventCandidate) -> tuple[dict[str, Any], bool]:
        """Never machine-translate facts (§12): if BN missing, copy EN & mark translation_pending.

        Returns (detail_bn, is_fallback).
        """
        if candidate.detail_bn and (candidate.detail_bn.get("title") or "").strip():
            return candidate.detail_bn, False
        en = candidate.detail_en or {}
        en_title = str(en.get("title") or "").strip()
        extra = dict(en.get("extra_json") or {})
        extra["bn_translation_pending"] = True
        return (
            {
                "title": en_title,
                "short_title": str(en.get("short_title") or en_title[:28]).strip(),
                "how_to_join": en.get("how_to_join") or "",
                "reward_text": en.get("reward_text") or "",
                "rank_table_json": list(en.get("rank_table_json") or []),
                "extra_json": extra,
            },
            True,
        )

    def _is_locked(self, locked_fields: list[str], key: str, lang: str | None = None) -> bool:
        if key in locked_fields:
            return True
        if lang and f"{lang}.{key}" in locked_fields:
            return True
        return False

    async def ingest_candidate(
        self,
        candidate: EventCandidate,
        now_utc: datetime | None = None,
        allow_ended: bool = False,
        notify: bool = True,
    ) -> tuple[dict[str, Any] | None, str]:
        """Process a parsed event candidate through the full accuracy pipeline (§5.3).

        Returns (event_row, action) where action is one of:
        'created', 'updated', 'unchanged', 'needs_review', 'rejected_keep_old'.
        """
        src_key = f"src:{candidate.source}:{candidate.source_event_id}"
        norm_url = (candidate.official_url or "").strip().rstrip("/").lower()
        url_key = f"url:{norm_url}" if norm_url else None
        # Acquire canonical lock(s) in sorted order to prevent cross-source duplicate inserts without deadlocks
        keys = sorted({k for k in (src_key, url_key) if k})
        if len(keys) == 1:
            async with self._get_ingest_lock(keys[0]):
                return await self._ingest_candidate_locked(
                    candidate, now_utc=now_utc, allow_ended=allow_ended, notify=notify
                )
        async with self._get_ingest_lock(keys[0]):
            async with self._get_ingest_lock(keys[1]):
                return await self._ingest_candidate_locked(
                    candidate, now_utc=now_utc, allow_ended=allow_ended, notify=notify
                )

    async def _ingest_candidate_locked(
        self,
        candidate: EventCandidate,
        now_utc: datetime | None = None,
        allow_ended: bool = False,
        notify: bool = True,
    ) -> tuple[dict[str, Any] | None, str]:
        detail_bn, bn_is_fallback = self._prepare_bn_detail(candidate)
        candidate_with_bn = EventCandidate(
            source=candidate.source,
            source_event_id=candidate.source_event_id,
            event_type=candidate.event_type,
            start_at=candidate.start_at,
            end_at=candidate.end_at,
            prize_pool_text=candidate.prize_pool_text,
            prize_pool_amount=candidate.prize_pool_amount,
            prize_token=candidate.prize_token,
            official_url=candidate.official_url,
            detail_en=candidate.detail_en,
            detail_bn=detail_bn,
            is_manual=candidate.is_manual,
            leaderboard_url=candidate.leaderboard_url,
            defi_vault=candidate.defi_vault,
        )

        # Infer amount + token if not explicitly populated
        parsed_amt, parsed_tok = parse_money_amount_and_token(candidate_with_bn.prize_pool_text)
        if candidate_with_bn.prize_pool_amount is None:
            candidate_with_bn.prize_pool_amount = parsed_amt
        if not candidate_with_bn.prize_token:
            candidate_with_bn.prize_token = parsed_tok

        validation = validate_event_candidate(
            candidate_with_bn, now_utc=now_utc, allow_ended=allow_ended
        )

        subcat_key = EVENT_TYPE_TO_SUBCATEGORY_KEY.get(candidate_with_bn.event_type)
        subcat = await self.db.get_subcategory_by_key(subcat_key) if subcat_key else None
        if not subcat:
            logger.error("Unknown subcategory for event_type=%s", candidate_with_bn.event_type)
            return None, "rejected_keep_old"

        extra_en = candidate_with_bn.detail_en.get("extra_json") or {}
        pairs_or_token = (
            extra_en.get("pairs")
            or extra_en.get("token")
            or extra_en.get("deposit_token")
            or candidate_with_bn.prize_token
            or ""
        )
        core_hash = compute_core_hash(
            candidate_with_bn.detail_en.get("title") or "",
            candidate_with_bn.start_at,
            candidate_with_bn.end_at,
            candidate_with_bn.prize_pool_text,
            pairs_or_token,
        )

        # Anti-resurrection & 20-day retention gate for auto-checkers (never re-add deleted/expired events)
        if not candidate_with_bn.is_manual:
            if hasattr(self.db, "is_event_tombstoned") and await self.db.is_event_tombstoned(
                candidate_with_bn.source,
                candidate_with_bn.source_event_id,
                official_url=candidate_with_bn.official_url,
            ):
                logger.info(
                    "Skipping tombstoned retention-deleted event source=%s id=%s",
                    candidate_with_bn.source,
                    candidate_with_bn.source_event_id,
                )
                return None, "skipped_tombstoned"
            if not allow_ended and is_past_retention_window(
                candidate_with_bn.end_at, now_utc=now_utc
            ):
                logger.info(
                    "Skipping event ended >=%dd ago (source=%s id=%s end_at=%s)",
                    EVENT_RETENTION_DAYS,
                    candidate_with_bn.source,
                    candidate_with_bn.source_event_id,
                    candidate_with_bn.end_at,
                )
                return None, "skipped_expired_retention"

        existing = await self.db.get_event_by_source(
            candidate_with_bn.source, candidate_with_bn.source_event_id
        )
        if existing is None and hasattr(self.db, "get_event_by_official_url"):
            url_match = await self.db.get_event_by_official_url(
                candidate_with_bn.official_url
            )
            # Never merge separate Booster & Pre-TGE events split from the same Binance announcement URL!
            if url_match is not None and not (
                {str(url_match.get("event_type") or ""), str(candidate_with_bn.event_type or "")}
                == {"booster", "pre_tge"}
            ):
                existing = url_match
        if existing is None and candidate_with_bn.event_type == "defi":
            existing = await self._find_matching_defi_event(candidate_with_bn)
        if existing is None and candidate_with_bn.event_type == "alpha_trading":
            existing = await self._find_matching_alpha_event(candidate_with_bn)

        # Ended-first-seen rule: NEVER add a genuinely already-ended event as new (no card, no needs_review, no notify).
        # Inverted dates (start_at >= end_at) are corrupted parses and still route to needs_review.
        # Events already tracked while running/upcoming remain in DB and stay visible for 20 days after end_at.
        _s_check = _ensure_utc(candidate_with_bn.start_at)
        _e_check = _ensure_utc(candidate_with_bn.end_at)
        _dates_order_valid = _s_check is None or _e_check is None or _s_check < _e_check
        if (
            existing is None
            and not allow_ended
            and _dates_order_valid
            and is_event_already_ended(candidate_with_bn.end_at, now_utc=now_utc)
        ):
            if (
                not candidate_with_bn.is_manual
                and candidate_with_bn.end_at is not None
                and hasattr(self.db, "record_ended_first_seen")
            ):
                try:
                    await self.db.record_ended_first_seen(
                        candidate_with_bn.source,
                        candidate_with_bn.source_event_id,
                        candidate_with_bn.end_at,
                        official_url=candidate_with_bn.official_url,
                        now_utc=now_utc,
                    )
                except Exception as sm_exc:  # noqa: BLE001
                    logger.debug("Ended-first-seen marker write skipped: %s", type(sm_exc).__name__)
            logger.info(
                "Skipping already-ended event before first seen (source=%s id=%s end_at=%s)",
                candidate_with_bn.source,
                candidate_with_bn.source_event_id,
                candidate_with_bn.end_at,
            )
            return None, "skipped_ended_new"

        # Rule 6: If the source previously had a lightweight ended-first-seen marker and now shows
        # a corrected/extended future end_at (> now), clear the marker so it can be added normally.
        if (
            candidate_with_bn.end_at is not None
            and not is_event_already_ended(candidate_with_bn.end_at, now_utc=now_utc)
            and hasattr(self.db, "clear_ended_first_seen")
        ):
            try:
                await self.db.clear_ended_first_seen(
                    candidate_with_bn.source, candidate_with_bn.source_event_id
                )
            except Exception as sm_exc:  # noqa: BLE001
                logger.debug("Ended-first-seen marker clear skipped: %s", type(sm_exc).__name__)

        # Never resurrect or mutate a hidden or deleted event from auto-checkers/scans (§4)
        if (
            existing is not None
            and not candidate_with_bn.is_manual
            and (
                existing.get("is_hidden")
                or existing.get("status") in ("hidden", "deleted")
            )
        ):
            logger.info(
                "Skipping hidden/deleted event_id=%s (status=%s is_hidden=%s)",
                existing["id"],
                existing.get("status"),
                existing.get("is_hidden"),
            )
            return existing, "skipped_hidden_or_deleted"

        # If an existing valid event already ended (retention / final-update window), do NOT trigger
        # "Event end date/time is already in the past" ValidationError spam every cycle!
        if (
            not validation.ok
            and existing is not None
            and not allow_ended
            and not existing.get("needs_review")
            and _dates_order_valid
            and is_event_already_ended(candidate_with_bn.end_at, now_utc=now_utc)
        ):
            validation_ended = validate_event_candidate(
                candidate_with_bn, now_utc=now_utc, allow_ended=True
            )
            if validation_ended.ok:
                if existing.get("status") == "ended":
                    return existing, "skipped_already_ended"
                validation = validation_ended

        # Validation failure handling (§0.4, §0.6, §5.3, §12)
        if not validation.ok:
            reason = "; ".join(validation.errors)
            logger.error(
                "Event validation failed (source=%s id=%s): %s",
                candidate_with_bn.source,
                candidate_with_bn.source_event_id,
                reason,
            )
            if self.error_log is not None:
                comp = (
                    "wizard"
                    if candidate_with_bn.is_manual
                    else "alpha"
                    if "alpha" in candidate_with_bn.source
                    else "web3"
                    if "web3" in candidate_with_bn.source
                    else "announcements"
                )
                await self.error_log.log(
                    severity="WARNING",
                    component=comp,
                    error_type="ValidationError",
                    message=f"Rejected event candidate ({candidate_with_bn.source_event_id}): {reason}",
                    event_id=str(existing["id"]) if existing else None,
                    event_name=(candidate_with_bn.detail_en.get("title") or candidate_with_bn.source_event_id),
                    bot_action="kept last good version" if existing else "flagged needs_review (not published)",
                )
            if existing is not None:
                if existing.get("needs_review"):
                    if candidate_with_bn.event_type == "defi":
                        await self._scrub_garbage_defi_fields(existing["id"])
                    old_reason = str(existing.get("review_reason") or "").strip()
                    if old_reason != reason.strip():
                        updated_rev = await self.db.update_event_fields(
                            existing["id"], {"review_reason": reason}
                        )
                        self._invalidate_event_cache(existing["id"], existing.get("subcategory_id"))
                        if (
                            notify
                            and self.notifier is not None
                            and hasattr(self.notifier, "notify_admins_pending_review")
                        ):
                            try:
                                await self.notifier.notify_admins_pending_review(updated_rev)
                            except Exception as n_exc:  # noqa: BLE001
                                logger.warning("Admin pending-review re-notify failed: %s", type(n_exc).__name__)
                        return updated_rev, "needs_review"
                    return existing, "rejected_keep_old"
                # Keep the last good version live; do NOT overwrite it with broken data!
                logger.warning(
                    "Keeping existing live event_id=%s unchanged after parse/validation error",
                    existing["id"],
                )
                return existing, "rejected_keep_old"

            # New broken/incomplete event: save as needs_review (NEVER published, NEVER notified)
            now_dt = _ensure_utc(now_utc) or datetime.now(timezone.utc)
            c_start = _ensure_utc(candidate_with_bn.start_at)
            c_end = _ensure_utc(candidate_with_bn.end_at)
            db_start = c_start or now_dt
            db_end = c_end or (db_start + timedelta(days=1))
            if db_end <= db_start:
                db_end = db_start + timedelta(days=1)
            status = (
                compute_status_from_dates(c_start, c_end, now_dt)
                if (c_start is not None and c_end is not None and c_start < c_end)
                else "upcoming"
            )
            event_row = await self.db.insert_event_with_details(
                {
                    "source": candidate_with_bn.source,
                    "source_event_id": candidate_with_bn.source_event_id,
                    "subcategory_id": subcat["id"],
                    "event_type": candidate_with_bn.event_type,
                    "status": status,
                    "is_hidden": False,
                    "is_manual": candidate_with_bn.is_manual,
                    "start_at": db_start,
                    "end_at": db_end,
                    "prize_pool_text": candidate_with_bn.prize_pool_text or "Not published",
                    "prize_pool_amount": candidate_with_bn.prize_pool_amount,
                    "prize_token": candidate_with_bn.prize_token,
                    "official_url": candidate_with_bn.official_url,
                    "source_hash": core_hash,
                    "locked_fields": [],
                    "needs_review": True,
                    "review_reason": reason,
                    "notify_on_change": False,
                    "leaderboard_url": candidate_with_bn.leaderboard_url,
                },
                candidate_with_bn.detail_en,
                detail_bn,
            )
            if self.notifier is not None and hasattr(self.notifier, "notify_admins_pending_review"):
                try:
                    await self.notifier.notify_admins_pending_review(event_row)
                except Exception as n_exc:  # noqa: BLE001
                    logger.warning("Admin pending-review notify failed: %s", type(n_exc).__name__)
            return event_row, "needs_review"

        # Dedup, repair & enrichment check (§0.5)
        if existing is not None:
            now_dt = _ensure_utc(now_utc) or datetime.now(timezone.utc)
            was_needs_review = bool(existing.get("needs_review"))
            prev_det_en = await self.db.get_event_detail(existing["id"], "en") or {}
            prev_extra = prev_det_en.get("extra_json") or {}
            new_extra = candidate_with_bn.detail_en.get("extra_json") or {}
            prev_sessions_n = len(prev_extra.get("sessions") or [])
            new_sessions_n = len(new_extra.get("sessions") or [])
            ex_start_u = _ensure_utc(existing.get("start_at"))
            ex_end_u = _ensure_utc(existing.get("end_at"))
            c_end_u = _ensure_utc(candidate_with_bn.end_at)
            was_broken_ended_defi = bool(
                candidate_with_bn.event_type == "defi"
                and (
                    (
                        existing.get("status") == "ended"
                        and c_end_u is not None
                        and c_end_u > now_dt
                    )
                    or self.is_broken_defi_row(existing, prev_det_en)
                )
            )
            prev_has_eq = bool(prev_extra.get("is_equal_share")) or prev_extra.get("equal_share_scope") in ("all", "partial")
            new_has_eq = bool(new_extra.get("is_equal_share")) or new_extra.get("equal_share_scope") in ("all", "partial")
            locked_cur = list(existing.get("locked_fields") or [])

            # Precedence guards for curated verified fallback:
            # 1. Manual owner-added rows are NEVER overwritten by a curated fallback.
            # 2. Existing live-fetched valid data ALWAYS wins over a curated fallback.
            if bool(new_extra.get("fallback_used")):
                if bool(existing.get("is_manual")):
                    return existing, "unchanged"
                if (
                    not was_needs_review
                    and not was_broken_ended_defi
                    and not bool(prev_extra.get("fallback_used"))
                    and prev_sessions_n >= 2
                ):
                    return existing, "unchanged"

            material_defi_enrichment = bool(
                candidate_with_bn.event_type == "defi"
                and (
                    (new_sessions_n > prev_sessions_n and not self._is_locked(locked_cur, "extra.sessions", "en"))
                    or (new_has_eq and not prev_has_eq)
                    or (
                        candidate_with_bn.prize_pool_amount is not None
                        and not self._is_locked(locked_cur, "prize_pool")
                        and existing.get("prize_pool_amount") != candidate_with_bn.prize_pool_amount
                    )
                    or (
                        c_end_u is not None
                        and ex_end_u is not None
                        and not self._is_locked(locked_cur, "end_at")
                        and abs((c_end_u - ex_end_u).total_seconds()) >= 86400
                    )
                )
            )
            if (
                existing.get("source_hash") == core_hash
                and not was_needs_review
                and not was_broken_ended_defi
                and not material_defi_enrichment
            ):
                # Still refresh dynamic non-core extra fields (e.g. current_threshold, apy) if unlocked,
                # WITHOUT clobbering auto-translated BN text or re-enqueueing Gemini on needs_review drafts!
                changed_det = await self._merge_unlocked_details(
                    existing,
                    candidate_with_bn.detail_en,
                    detail_bn,
                    bn_is_fallback=bn_is_fallback,
                )
                if changed_det:
                    self._invalidate_event_cache(existing["id"], existing.get("subcategory_id"))
                    if (
                        notify
                        and self.notifier is not None
                        and existing.get("event_type") == "pre_tge"
                        and hasattr(self.notifier, "notify_pre_tge_allocation")
                    ):
                        new_alloc = (candidate_with_bn.detail_en.get("extra_json") or {}).get("allocation_result")
                        if isinstance(new_alloc, dict) and (
                            new_alloc.get("total_committed_bnb") or new_alloc.get("oversubscription")
                        ):
                            await self.notifier.notify_pre_tge_allocation(
                                existing, allocation_result=new_alloc
                            )
                return existing, "unchanged"

            # Merge only UNLOCKED fields (§0.3)
            locked = list(existing.get("locked_fields") or [])
            event_updates: dict[str, Any] = {"source_hash": core_hash}
            if was_needs_review or was_broken_ended_defi:
                event_updates["needs_review"] = False
                event_updates["review_reason"] = None
            if not self._is_locked(locked, "start_at"):
                event_updates["start_at"] = candidate_with_bn.start_at
            if not self._is_locked(locked, "end_at"):
                event_updates["end_at"] = candidate_with_bn.end_at
            if not self._is_locked(locked, "prize_pool"):
                event_updates["prize_pool_text"] = candidate_with_bn.prize_pool_text
                event_updates["prize_pool_amount"] = candidate_with_bn.prize_pool_amount
                event_updates["prize_token"] = candidate_with_bn.prize_token
            if not self._is_locked(locked, "official_url"):
                event_updates["official_url"] = candidate_with_bn.official_url
            if candidate_with_bn.leaderboard_url and not self._is_locked(locked, "leaderboard_url"):
                event_updates["leaderboard_url"] = candidate_with_bn.leaderboard_url

            if existing["status"] not in ("hidden", "deleted"):
                eff_start = event_updates.get("start_at", existing["start_at"])
                eff_end = event_updates.get("end_at", existing["end_at"])
                event_updates["status"] = compute_status_from_dates(eff_start, eff_end, now_utc)

            updated = await self.db.update_event_fields(existing["id"], event_updates)
            await self._merge_unlocked_details(
                updated,
                candidate_with_bn.detail_en,
                detail_bn,
                bn_is_fallback=bn_is_fallback,
            )
            self._invalidate_event_cache(updated["id"], updated.get("subcategory_id"))

            if candidate_with_bn.defi_vault:
                await self.db.upsert_defi_vault(
                    {**candidate_with_bn.defi_vault, "event_id": updated["id"]}
                )

            if (
                notify
                and self.notifier is not None
                and updated.get("event_type") == "pre_tge"
                and hasattr(self.notifier, "notify_pre_tge_allocation")
            ):
                new_alloc = (candidate_with_bn.detail_en.get("extra_json") or {}).get("allocation_result")
                if isinstance(new_alloc, dict) and (
                    new_alloc.get("total_committed_bnb") or new_alloc.get("oversubscription")
                ):
                    await self.notifier.notify_pre_tge_allocation(
                        updated, allocation_result=new_alloc
                    )

            # Notification policy on update / repair:
            # - Startup silent repair passes notify=False -> zero spam notifications.
            # - Live checker repair of a previously broken/ended DeFi row sends at most ONE
            #   deduplicated correction notification ONLY if no prior 'new_event' was ever sent
            #   for this event (prevents spamming users who already got an alert).
            # - Normal pending-review promotion, admin notify_on_change, or material DeFi
            #   enrichment notifies once per core_hash.
            should_notify_update = False
            change_dedupe = f"change:{core_hash[:16]}"
            if notify and self.notifier and updated.get("status") in ("running", "upcoming"):
                if was_needs_review:
                    should_notify_update = True
                    change_dedupe = "new_event"
                elif was_broken_ended_defi:
                    already_notified = (
                        await self.db.has_notification_been_sent(
                            str(updated["id"]), "new_event", "new_event"
                        )
                        if hasattr(self.db, "has_notification_been_sent")
                        else False
                    )
                    if not already_notified:
                        should_notify_update = True
                        change_dedupe = f"repair:{core_hash[:16]}"
                elif updated.get("notify_on_change") or material_defi_enrichment:
                    should_notify_update = True
                    change_dedupe = f"change:{core_hash[:16]}"
            if should_notify_update:
                try:
                    await self.notifier.notify_new_event(
                        updated, now_utc=now_utc, dedupe_key=change_dedupe
                    )
                except TypeError:
                    await self.notifier.notify_new_event(updated)
            if self.explanation_service is not None and updated.get("status") in ("running", "upcoming"):
                await self.explanation_service.mark_pending(str(updated["id"]), reason="en_updated")
                self.explanation_service.enqueue_event(str(updated["id"]))
            if self.translation_service is not None and updated.get("status") in ("running", "upcoming"):
                await self.translation_service.mark_pending(str(updated["id"]), reason="en_updated")
                self.translation_service.enqueue_event(str(updated["id"]))
            return updated, "updated"

        # Insert brand new validated event
        status = compute_status_from_dates(
            candidate_with_bn.start_at, candidate_with_bn.end_at, now_utc
        )
        locked_init = (
            [
                "start_at",
                "end_at",
                "prize_pool",
                "official_url",
                "bn.title",
                "en.title",
                "bn.how_to_join",
                "en.how_to_join",
                "bn.rank_table",
                "en.rank_table",
            ]
            if candidate_with_bn.is_manual
            else []
        )
        created = await self.db.insert_event_with_details(
            {
                "source": candidate_with_bn.source,
                "source_event_id": candidate_with_bn.source_event_id,
                "subcategory_id": subcat["id"],
                "event_type": candidate_with_bn.event_type,
                "status": status,
                "is_hidden": False,
                "is_manual": candidate_with_bn.is_manual,
                "start_at": candidate_with_bn.start_at,
                "end_at": candidate_with_bn.end_at,
                "prize_pool_text": candidate_with_bn.prize_pool_text,
                "prize_pool_amount": candidate_with_bn.prize_pool_amount,
                "prize_token": candidate_with_bn.prize_token,
                "official_url": candidate_with_bn.official_url,
                "source_hash": core_hash,
                "locked_fields": locked_init,
                "needs_review": False,
                "review_reason": None,
                "notify_on_change": False,
                "leaderboard_url": candidate_with_bn.leaderboard_url,
            },
            candidate_with_bn.detail_en,
            detail_bn,
        )

        if candidate_with_bn.defi_vault:
            await self.db.upsert_defi_vault(
                {**candidate_with_bn.defi_vault, "event_id": created["id"]}
            )

        self._invalidate_event_cache(created["id"], created.get("subcategory_id"))

        if notify and self.notifier and status in ("running", "upcoming"):
            try:
                await self.notifier.notify_new_event(created, now_utc=now_utc)
            except TypeError:
                await self.notifier.notify_new_event(created)
            if (
                created.get("event_type") == "spot_tournament"
                and hasattr(self.notifier, "notify_owner_missing_event_id")
            ):
                from bot.checkers.leaderboard import extract_resource_id_from_event

                if extract_resource_id_from_event(created, candidate_with_bn.detail_en) is None:
                    await self.notifier.notify_owner_missing_event_id(created)
        if self.explanation_service is not None and status in ("running", "upcoming"):
            await self.explanation_service.mark_pending(str(created["id"]), reason="new_event")
            self.explanation_service.enqueue_event(str(created["id"]))
        if self.translation_service is not None and status in ("running", "upcoming"):
            await self.translation_service.mark_pending(str(created["id"]), reason="new_event")
            self.translation_service.enqueue_event(str(created["id"]))
        return created, "created"

    async def ingest_ai_review_draft(
        self,
        candidate: EventCandidate,
        *,
        review_reason: str,
        now_utc: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Persist a Gemini-suggested event strictly as needs_review (NEVER auto-published, NEVER notified)."""
        if not is_official_binance_url(candidate.official_url):
            logger.warning("Rejected AI review draft with non-official URL: %s", candidate.source_event_id)
            return None
        src_key = f"src:{candidate.source}:{candidate.source_event_id}"
        async with self._get_ingest_lock(src_key):
            if hasattr(self.db, "is_event_tombstoned") and await self.db.is_event_tombstoned(
                candidate.source,
                candidate.source_event_id,
                official_url=candidate.official_url,
            ):
                logger.info(
                    "Skipping tombstoned AI draft source=%s id=%s",
                    candidate.source,
                    candidate.source_event_id,
                )
                return None
            if is_past_retention_window(candidate.end_at, now_utc=now_utc):
                logger.info(
                    "Skipping expired (>%dd) AI draft source=%s id=%s",
                    EVENT_RETENTION_DAYS,
                    candidate.source,
                    candidate.source_event_id,
                )
                return None
            existing = await self.db.get_event_by_source(
                candidate.source, candidate.source_event_id
            )
            if existing is None and hasattr(self.db, "get_event_by_official_url"):
                url_match = await self.db.get_event_by_official_url(candidate.official_url)
                if url_match is not None and not (
                    {str(url_match.get("event_type") or ""), str(candidate.event_type or "")}
                    == {"booster", "pre_tge"}
                ):
                    existing = url_match
            if existing is not None:
                return existing
            if is_event_already_ended(candidate.end_at, now_utc=now_utc):
                if candidate.end_at is not None and hasattr(self.db, "record_ended_first_seen"):
                    try:
                        await self.db.record_ended_first_seen(
                            candidate.source,
                            candidate.source_event_id,
                            candidate.end_at,
                            official_url=candidate.official_url,
                            now_utc=now_utc,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                logger.info(
                    "Skipping already-ended AI draft before first seen source=%s id=%s",
                    candidate.source,
                    candidate.source_event_id,
                )
                return None
            subcat_key = EVENT_TYPE_TO_SUBCATEGORY_KEY.get(candidate.event_type)
            subcat = await self.db.get_subcategory_by_key(subcat_key) if subcat_key else None
            if not subcat:
                return None

            detail_bn, _ = self._prepare_bn_detail(candidate)
            now_dt = _ensure_utc(now_utc) or datetime.now(timezone.utc)
            c_start = _ensure_utc(candidate.start_at)
            c_end = _ensure_utc(candidate.end_at)
            db_start = c_start or now_dt
            db_end = c_end or (db_start + timedelta(days=1))
            if db_end <= db_start:
                db_end = db_start + timedelta(days=1)
            status = (
                compute_status_from_dates(c_start, c_end, now_dt)
                if (c_start is not None and c_end is not None and c_start < c_end)
                else "upcoming"
            )
            core_hash = compute_core_hash(
                candidate.detail_en.get("title") or "",
                c_start,
                c_end,
                candidate.prize_pool_text or "",
                candidate.prize_token or "",
            )
            created_draft = await self.db.insert_event_with_details(
                {
                    "source": candidate.source,
                    "source_event_id": candidate.source_event_id,
                    "subcategory_id": subcat["id"],
                    "event_type": candidate.event_type,
                    "status": status,
                    "is_hidden": False,
                    "is_manual": False,
                    "start_at": db_start,
                    "end_at": db_end,
                    "prize_pool_text": candidate.prize_pool_text or "Not published",
                    "prize_pool_amount": candidate.prize_pool_amount,
                    "prize_token": candidate.prize_token,
                    "official_url": candidate.official_url,
                    "source_hash": core_hash,
                    "locked_fields": [],
                    "needs_review": True,
                    "review_reason": review_reason[:400],
                    "notify_on_change": False,
                    "leaderboard_url": candidate.leaderboard_url,
                },
                candidate.detail_en,
                detail_bn,
            )
            if self.notifier is not None and hasattr(self.notifier, "notify_admins_pending_review"):
                try:
                    await self.notifier.notify_admins_pending_review(created_draft)
                except Exception as n_exc:  # noqa: BLE001
                    logger.warning("Admin pending-review notify failed for AI draft: %s", type(n_exc).__name__)
            return created_draft

    _NON_TRANSLATABLE_EXTRA_KEYS = frozenset(
        {
            "pairs",
            "token",
            "deposit_token",
            "apy",
            "threshold",
            "current_threshold",
            "cost_points",
            "remaining_pool",
            "total_slots",
            "phase2_threshold",
            "phase2_start_at",
            "claim_start_at",
            "claim_end_at",
            "claim_deadline_at",
            "claim_window_days",
            "top_n",
            "per_winner_amount",
            "per_winner_mismatch",
            "rounds_schedule",
            "early_bird_multipliers",
            "early_bird_raw_text",
            "early_bird_unparsable",
            "sessions",
            "is_equal_share",
            "equal_share_scope",
            "reward_mechanic",
            "campaign_id",
            "campaign_urls",
            "dates_missing",
            "equal_share_last_notified",
            "airdrop_id",
            "project_id",
            "joined_count",
            "eligible_count",
            "total_slots",
            "remaining_slots",
            "booster_data_at",
            "booster_stale",
            "booster_sectors",
            "alpha_points_threshold",
            "alpha_points_cost",
            "booster_last_change_at",
            "rising_trader_multiplier",
            "rising_trader_cap",
            "proportional_pool_amount",
            "proportional_pool_token",
            "proportional_cap_per_user",
            "leaderboard_resource_id",
            "leaderboard_resource_id_verified",
            "leaderboard_after_1000",
            "landing_url",
            "fallback_used",
            "fallback_conflict",
            "fallback_conflict_reason",
            "rule_join_first",
            "rule_alpha_wallet_only",
            "rule_purchases_only",
        }
    )

    async def _merge_unlocked_details(
        self,
        event: dict[str, Any],
        incoming_en: dict[str, Any],
        incoming_bn: dict[str, Any],
        *,
        bn_is_fallback: bool = False,
    ) -> bool:
        """Merge unlocked detail fields safely without clobbering auto-translated BN text or AI guides."""
        locked = list(event.get("locked_fields") or [])
        any_changed = False
        async with get_shared_event_detail_lock(str(event["id"])):
            for lang, inc in (("en", incoming_en), ("bn", incoming_bn)):
                cur = await self.db.get_event_detail(event["id"], lang)
                if cur is None:
                    await self.db.upsert_event_detail(event["id"], lang, inc)
                    any_changed = True
                    continue

                cur_extra = dict(cur.get("extra_json") or {})
                inc_extra = dict(inc.get("extra_json") or {})

                # CRITICAL FIX: Auto-checkers emit fallback English `detail_bn` on every poll.
                # When a BN row already exists and `bn_is_fallback=True`, NEVER overwrite translated
                # Bengali text fields or reset `bn_translation_pending=True`!
                preserve_existing_bn_text = lang == "bn" and bn_is_fallback

                merged = dict(cur)
                if not preserve_existing_bn_text:
                    for field_name in ("title", "short_title", "how_to_join", "reward_text"):
                        if not self._is_locked(locked, field_name, lang):
                            merged[field_name] = inc.get(field_name, cur.get(field_name, ""))

                if not self._is_locked(locked, "rank_table", lang):
                    merged["rank_table_json"] = inc.get("rank_table_json") or cur.get(
                        "rank_table_json", []
                    )

                new_extra = dict(cur_extra)
                from bot.checkers.announcements import _is_garbage_redemption_or_lock

                for k, v in inc_extra.items():
                    if k in ("bn_translation_pending", "bn_translation_meta", "join_guide_text", "join_guide_meta"):
                        if preserve_existing_bn_text:
                            continue
                        if lang == "en" and k in ("join_guide_text", "join_guide_meta") and k in cur_extra:
                            continue
                    if preserve_existing_bn_text and k not in self._NON_TRANSLATABLE_EXTRA_KEYS:
                        # Always allow scrubbing garbage lock/redemption prose on BN details too
                        if k in ("redemption_rules", "lock_period") and cur_extra.get(k) and _is_garbage_redemption_or_lock(str(cur_extra.get(k))):
                            new_extra[k] = v
                        continue
                    if not self._is_locked(locked, f"extra.{k}", lang) and not self._is_locked(
                        locked, k, lang
                    ):
                        # Smart enrichment preservation for DeFi multi-source merges
                        if k == "sessions":
                            cur_sess = cur_extra.get("sessions") if isinstance(cur_extra.get("sessions"), list) else []
                            inc_sess = v if isinstance(v, list) else []
                            if len(inc_sess) >= len(cur_sess) and inc_sess:
                                new_extra[k] = inc_sess
                            elif cur_sess:
                                new_extra[k] = cur_sess
                        elif k == "is_equal_share":
                            # Allow per-session correction (e.g. partial scope sets whole-event is_equal_share=False)
                            if inc_extra.get("equal_share_scope") in ("all", "partial", "none"):
                                new_extra[k] = bool(v)
                            elif bool(v) or not bool(cur_extra.get("is_equal_share")):
                                new_extra[k] = bool(v)
                        elif k == "equal_share_scope":
                            if v in ("all", "partial"):
                                new_extra[k] = v
                            elif cur_extra.get("equal_share_scope") not in ("all", "partial"):
                                new_extra[k] = v
                        elif k == "reward_mechanic":
                            if v and str(v) != "unknown":
                                new_extra[k] = v
                            elif cur_extra.get("reward_mechanic"):
                                new_extra[k] = cur_extra["reward_mechanic"]
                        elif k == "campaign_id":
                            if v:
                                new_extra[k] = v
                        elif k == "campaign_urls":
                            merged_urls: list[str] = []
                            for u in list(cur_extra.get("campaign_urls") or []) + list(v or []):
                                us = str(u).strip()
                                if us and us not in merged_urls:
                                    merged_urls.append(us)
                            if merged_urls:
                                new_extra[k] = merged_urls
                        elif k == "dates_missing":
                            if v is False:
                                new_extra[k] = False
                            elif cur_extra.get("dates_missing") is not False:
                                new_extra[k] = bool(v)
                        elif k == "equal_share_last_notified":
                            if v is not None:
                                new_extra[k] = v
                        else:
                            new_extra[k] = v
                merged["extra_json"] = new_extra

                if (
                    merged.get("title") == cur.get("title")
                    and merged.get("short_title") == cur.get("short_title")
                    and merged.get("how_to_join") == cur.get("how_to_join")
                    and merged.get("reward_text") == cur.get("reward_text")
                    and merged.get("rank_table_json") == cur.get("rank_table_json")
                    and merged.get("extra_json") == cur.get("extra_json")
                ):
                    continue
                await self.db.upsert_event_detail(event["id"], lang, merged)
                any_changed = True
        return any_changed

    _DEFI_TITLE_STOPWORDS = frozenset(
        {
            "binance",
            "wallet",
            "web3",
            "defi",
            "event",
            "campaign",
            "simple",
            "yield",
            "plus",
            "exclusive",
            "the",
            "and",
            "for",
            "with",
            "on",
            "in",
            "to",
            "of",
            "a",
            "an",
            "share",
            "rewards",
            "reward",
            "pool",
            "usdt",
            "usdc",
            "bnb",
            "introducing",
            "explore",
            "opportunities",
            "launching",
            "launch",
            "join",
            "stake",
            "deposit",
        }
    )

    @classmethod
    def _normalize_defi_title(cls, title: str) -> tuple[str, set[str], set[str]]:
        clean = re.sub(r"[^a-z0-9]+", " ", str(title or "").lower()).strip()
        all_toks = {tok for tok in clean.split() if len(tok) >= 2}
        core_toks = {tok for tok in all_toks if tok not in cls._DEFI_TITLE_STOPWORDS}
        return clean, all_toks, core_toks

    async def _find_matching_defi_event(
        self, candidate: EventCandidate
    ) -> dict[str, Any] | None:
        """Cross-source DeFi deduplication: match by campaign_id/deep link OR normalized title + date overlap."""
        extra_en = candidate.detail_en.get("extra_json") or {}
        cand_cid = str(extra_en.get("campaign_id") or "").strip().lower()
        cand_src_id = str(candidate.source_event_id or "").strip().lower()
        cand_cids = {c for c in (cand_cid, cand_src_id) if c and not c.startswith("a0") and len(c) >= 2}
        if cand_cid:
            cand_cids.add(cand_cid)

        cand_urls = {
            str(u).strip().rstrip("/").lower()
            for u in [candidate.official_url, *(extra_en.get("campaign_urls") or [])]
            if str(u or "").strip()
        }
        cand_title = str(candidate.detail_en.get("title") or "").strip()
        cand_norm, cand_all, cand_core = self._normalize_defi_title(cand_title)
        cand_start = _ensure_utc(candidate.start_at)
        cand_end = _ensure_utc(candidate.end_at)
        cand_dates_missing = bool(extra_en.get("dates_missing")) or cand_start is None or cand_end is None

        # Collect existing DeFi events across running, upcoming, review, ended (for broken-row repair), and hidden states
        existing_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        seen_ids: set[str] = set()
        if hasattr(self.db, "list_events_for_admin"):
            for st_filter in ("running", "upcoming", "review", "ended", "hidden"):
                try:
                    rows = await self.db.list_events_for_admin(st_filter, "en")
                except Exception:  # noqa: BLE001
                    rows = []
                for ev, det in rows:
                    if ev.get("event_type") != "defi":
                        continue
                    eid = str(ev.get("id"))
                    if eid in seen_ids:
                        continue
                    seen_ids.add(eid)
                    existing_pairs.append((ev, det or {}))
        elif hasattr(self.db, "list_active_events_by_type"):
            for ev in await self.db.list_active_events_by_type("defi"):
                eid = str(ev.get("id"))
                if eid in seen_ids:
                    continue
                seen_ids.add(eid)
                det = await self.db.get_event_detail(ev["id"], "en") or {}
                existing_pairs.append((ev, det))

        for ev, det in existing_pairs:
            ex_extra = det.get("extra_json") or {}
            ex_cid = str(ex_extra.get("campaign_id") or "").strip().lower()
            ex_src_id = str(ev.get("source_event_id") or "").strip().lower()
            ex_urls = {
                str(u).strip().rstrip("/").lower()
                for u in [ev.get("official_url"), *(ex_extra.get("campaign_urls") or [])]
                if str(u or "").strip()
            }

            # 1. Exact campaign_id or campaign deep-link URL match across CMS & Discover
            if cand_cid and (cand_cid == ex_cid or cand_cid == ex_src_id):
                return ev
            if ex_cid and ex_cid in cand_cids:
                return ev
            if cand_urls and ex_urls and (cand_urls & ex_urls):
                return ev

            # Title-based matching is strictly for cross-source deduplication (e.g. CMS <-> Web3 Discover).
            # Two distinct items from the SAME source with different source_event_id and URL are distinct events.
            if str(ev.get("source") or "") == str(candidate.source or ""):
                continue

            # 2. Normalized title + date overlap/proximity (or review stub) match
            ex_title = str(det.get("title") or "").strip()
            ex_norm, ex_all, ex_core = self._normalize_defi_title(ex_title)
            if not cand_norm or not ex_norm:
                continue

            title_match = False
            if cand_norm == ex_norm:
                title_match = True
            elif min(len(cand_norm), len(ex_norm)) >= 8 and (
                cand_norm in ex_norm or ex_norm in cand_norm
            ):
                title_match = True
            elif cand_core and ex_core:
                inter = cand_core & ex_core
                union = cand_core | ex_core
                jaccard = len(inter) / max(1, len(union))
                min_ratio = len(inter) / max(1, min(len(cand_core), len(ex_core)))
                if (len(inter) >= 2 and jaccard >= 0.5) or (
                    len(inter) >= 2 and min_ratio >= 0.8
                ):
                    title_match = True
                # Catch famous multi-word DeFi campaign identifiers like "rwa earn"
                elif "rwa" in inter and ("earn" in (cand_all & ex_all)):
                    # Only merge generic "RWA Earn" stub if one side is needs_review/dates_missing or exact same protocol
                    if bool(ev.get("needs_review")) or bool(ex_extra.get("dates_missing")) or cand_dates_missing:
                        # Avoid merging single-vault Plume nFXCF into generic RWA Earn umbrella unless same protocol
                        if not (("plume" in cand_core or "nfxcf" in cand_core) ^ ("plume" in ex_core or "nfxcf" in ex_core)):
                            title_match = True

            if not title_match:
                continue

            # Verify date compatibility so unrelated historical campaigns with similar names don't collide
            ex_start = _ensure_utc(ev.get("start_at"))
            ex_end = _ensure_utc(ev.get("end_at"))
            ex_dates_missing = (
                bool(ex_extra.get("dates_missing"))
                or bool(ev.get("needs_review"))
                or self.is_broken_defi_row(ev, det)
            )
            if cand_dates_missing or ex_dates_missing or ex_start is None or ex_end is None:
                return ev
            overlaps = cand_start <= ex_end and ex_start <= cand_end
            near_start = abs((cand_start - ex_start).total_seconds()) <= 7 * 86400
            if overlaps or near_start:
                return ev

        return None

    async def _find_matching_alpha_event(
        self, candidate: EventCandidate
    ) -> dict[str, Any] | None:
        """Cross-source Alpha Trading deduplication: match same token + Round 1 start (+/- 60s).

        When both rows share the exact same source (e.g. 'binance_announcement'), require matching
        per_winner & pool text too so distinct/malformed announcements never silently alias live events.
        """
        extra_en = candidate.detail_en.get("extra_json") or {}
        cand_tok = str(extra_en.get("token") or candidate.prize_token or "").strip().upper()
        cand_start = _ensure_utc(candidate.start_at)
        cand_pw = str(extra_en.get("per_winner") or "").strip().upper()
        cand_pool = str(candidate.prize_pool_text or "").strip().upper()
        if not cand_tok or cand_start is None:
            return None

        def _is_match(ev: dict[str, Any], det: dict[str, Any] | None) -> bool:
            ex_extra = (det or {}).get("extra_json") or {}
            ev_tok = str(ex_extra.get("token") or ev.get("prize_token") or "").strip().upper()
            ev_start = _ensure_utc(ev.get("start_at"))
            if ev_tok != cand_tok or ev_start is None:
                return False
            if abs((cand_start - ev_start).total_seconds()) > 60:
                return False
            if str(ev.get("source") or "") != str(candidate.source or ""):
                return True
            ev_pw = str(ex_extra.get("per_winner") or "").strip().upper()
            ev_pool = str(ev.get("prize_pool_text") or "").strip().upper()
            return ev_pw == cand_pw and ev_pool == cand_pool

        candidates: list[dict[str, Any]] = []
        if hasattr(self.db, "list_events_for_admin"):
            for st_filter in ("running", "upcoming", "review", "hidden"):
                try:
                    rows = await self.db.list_events_for_admin(st_filter, "en")
                except Exception:  # noqa: BLE001
                    rows = []
                for ev, det in rows:
                    if ev.get("event_type") == "alpha_trading" and _is_match(ev, det):
                        candidates.append(ev)
        elif hasattr(self.db, "list_active_events_by_type"):
            for ev in await self.db.list_active_events_by_type("alpha_trading"):
                det = await self.db.get_event_detail(ev["id"], "en") or {}
                if _is_match(ev, det):
                    candidates.append(ev)
        return candidates[0] if candidates else None

    async def _scrub_garbage_defi_fields(self, event_id: str) -> bool:
        """Remove generic disclaimer fragments (e.g. 'redemption rules, and risk disclosures.') from stored DeFi details."""
        from bot.checkers.announcements import _is_garbage_redemption_or_lock

        changed = False
        async with get_shared_event_detail_lock(str(event_id)):
            for lang in ("en", "bn"):
                det = await self.db.get_event_detail(event_id, lang)
                if not det:
                    continue
                extra = dict(det.get("extra_json") or {})
                local_changed = False
                for key in ("redemption_rules", "lock_period"):
                    val = extra.get(key)
                    if val and _is_garbage_redemption_or_lock(str(val)):
                        extra[key] = None
                        local_changed = True
                if local_changed:
                    upd = dict(det)
                    upd["extra_json"] = extra
                    await self.db.upsert_event_detail(event_id, lang, upd)
                    changed = True
        return changed

    @staticmethod
    def is_broken_defi_row(event: dict[str, Any], detail: dict[str, Any] | None) -> bool:
        """Return True when a stored DeFi row is pending review or matches a broken/corrupted bug signature."""
        from bot.checkers.announcements import _is_garbage_redemption_or_lock

        if str(event.get("event_type") or "").lower() != "defi":
            return False
        if event.get("is_hidden") or event.get("status") in ("hidden", "deleted"):
            return False
        if bool(event.get("needs_review")):
            return True
        extra = (detail or {}).get("extra_json") or {}
        if bool(extra.get("dates_missing")):
            return True
        for key in ("redemption_rules", "lock_period"):
            val = extra.get(key)
            if val and _is_garbage_redemption_or_lock(str(val)):
                return True
        s_dt = _ensure_utc(event.get("start_at"))
        e_dt = _ensure_utc(event.get("end_at"))
        if s_dt is None or e_dt is None or e_dt <= s_dt:
            return True
        dur_s = (e_dt - s_dt).total_seconds()
        # Classic 1-day placeholder bug (<= 25h)
        if dur_s <= 25 * 3600:
            return True
        prize_low = str(event.get("prize_pool_text") or "").strip().lower()
        has_sessions = bool(extra.get("sessions"))
        missing_core = (
            prize_low in ("", "not published", "প্রকাশিত হয়নি")
            or (not has_sessions and not extra.get("min_deposit") and not extra.get("deposit_token"))
        )
        if event.get("status") == "ended" and missing_core:
            return True
        return False

    async def repair_broken_defi_events(
        self,
        *,
        ann_checker: Any | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, int]:
        """In-place startup/checker repair for broken or pending DeFi rows (e.g. RWA Earn).

        Re-parses the official source announcement (and linked official campaign page when available)
        and repairs the existing row in place (same event_id, restoring real dates, running status,
        per-session details, scrubbing garbage lock/redemption text) with zero duplicates and zero
        spam notifications. If an unrepairable broken row is still published, moves it safely to
        needs_review so wrong ended/unpublished cards are never shown.
        """
        summary = {"checked": 0, "repaired": 0, "flagged_review": 0, "failed": 0}
        if not hasattr(self.db, "list_events_for_admin"):
            return summary

        from bot.checkers.announcements import (
            _extract_body_text,
            _extract_landing_url,
            parse_announcement_to_candidate,
        )

        seen_ids: set[str] = set()
        candidates_to_check: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for st_filter in ("ended", "running", "upcoming", "review"):
            try:
                rows = await self.db.list_events_for_admin(st_filter, "en")
            except Exception:  # noqa: BLE001
                rows = []
            for ev, det in rows:
                if ev.get("event_type") != "defi":
                    continue
                eid = str(ev.get("id"))
                if eid in seen_ids:
                    continue
                seen_ids.add(eid)
                if self.is_broken_defi_row(ev, det):
                    candidates_to_check.append((ev, det or {}))

        for ev, det in candidates_to_check:
            summary["checked"] += 1
            src = str(ev.get("source") or "")
            src_id = str(ev.get("source_event_id") or "").strip()
            if src == "binance_announcement" and ann_checker is not None and src_id:
                try:
                    art_detail = await ann_checker.fetch_article_detail(src_id)
                    if not art_detail:
                        raise RuntimeError("empty announcement detail")
                    body = _extract_body_text(art_detail)
                    title = str(art_detail.get("title") or det.get("title") or src_id).strip()
                    landing = _extract_landing_url(art_detail, body) or (det.get("extra_json") or {}).get("landing_url")
                    cand = parse_announcement_to_candidate(
                        src_id, title, body, landing_url=landing
                    )
                    if cand is not None and landing:
                        if hasattr(ann_checker, "_enrich_defi_candidate_from_landing"):
                            cand = await ann_checker._enrich_defi_candidate_from_landing(
                                src_id, title, body, landing, cand, bypass_cache=False
                            )
                        elif hasattr(ann_checker, "fetch_linked_campaign_text"):
                            ex_c = cand.detail_en.get("extra_json") or {}
                            if ex_c.get("dates_missing") or not ex_c.get("sessions"):
                                linked_txt = await ann_checker.fetch_linked_campaign_text(landing)
                                if linked_txt:
                                    cand = parse_announcement_to_candidate(
                                        src_id,
                                        title,
                                        f"{body}\n\n{linked_txt}",
                                        official_url=cand.official_url,
                                        landing_url=landing,
                                    ) or cand
                    if cand is not None:
                        # Never auto-publish a pending/unseen DeFi row whose real parsed dates are already ended
                        if ev.get("needs_review") and is_event_already_ended(cand.end_at, now_utc=now_utc):
                            logger.info(
                                "Skipping startup repair publish for already-ended pending DeFi row event_id=%s",
                                ev["id"],
                            )
                            continue
                        _, action = await self.ingest_candidate(
                            cand, now_utc=now_utc, allow_ended=False, notify=False
                        )
                        if action in ("updated", "created"):
                            summary["repaired"] += 1
                            if self.explanation_service is not None:
                                try:
                                    await self.explanation_service.mark_pending(
                                        str(ev["id"]), reason="defi_repaired", now_utc=now_utc
                                    )
                                    self.explanation_service.enqueue_event(str(ev["id"]))
                                except Exception:  # noqa: BLE001
                                    pass
                            logger.info(
                                "Repaired broken/pending DeFi row in place: event_id=%s source_id=%s",
                                ev["id"],
                                src_id,
                            )
                            continue
                except Exception as exc:  # noqa: BLE001
                    summary["failed"] += 1
                    logger.warning(
                        "Failed fetching source for broken DeFi row event_id=%s (%s): %s",
                        ev["id"],
                        src_id,
                        exc,
                    )

            # Always scrub garbage lock/redemption text even if row remains pending review
            await self._scrub_garbage_defi_fields(ev["id"])

            # Never leave a broken 1-day/unpublished row published publicly
            if not ev.get("needs_review"):
                await self.db.update_event_fields(
                    ev["id"],
                    {
                        "needs_review": True,
                        "review_reason": "Broken DeFi dates/details detected — awaiting verified re-parse",
                    },
                )
                self._invalidate_event_cache(ev["id"], ev.get("subcategory_id"))
                summary["flagged_review"] += 1

        return summary

    async def migrate_booster_and_pre_tge_rows(
        self, *, now_utc: datetime | None = None
    ) -> dict[str, int]:
        """Idempotent in-place migration separating Booster Campaign (Booster only) and Pre-TGE (Pre-TGE only).

        - Pure Pre-TGE rows (title mentions Pre-TGE without Booster) move in place to `pre_tge` subcategory.
        - Booster rows remain/move cleanly to `booster_campaign` subcategory.
        - Zero duplicate rows, ZERO notifications sent on migration.
        """
        _ = now_utc
        summary = {"checked": 0, "migrated_to_pre_tge": 0, "fixed_booster_subcat": 0}
        if not hasattr(self.db, "list_events_for_admin"):
            return summary

        booster_sub = await self.db.get_subcategory_by_key("booster_campaign")
        pre_tge_sub = await self.db.get_subcategory_by_key("pre_tge")
        if not booster_sub or not pre_tge_sub:
            return summary

        seen_ids: set[str] = set()
        for st_filter in ("running", "upcoming", "ended", "review", "hidden"):
            try:
                rows = await self.db.list_events_for_admin(st_filter, "en")
            except Exception:  # noqa: BLE001
                rows = []
            for ev, det in rows:
                etype = str(ev.get("event_type") or "")
                if etype not in ("booster", "pre_tge"):
                    continue
                eid = str(ev.get("id"))
                if eid in seen_ids:
                    continue
                seen_ids.add(eid)
                summary["checked"] += 1

                title_low = str((det or {}).get("title") or "").lower()
                is_pure_pre_tge = bool(
                    re.search(r"\bpre[- ]?tge\b", title_low) and "booster" not in title_low
                )
                if is_pure_pre_tge:
                    if etype != "pre_tge" or int(ev.get("subcategory_id") or 0) != int(pre_tge_sub["id"]):
                        await self.db.update_event_fields(
                            ev["id"],
                            {
                                "event_type": "pre_tge",
                                "subcategory_id": int(pre_tge_sub["id"]),
                            },
                        )
                        self._invalidate_event_cache(ev["id"], ev.get("subcategory_id"))
                        self._invalidate_event_cache(ev["id"], int(pre_tge_sub["id"]))
                        summary["migrated_to_pre_tge"] += 1
                else:
                    if etype != "booster" or int(ev.get("subcategory_id") or 0) != int(booster_sub["id"]):
                        await self.db.update_event_fields(
                            ev["id"],
                            {
                                "event_type": "booster",
                                "subcategory_id": int(booster_sub["id"]),
                            },
                        )
                        self._invalidate_event_cache(ev["id"], ev.get("subcategory_id"))
                        self._invalidate_event_cache(ev["id"], int(booster_sub["id"]))
                        summary["fixed_booster_subcat"] += 1
        return summary

    async def admin_edit_field(
        self,
        admin_id: int,
        event_id: str,
        field_name: str,
        language: str | None,
        new_value: Any,
    ) -> tuple[bool, str]:
        """Admin edits a field for ONE language (or shared field), locks it, and logs audit (§0.3, §11.5)."""
        event = await self.db.get_event(event_id)
        if not event:
            return False, "Event not found."

        locked = list(event.get("locked_fields") or [])

        # Shared event-level fields
        if field_name in ("start_at", "end_at", "prize_pool", "official_url", "leaderboard_resource_id"):
            old_val = event.get(
                "prize_pool_text" if field_name == "prize_pool" else field_name
            )
            updates: dict[str, Any] = {}
            if field_name == "leaderboard_resource_id":
                raw_rid = str(new_value).strip()
                if not raw_rid.isdigit() or int(raw_rid) <= 0:
                    return False, "Leaderboard Resource ID must be a positive numeric ID (e.g. 100048970)."
                rid = int(raw_rid)
                old_val = event.get("leaderboard_url")
                updates["leaderboard_url"] = (
                    f"https://www.binance.com/bapi/growth/v1/friendly/growth-paas/resource/summary/list?resourceId={rid}"
                )
                for dlang in ("en", "bn"):
                    det = await self.db.get_event_detail(event_id, dlang)
                    if det:
                        upd_det = dict(det)
                        ex = dict(det.get("extra_json") or {})
                        ex["leaderboard_resource_id"] = rid
                        ex["leaderboard_resource_id_verified"] = True
                        upd_det["extra_json"] = ex
                        await self.db.upsert_event_detail(event_id, dlang, upd_det)
                if "leaderboard_url" not in locked:
                    locked.append("leaderboard_url")
            elif field_name == "prize_pool":
                amt, tok = parse_money_amount_and_token(str(new_value))
                if amt is None or not tok or amt <= 0:
                    return False, "Prize pool must include a positive amount and token symbol (e.g. '400 BNB')."
                updates["prize_pool_text"] = str(new_value).strip()
                updates["prize_pool_amount"] = amt
                updates["prize_token"] = tok
            elif field_name == "official_url":
                if not is_official_binance_url(str(new_value)):
                    return (
                        False,
                        "Official link must start with https://www.binance.com/ or https://web3.binance.com/",
                    )
                updates["official_url"] = str(new_value).strip()
            elif field_name in ("start_at", "end_at"):
                if not isinstance(new_value, datetime):
                    return False, "Invalid datetime."
                nv_utc = _ensure_utc(new_value)
                other_utc = _ensure_utc(event["end_at"] if field_name == "start_at" else event["start_at"])
                assert nv_utc is not None and other_utc is not None
                if field_name == "start_at" and nv_utc >= other_utc:
                    return False, "Start date must be before end date."
                if field_name == "end_at" and nv_utc <= other_utc:
                    return False, "End date must be after start date."
                updates[field_name] = nv_utc
                if event.get("status") not in ("hidden", "deleted"):
                    eff_start = nv_utc if field_name == "start_at" else other_utc
                    eff_end = nv_utc if field_name == "end_at" else other_utc
                    updates["status"] = compute_status_from_dates(eff_start, eff_end)
                # Once admin explicitly edits dates, clear dates_missing flag in both details
                for dlang in ("en", "bn"):
                    det_d = await self.db.get_event_detail(event_id, dlang)
                    if det_d and (det_d.get("extra_json") or {}).get("dates_missing"):
                        upd_d = dict(det_d)
                        ex_d = dict(det_d.get("extra_json") or {})
                        ex_d["dates_missing"] = False
                        upd_d["extra_json"] = ex_d
                        await self.db.upsert_event_detail(event_id, dlang, upd_d)

            if field_name not in locked:
                locked.append(field_name)
            updates["locked_fields"] = locked
            await self.db.update_event_fields(event_id, updates)
            self._invalidate_event_cache(event_id, event.get("subcategory_id"))
            await self.db.log_audit(
                admin_id,
                "edit_field",
                event_id,
                {"field": field_name, "old": str(old_val), "new": str(new_value)},
            )
            return True, "OK"

        # Language-specific fields (§11.5: saves to THAT language only, or both EN+BN when language is None on non-translatable extra fields)
        target_langs = ("en", "bn") if language is None else (("bn",) if language == "bn" else ("en",))
        lang = target_langs[0]
        detail = await self.db.get_event_detail(event_id, lang)
        if not detail:
            return False, f"Detail row for language '{lang}' not found."

        old_val: Any = None
        updated_detail = dict(detail)
        lock_key = f"{lang}.{field_name}"

        if field_name in ("title", "short_title", "how_to_join", "reward_text"):
            old_val = detail.get(field_name)
            updated_detail[field_name] = str(new_value).strip()
        elif field_name == "join_guide":
            clean_guide = str(new_value).strip()
            if not clean_guide:
                return False, "Join guide text cannot be empty."
            extra = dict(detail.get("extra_json") or {})
            old_val = extra.get("join_guide_text")
            extra["join_guide_text"] = clean_guide
            prev_meta = dict(extra.get("join_guide_meta") or {})
            extra["join_guide_meta"] = {
                **prev_meta,
                "status": "ready",
                "edited_by_admin": True,
                "edited_at": datetime.now(timezone.utc).isoformat(),
            }
            updated_detail["extra_json"] = extra
            lock_key = f"{lang}.join_guide"
        elif field_name == "rank_table":
            # Must re-validate sum against prize pool (§0.4, §11.5)
            rows = new_value if isinstance(new_value, list) else []
            extra = detail.get("extra_json") or {}
            total_sum, sum_errors = sum_rank_table_rewards(
                rows,
                expected_token=event.get("prize_token"),
                sprint_rounds=extra.get("sprint_rounds") or [],
            )
            expected_amt = event.get("prize_pool_amount")
            if sum_errors:
                return False, "; ".join(sum_errors)
            if expected_amt is not None and abs(total_sum - Decimal(str(expected_amt))) > Decimal("0.01"):
                return (
                    False,
                    f"Rank table sum ({total_sum} {event.get('prize_token') or ''}) "
                    f"does not match stated prize pool ({expected_amt} {event.get('prize_token') or ''}).",
                )
            old_val = detail.get("rank_table_json")
            updated_detail["rank_table_json"] = rows
        else:
            # Extra field (e.g. pairs, min_volume, threshold, cost_points, deposit_token, min_deposit, lock_period, rounds, quests)
            extra = dict(detail.get("extra_json") or {})
            old_val = extra.get(field_name)
            extra[field_name] = new_value
            updated_detail["extra_json"] = extra
            lock_key = f"{lang}.extra.{field_name}"

        await self.db.upsert_event_detail(event_id, lang, updated_detail)
        if len(target_langs) == 2:
            other_det = await self.db.get_event_detail(event_id, "bn")
            if other_det:
                other_upd = dict(other_det)
                if field_name == "rank_table":
                    other_upd["rank_table_json"] = updated_detail["rank_table_json"]
                elif field_name not in ("title", "short_title", "how_to_join", "reward_text", "join_guide"):
                    ex_bn = dict(other_det.get("extra_json") or {})
                    ex_bn[field_name] = new_value
                    other_upd["extra_json"] = ex_bn
                await self.db.upsert_event_detail(event_id, "bn", other_upd)
        if lock_key not in locked:
            locked.append(lock_key)
            await self.db.update_event_fields(event_id, {"locked_fields": locked})
        self._invalidate_event_cache(event_id, event.get("subcategory_id"))
        await self.db.log_audit(
            admin_id,
            "edit_field",
            event_id,
            {"field": field_name, "language": lang, "old": old_val, "new": new_value},
        )
        if (
            self.explanation_service is not None
            and lang == "en"
            and field_name != "join_guide"
            and event.get("status") in ("running", "upcoming")
        ):
            await self.explanation_service.mark_pending(str(event_id), reason=f"admin_edit_en_{field_name}")
            self.explanation_service.enqueue_event(str(event_id))
        if (
            self.translation_service is not None
            and lang == "en"
            and field_name != "join_guide"
            and event.get("status") in ("running", "upcoming")
        ):
            await self.translation_service.mark_pending(str(event_id), reason=f"admin_edit_en_{field_name}")
            self.translation_service.enqueue_event(str(event_id))
        return True, "OK"

    async def admin_save_event_id(
        self,
        admin_id: int,
        event_id: str,
        resource_id: int,
        *,
        verified: bool = True,
        override: bool = False,
        probe_summary: dict[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """Save & lock Main leaderboard_resource_id consistently with Edit Details + audit log."""
        event = await self.db.get_event(event_id)
        if not event:
            return False, "Event not found."
        rid = int(resource_id)
        if rid <= 0:
            return False, "Leaderboard Resource ID must be a positive numeric ID."

        old_val = event.get("leaderboard_url")
        locked = list(event.get("locked_fields") or [])
        for lk in ("leaderboard_resource_id", "leaderboard_url"):
            if lk not in locked:
                locked.append(lk)

        updates = {
            "leaderboard_url": (
                f"https://www.binance.com/bapi/growth/v1/friendly/growth-paas/resource/summary/list?resourceId={rid}"
            ),
            "locked_fields": locked,
        }
        now_iso = datetime.now(timezone.utc).isoformat()
        for dlang in ("en", "bn"):
            det = await self.db.get_event_detail(event_id, dlang)
            if det:
                upd_det = dict(det)
                ex = dict(det.get("extra_json") or {})
                ex["leaderboard_resource_id"] = rid
                ex["leaderboard_resource_id_verified"] = bool(verified)
                ex["leaderboard_resource_id_set_at"] = now_iso
                upd_det["extra_json"] = ex
                await self.db.upsert_event_detail(event_id, dlang, upd_det)

        await self.db.update_event_fields(event_id, updates)
        self._invalidate_event_cache(event_id, event.get("subcategory_id"))
        await self.db.log_audit(
            admin_id,
            "save_event_id",
            event_id,
            {
                "field": "leaderboard_resource_id",
                "old": str(old_val),
                "new": str(rid),
                "verified": bool(verified),
                "override": bool(override),
                "probe": probe_summary or {},
            },
        )
        return True, "OK"

    async def admin_set_after_1000_stats(
        self,
        admin_id: int,
        event_id: str,
        after_1000_count: int,
        after_1000_total_volume: Decimal | str,
        *,
        ranked_total: int | None = None,
        now_utc: datetime | None = None,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """Step 3a manual fallback: admin enters After-Top-1,000 count + total volume, bot calculates per-1,000."""
        event = await self.db.get_event(event_id)
        if not event:
            return False, "Event not found.", None
        if event.get("event_type") != "spot_tournament":
            return False, "After-Top-1,000 stats apply only to Spot Trading Tournaments.", None
        if not isinstance(after_1000_count, int) or isinstance(after_1000_count, bool) or after_1000_count <= 0:
            return False, "after_1000_count must be a positive integer.", None
        try:
            vol_dec = (
                after_1000_total_volume
                if isinstance(after_1000_total_volume, Decimal)
                else Decimal(str(after_1000_total_volume).replace(",", "").replace("$", "").strip())
            )
        except InvalidOperation:
            return False, "after_1000_total_volume must be a valid positive number.", None
        if vol_dec <= 0:
            return False, "after_1000_total_volume must be greater than 0.", None

        eff_ranked = (
            int(ranked_total)
            if (ranked_total is not None and int(ranked_total) >= 1000 + after_1000_count)
            else (1000 + after_1000_count)
        )
        ts = now_utc or datetime.now(timezone.utc)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        vol_plain = format(vol_dec.normalize(), "f")
        if "." in vol_plain:
            vol_plain = vol_plain.rstrip("0").rstrip(".")

        det_en = await self.db.get_event_detail(event_id, "en")
        existing_cutoffs = {}
        if det_en:
            prev_meta = (det_en.get("extra_json") or {}).get("leaderboard_after_1000")
            if isinstance(prev_meta, dict) and isinstance(prev_meta.get("tier_cutoffs"), dict):
                existing_cutoffs = dict(prev_meta["tier_cutoffs"])

        payload = {
            "snapshot_hash": "",
            "ranked_total": eff_ranked,
            "after_1000_count": int(after_1000_count),
            "after_1000_total_volume": vol_plain,
            "tier_cutoffs": existing_cutoffs,
            "binance_updated_at": ts.astimezone(timezone.utc).isoformat(),
            "received_at": ts.astimezone(timezone.utc).isoformat(),
            "source": "admin_manual",
            "entered_by": int(admin_id),
        }

        for lang in ("en", "bn"):
            det = await self.db.get_event_detail(event_id, lang)
            if not det:
                continue
            updated = dict(det)
            extra = dict(det.get("extra_json") or {})
            extra["leaderboard_after_1000"] = dict(payload)
            updated["extra_json"] = extra
            await self.db.upsert_event_detail(event_id, lang, updated)

        # Compute per-1,000 reward using exact Decimal math
        from bot.checkers.leaderboard import clear_after_1000_cache, extract_proportional_tier

        clear_after_1000_cache()

        pool_amt, token, cap = (
            extract_proportional_tier(det_en, event) if det_en else (None, event.get("prize_token"), None)
        )
        reward_per_1000 = (
            (pool_amt / vol_dec) * Decimal("1000")
            if pool_amt is not None and pool_amt > 0
            else None
        )

        self._invalidate_event_cache(event_id, event.get("subcategory_id"))
        await self.db.log_audit(
            admin_id,
            "set_after_1000_manual",
            event_id,
            {
                "after_1000_count": int(after_1000_count),
                "after_1000_total_volume": vol_plain,
                "ranked_total": eff_ranked,
                "source": "admin_manual",
            },
        )
        return (
            True,
            "OK",
            {
                "after_1000_count": int(after_1000_count),
                "after_1000_total_volume": vol_dec,
                "ranked_total": eff_ranked,
                "reward_per_1000": reward_per_1000,
                "token": token,
                "cap_per_user": cap,
                "leaderboard_updated_at": ts,
                "source": "admin_manual",
            },
        )

    async def validate_stored_event(
        self,
        event_id: str,
        *,
        now_utc: datetime | None = None,
        allow_ended: bool = False,
    ) -> tuple[ValidationResult, dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
        """Re-run the full pre-publish checklist against a stored DB event before publishing from review."""
        ev = await self.db.get_event(event_id)
        if not ev:
            return ValidationResult(ok=False, errors=["Event not found"]), None, None, None
        det_en = await self.db.get_event_detail(event_id, "en") or {}
        det_bn = await self.db.get_event_detail(event_id, "bn") or dict(det_en)
        cand = EventCandidate(
            source=str(ev.get("source") or ""),
            source_event_id=str(ev.get("source_event_id") or ""),
            event_type=str(ev.get("event_type") or ""),
            start_at=ev.get("start_at"),
            end_at=ev.get("end_at"),
            prize_pool_text=str(ev.get("prize_pool_text") or ""),
            prize_pool_amount=ev.get("prize_pool_amount"),
            prize_token=ev.get("prize_token"),
            official_url=str(ev.get("official_url") or ""),
            detail_en=det_en,
            detail_bn=det_bn,
            is_manual=bool(ev.get("is_manual")),
            leaderboard_url=ev.get("leaderboard_url"),
        )
        res = validate_event_candidate(cand, now_utc=now_utc, allow_ended=allow_ended)
        return res, ev, det_en, det_bn

    async def run_retention_cleanup(
        self,
        *,
        retention_days: int = EVENT_RETENTION_DAYS,
        now_utc: datetime | None = None,
        lb_checker: Any | None = None,
    ) -> dict[str, Any]:
        """Daily 20-day event retention cleanup: prune expired events, cascade safely, invalidate caches, audit count."""
        now_dt = _ensure_utc(now_utc) or datetime.now(timezone.utc)
        summary = await self.db.prune_expired_events(
            retention_days=retention_days, now_utc=now_dt
        )
        deleted_ids: list[str] = list(summary.get("deleted_event_ids") or [])
        deleted_count = int(summary.get("deleted_events") or 0)

        if deleted_count > 0:
            if self.cache is not None:
                for eid in deleted_ids:
                    try:
                        self.cache.invalidate_event(eid)
                    except Exception:  # noqa: BLE001
                        pass
                if hasattr(self.cache, "invalidate_all_events"):
                    try:
                        self.cache.invalidate_all_events()
                    except Exception:  # noqa: BLE001
                        pass
            if lb_checker is not None:
                for eid in deleted_ids:
                    for attr in (
                        "_last_probe_signal",
                        "_post_end_state",
                        "_timing_metrics",
                        "_last_notify_at",
                        "_manual_cooldown_until",
                    ):
                        store = getattr(lb_checker, attr, None)
                        if isinstance(store, dict):
                            store.pop(str(eid), None)

        try:
            await self.db.log_audit(
                0,
                "event_retention_prune",
                None,
                {
                    "deleted_count": deleted_count,
                    "deleted_notifications": int(summary.get("deleted_notifications") or 0),
                    "tombstones_recorded": int(summary.get("tombstones_recorded") or 0),
                    "retention_days": int(summary.get("retention_days") or retention_days),
                    "cutoff_utc": summary.get("cutoff_utc"),
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed writing event_retention_prune audit log: %s", type(exc).__name__)

        if deleted_count > 0:
            logger.info(
                "Event retention cleanup deleted=%d notifications=%d tombstones=%d (cutoff=%s)",
                deleted_count,
                int(summary.get("deleted_notifications") or 0),
                int(summary.get("tombstones_recorded") or 0),
                summary.get("cutoff_utc"),
            )
        return summary

    async def cleanup_ended_first_seen_rows(
        self,
        *,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """One-time startup Rule 7 cleanup (idempotent, ZERO notifications).

        - Removes auto-added rows whose created_at > end_at (added already-ended) and stores
          lightweight seen markers per Rule 6.
        - Keeps rows created while running/upcoming (Rule 3).
        - Keeps manual/locked rows untouched and reports them explicitly.
        """
        if not hasattr(self.db, "cleanup_created_after_end_events"):
            return {
                "checked": 0,
                "removed": 0,
                "removed_ids": [],
                "kept_running_when_added": 0,
                "kept_manual_or_locked": 0,
                "manual_or_locked_rows": [],
            }
        now_dt = _ensure_utc(now_utc) or datetime.now(timezone.utc)
        summary = await self.db.cleanup_created_after_end_events(now_utc=now_dt)
        removed_ids = list(summary.get("removed_ids") or [])
        if removed_ids and self.cache is not None:
            for eid in removed_ids:
                try:
                    self.cache.invalidate_event(eid)
                except Exception:  # noqa: BLE001
                    pass
            if hasattr(self.cache, "invalidate_all_events"):
                try:
                    self.cache.invalidate_all_events()
                except Exception:  # noqa: BLE001
                    pass
        if summary.get("removed", 0) > 0 or summary.get("kept_manual_or_locked", 0) > 0:
            try:
                await self.db.log_audit(
                    0,
                    "cleanup_ended_first_seen_rows",
                    None,
                    {
                        "checked": int(summary.get("checked") or 0),
                        "removed": int(summary.get("removed") or 0),
                        "kept_running_when_added": int(summary.get("kept_running_when_added") or 0),
                        "kept_manual_or_locked": int(summary.get("kept_manual_or_locked") or 0),
                        "manual_or_locked_rows": list(summary.get("manual_or_locked_rows") or [])[:20],
                    },
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed writing cleanup_ended_first_seen_rows audit log: %s", type(exc).__name__)
            logger.info(
                "Rule 7 cleanup complete: removed=%d kept_running=%d kept_manual_or_locked=%d",
                int(summary.get("removed") or 0),
                int(summary.get("kept_running_when_added") or 0),
                int(summary.get("kept_manual_or_locked") or 0),
            )
        return summary
