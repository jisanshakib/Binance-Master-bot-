"""Guarded optional Gemini API advisor for parsing drafts, BN drafts, and admin error explanations.

Non-negotiable guardrails:
- OFF by default (only active when GEMINI_API_KEY is set in environment).
- NEVER fetches web pages, NEVER evades blocks/WAF, NEVER computes leaderboard numbers/math.
- Secret + PII redaction BEFORE sending any text to Gemini; API key sent in header (never URL).
- Low temperature (0.1), structured JSON output, strict Pydantic schema validation.
- Timeout + retry cap (max 1) + bounded TTL cache; failure NEVER blocks checker or publishing.
- Every Gemini failure is classified and written to ErrorLogService (component="gemini", redacted).
- Every AI-extracted number/date/pair is verified against the original source text; unverified
  values are DISCARDED and never saved or published.
- Every AI output is explicitly labelled "AI suggestion — admin review" / "AI সাজেশন — অ্যাডমিন রিভিউ"
  and audit-logged.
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
from typing import Any, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, Field, ValidationError

from bot.i18n import normalize_lang, t
from bot.config import DEFAULT_GEMINI_MODEL
from bot.services.error_log import ErrorSecretRedactor

logger = logging.getLogger(__name__)

AI_LABEL_EN = "AI suggestion — admin review"
AI_LABEL_BN = "AI সাজেশন — অ্যাডমিন রিভিউ"

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
ALLOWED_EVENT_TYPES = (
    "spot_tournament",
    "alpha_trading",
    "alpha_points",
    "defi",
    "booster",
)

_NUMBER_RE = re.compile(r"\b\d+(?:,\d{3})*(?:\.\d+)?\b")
_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}(?::\d{2})?)?\b")
_SHORT_DATE_RE = re.compile(
    r"\b\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b",
    re.IGNORECASE,
)
_TIME_RE = re.compile(r"\b\d{2}:\d{2}(?::\d{2})?\b")
_PERCENT_RE = re.compile(r"\b\d+(?:,\d{3})*(?:\.\d+)?%")
_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)
_PAIR_RE = re.compile(r"\b[A-Z0-9]{2,10}/[A-Z0-9]{2,10}\b")
_TICKER_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,9}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_TG_USER_ID_RE = re.compile(r"\b(?:user_id|chat_id|telegram_id)\s*[=:]\s*\d{5,15}\b", re.IGNORECASE)
_BN_TO_ASCII_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

# Common English ALL-CAPS words that may legitimately be translated to Bengali (not token symbols)
_NON_TOKEN_UPPER_WORDS: frozenset[str] = frozenset(
    {
        "ALL", "AND", "ANY", "ARE", "BUT", "BUY", "CAN", "CAP", "COME", "DAY", "DAYS",
        "END", "FEE", "FEES", "FOR", "FROM", "GAS", "GET", "HAS", "HAVE", "HOLD", "HOW",
        "INTO", "JOIN", "KEY", "LESS", "LINK", "LIST", "LOCK", "LOSS", "MAIN", "MAX",
        "MAY", "MIN", "MORE", "MUST", "NEW", "NOT", "NOW", "OFF", "ONE", "ONLY", "OPEN",
        "OR", "OUT", "PAGE", "PAID", "PART", "PAY", "PER", "POOL", "POST", "RANK", "READ",
        "RISK", "RULE", "RUN", "SAFE", "SAVE", "SEE", "SELL", "SET", "SHOW", "SIGN",
        "SIZE", "SPOT", "STEP", "STOP", "SWAP", "TAP", "TEAM", "TERM", "TEXT", "THAN",
        "THAT", "THE", "THEN", "THIS", "TIME", "TIPS", "TOP", "TWO", "USE", "USER",
        "VIEW", "WAIT", "WEEK", "WHO", "WHY", "WILL", "WIN", "WITH", "YES", "YOU", "YOUR",
        "ZERO", "AFTER", "AGAIN", "ALPHA", "APPLY", "CHECK", "CLAIM", "COUNT", "DATES",
        "DEFI", "EARLY", "ENDED", "ENTER", "EQUAL", "EVENT", "EVERY", "EXACT", "EXTRA",
        "FIRST", "FIXED", "HOURS", "LIMIT", "LIVES", "LOCAL", "LOWER", "MAKER", "MATCH",
        "MONTH", "NEVER", "NOTES", "ORDER", "OTHER", "PAIRS", "PARTY", "PHASE", "PLACE",
        "POINT", "PRICE", "PRIZE", "PROOF", "QUEST", "RATES", "RESET", "ROUND", "RULES",
        "SCORE", "SHARE", "SHORT", "SPEND", "SPENT", "SPLIT", "STAGE", "STAKE", "START",
        "STATS", "STEPS", "TABLE", "TERMS", "THIRD", "TIERS", "TITLE", "TOKEN", "TOTAL",
        "TRADE", "TRIAL", "TYPES", "UNDER", "UNTIL", "UPPER", "USERS", "USING", "VALUE",
        "VAULT", "WEEKS", "WHERE", "WHICH", "WHILE", "WINS", "WORDS", "WORKS", "WORTH",
        "AMOUNT", "BEFORE", "BINANCE", "BOOSTER", "BRIDGE", "CAPPED", "CHANGE", "CLAIMS",
        "CLOSED", "COUNTS", "CREATE", "CREDIT", "CUTOFF", "DIRECT", "EARNED", "ENDING",
        "EVENTS", "EXPIRE", "FAILED", "FINISH", "FOLLOW", "FORMAT", "FUTURE", "GLOBAL",
        "HIDDEN", "HIGHER", "HOLDER", "HOURLY", "IGNORE", "IMPORT", "INCOME", "INSIDE",
        "JOINED", "LAUNCH", "LEADER", "LOCKED", "LOSSES", "MANUAL", "MARKET", "MEMBER",
        "METHOD", "MINUTE", "MOBILE", "MODELS", "MOVING", "NATIVE", "NEEDED", "NORMAL",
        "NOTICE", "NUMBER", "ONLINE", "ORDERS", "OUTPUT", "PAYOUT", "PEOPLE", "PERIOD",
        "PHASES", "PLACES", "POINTS", "POLICY", "POOLS", "PORTAL", "PROFIT", "PUBLIC",
        "QUESTS", "QUOTAS", "RANDOM", "RANKED", "RATING", "RECENT", "RECORD", "REDEEM",
        "REGION", "REMOVE", "REOPEN", "REPEAT", "REPORT", "RESULT", "RETAIL", "RETURN",
        "REVIEW", "REWARD", "RISING", "ROUNDS", "SAFETY", "SAMPLE", "SAVING", "SCHEME",
        "SCREEN", "SEARCH", "SEASON", "SECOND", "SECURE", "SELECT", "SENDER", "SERIES",
        "SERVED", "SERVER", "SETTLE", "SHARED", "SIGNAL", "SIMPLE", "SINGLE", "SOURCE",
        "SPRINT", "STAGES", "STAKED", "STARTS", "STATED", "STATES", "STATUS", "STORED",
        "STRICT", "SUBMIT", "SUPPLY", "SWITCH", "SYMBOL", "SYSTEM", "TARGET", "TOKENS",
        "TRADER", "TRADES", "UNLOCK", "UPDATE", "UPLOAD", "VAULTS", "VERIFY", "VOLUME",
        "WALLET", "WEEKLY", "WEIGHT", "WINDOW", "WINNER", "WITHIN", "WORKER", "AIRDROP",
        "BALANCE", "BRIDGED", "CHECKED", "CONFIRM", "CURRENT", "DEPOSIT", "DETAILS",
        "ELIGIBLE", "ESTIMATE", "EXCLUDED", "EXPIRING", "FEATURES", "FESTIVAL", "FINANCED",
        "FOLLOWED", "HOLDINGS", "INCLUDED", "INSTANT", "KEYLESS", "MANUALLY", "MINIMUM",
        "MONTHLY", "OFFICIAL", "OPTIONAL", "ORIGINAL", "PENDING", "PERCENT", "PERSONAL",
        "POSITION", "PREVIOUS", "PRIORITY", "PROGRESS", "PROJECTS", "PROMOTED", "PROTOCOL",
        "PROVIDER", "PURCHASE", "PURCHASES", "QUANTITY", "RANKINGS", "RECEIVED", "RECEIPT",
        "REFERRAL", "REGISTER", "REGULAR", "REMAINING", "REQUIRED", "REWARDS", "SCHEDULE",
        "SECURITY", "SELECTED", "SEPARATE", "SETTINGS", "SNAPSHOT", "SPECIFIC", "STANDARD",
        "STARTING", "STRATEGY", "STRUCTURE", "SUBSCRIB", "SUMMARY", "SUPPORT", "TIMELINE",
        "TRADING", "TRANSFER", "UNLOCKED", "UPCOMING", "UPDATED", "VERIFIED", "VESTING",
        "VOUCHER", "VOUCHERS", "WARNING", "WINNERS", "PRINCIPAL", "PROTECTED", "REDEMPTION",
        "PROPORTIONAL", "PARTICIPANTS", "COMPETITION", "TOURNAMENT", "DISTRIBUTION",
    }
)

TRANSLATABLE_EXTRA_TEXT_FIELDS: tuple[str, ...] = (
    "summary",
    "eligibility",
    "who_can_join",
    "rules",
    "notes",
    "distribution_info",
    "team_split",
    "volume_multipliers",
    "round_info",
    "rounds",
    "where_to_trade",
    "what_counts",
    "rising_trader_boost",
    "claim_info",
    "winners_count",
    "event_kind",
    "threshold",
    "cost_points",
    "confirm_window",
    "threshold_drop_rule",
    "remaining_pool",
    "vault_name",
    "lock_period",
    "redemption_rules",
    "apy",
    "min_deposit",
    "stages",
    "alpha_threshold",
    "vesting",
    "unlock_date",
    "tge_date",
)

_FORBIDDEN_PROMISE_RE = re.compile(
    r"(?:"
    r"\b(?:guaranteed|guarantee|guarantees|risk[- ]?free|100%\s*(?:profit|safe|win|return)|"
    r"sure\s*(?:profit|win|return)|promise[ds]?\s*(?:profit|reward|return)|"
    r"can'?t\s*lose|cannot\s*lose|free\s*money|assured\s*(?:profit|return)|no\s*risk)\b"
    r"|নিশ্চিত\s*(?:লাভ|আয়|প্রফিট|রিওয়ার্ড)"
    r"|গ্যারান্টি(?:ড)?"
    r"|ঝুঁকিমুক্ত"
    r"|কোনো\s*ঝুঁকি\s*নেই"
    r"|১০০%\s*(?:লাভ|নিরাপদ|প্রফিট)"
    r"|ফ্রি\s*টাকা"
    r")",
    re.IGNORECASE,
)

_INVENTED_CONDITION_PATTERNS: tuple[tuple[str, re.Pattern[str], tuple[str, ...]], ...] = (
    (
        "invented_referral",
        re.compile(r"\b(?:refer\s+a?\s*friend|referral\s+code|invite\s+friends?)\b|রেফার\s*কর|বন্ধু(?:দের)?\s*ইনভাইট", re.IGNORECASE),
        ("refer", "referral", "invite"),
    ),
    (
        "invented_futures",
        re.compile(r"\b(?:trade\s+futures|futures\s+market|perpetual\s+contract)\b|ফিউচার্স\s*ট্রেড", re.IGNORECASE),
        ("futures", "perpetual", "tradfi"),
    ),
    (
        "invented_staking",
        re.compile(r"\b(?:stake\s+[A-Z0-9]+|staking\s+pool)\b|স্টেক\s*কর", re.IGNORECASE),
        ("stake", "staking"),
    ),
    (
        "invented_margin",
        re.compile(r"\b(?:margin\s+trading|borrow\s+on\s+margin)\b|মার্জিন\s*ট্রেড", re.IGNORECASE),
        ("margin",),
    ),
)

_CATEGORY_GUIDE_HINTS: dict[str, str] = {
    "spot_tournament": (
        "Category: Binance Spot Trading Tournament. Explain clearly: go to Binance Spot landing page, "
        "tap Join Now BEFORE trading (volume before joining does not count), trade eligible Spot pairs "
        "(volume = total buy + sell amount), meet minimum volume if stated, and how rewards work "
        "(ranked tiers + After Top 1,000 proportional pool if present, or Team split if team tournament)."
    ),
    "alpha_trading": (
        "Category: Binance Alpha Trading Competition. Explain clearly: trade ONLY via Binance Wallet "
        "(Keyless) or Binance Alpha (third-party dApps/bridging excluded), tap Join first, PURCHASES ONLY "
        "(selling does NOT count), rounds/Early Bird or Rising Trader boost if stated, Top N equal share, "
        "and mention claim deadline and that Binance does not publish the exact cutoff volume."
    ),
    "alpha_points": (
        "Category: Binance Alpha Points Event (Airdrop / TGE / Alpha Box). Explain clearly: Alpha Points "
        "= Balance points + Alpha purchase Volume points (daily 23:59:59 UTC snapshot, 15-day rolling expiry), "
        "check Phase 1 threshold / Phase 2 dropping rule if stated, point cost to claim (spent only on confirm), "
        "24h confirm window, and fixed allocation per claim."
    ),
    "defi": (
        "Category: Binance Web3 DeFi Event. Explain clearly: open Binance Wallet > Discover > DeFi, deposit "
        "at least the minimum deposit token into the named vault to receive the receipt token, hold for the "
        "required period, explain APY is estimated/variable + reward pool sharing, and clearly warn about "
        "lock/redemption waiting time and that principal is NOT protected (losses are possible)."
    ),
    "booster": (
        "Category: Binance Web3 Booster Campaign (Pre-TGE). Explain clearly: open Binance Wallet > Discover > "
        "Booster, check Alpha Points threshold (usually checked, not spent), complete the listed on-chain/social "
        "quests, explain rewards are locked until the project unlocks them (vesting/TGE), and users must claim "
        "manually on-chain (small BNB gas needed)."
    ),
}

MAX_JOIN_GUIDE_LENGTH = 1400
GEMINI_429_BACKOFF_STEPS = (60.0, 300.0, 900.0, 1800.0)
DEFAULT_GEMINI_DAILY_QUOTA = 200


# ------------------------------------------------------------------
# Strict Pydantic response schemas
# ------------------------------------------------------------------
class _ClassifySchema(BaseModel):
    event_type: Literal[
        "spot_tournament", "alpha_trading", "alpha_points", "defi", "booster", "none"
    ]
    confidence: float = Field(..., ge=0.0, le=1.0)
    reason: str = Field(..., min_length=1, max_length=300)


class _FieldDraftSchema(BaseModel):
    title: str | None = Field(default=None, max_length=250)
    period_start_utc: str | None = Field(default=None, max_length=40)
    period_end_utc: str | None = Field(default=None, max_length=40)
    pairs: list[str] = Field(default_factory=list, max_length=20)
    prize_pool_text: str | None = Field(default=None, max_length=100)
    min_volume: str | None = Field(default=None, max_length=100)


class _BengaliDraftSchema(BaseModel):
    title_bn: str | None = Field(default=None, max_length=250)
    short_title_bn: str | None = Field(default=None, max_length=80)
    how_to_join_bn: str | None = Field(default=None, max_length=1200)


class _ErrorExplainSchema(BaseModel):
    summary_bn: str = Field(..., min_length=1, max_length=600)
    likely_cause_bn: str = Field(..., min_length=1, max_length=400)
    suggested_check_bn: str = Field(..., min_length=1, max_length=400)


class _JoinGuideLangSchema(BaseModel):
    what_is_it: str = Field(..., min_length=4, max_length=240)
    steps: list[str] = Field(..., min_length=1, max_length=5)
    how_reward_works: str = Field(..., min_length=4, max_length=340)
    warnings: list[str] = Field(default_factory=list, max_length=4)


class _JoinGuideBundleSchema(BaseModel):
    en: _JoinGuideLangSchema
    bn: _JoinGuideLangSchema
    title_bn: str | None = Field(default=None, max_length=250)
    short_title_bn: str | None = Field(default=None, max_length=80)


@dataclass
class GeminiJoinGuideBundle:
    """Validated user-friendly BN + EN 'How to Join & Earn' guide + optional BN title translation."""

    explanation_en: str
    explanation_bn: str
    title_bn: str | None = None
    short_title_bn: str | None = None
    model: str = ""
    source_hash: str = ""
    generated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    label_en: str = AI_LABEL_EN
    label_bn: str = AI_LABEL_BN


@dataclass
class GeminiFailure:
    """Secret-free structured diagnostic for any Gemini API or validation failure."""

    category: str  # not_configured | auth_invalid | model_not_found | quota_rate_limit | bad_request | server_error | timeout_network | schema_validation | numbers_unverified
    feature: str  # bn_draft | classify | extract | explain
    model: str
    error_type: str
    http_status: int | None = None
    google_status: str | None = None
    google_message: str | None = None
    duration_ms: int = 0
    retry_count: int = 0
    occurred_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class GeminiClassificationDraft:
    event_type: str
    confidence: float
    reason: str
    label_en: str = AI_LABEL_EN
    label_bn: str = AI_LABEL_BN


@dataclass
class GeminiFieldDraft:
    title: str | None = None
    period_start_utc: str | None = None
    period_end_utc: str | None = None
    pairs: list[str] = field(default_factory=list)
    prize_pool_text: str | None = None
    min_volume: str | None = None
    discarded_unverified: list[str] = field(default_factory=list)
    label_en: str = AI_LABEL_EN
    label_bn: str = AI_LABEL_BN


@dataclass
class GeminiBengaliDraft:
    title_bn: str | None = None
    short_title_bn: str | None = None
    how_to_join_bn: str | None = None
    discarded_unverified: list[str] = field(default_factory=list)
    label_en: str = AI_LABEL_EN
    label_bn: str = AI_LABEL_BN


@dataclass
class GeminiBengaliTranslationResult:
    """Validated full-event Bengali field translations (all fields checked against EN source)."""

    translated_fields: dict[str, str]
    model: str
    source_hash: str
    translated_at: datetime
    chunks_used: int = 1
    retried: bool = False


class _FullBnTranslationSchema(BaseModel):
    translations: dict[str, str] = Field(default_factory=dict)


@dataclass
class GeminiErrorExplanation:
    summary_bn: str
    likely_cause_bn: str
    suggested_check_bn: str
    label_en: str = AI_LABEL_EN
    label_bn: str = AI_LABEL_BN


def format_gemini_failure_message(
    failure: GeminiFailure | None,
    lang: str = "en",
    *,
    model: str = "",
) -> str:
    """Format a clear localized BN/EN admin message naming the exact Gemini failure category."""
    norm = normalize_lang(lang)
    if failure is None:
        return t(norm, "gemini_err_unknown")

    eff_model = failure.model or model or DEFAULT_GEMINI_MODEL
    status_str = str(failure.http_status) if failure.http_status is not None else "?"
    cat = failure.category

    if cat == "not_configured":
        return t(norm, "gemini_err_not_configured")
    if cat == "auth_invalid":
        return t(norm, "gemini_err_auth_invalid", status=status_str)
    if cat == "model_not_found":
        return t(norm, "gemini_err_model_not_found", model=eff_model, status=status_str)
    if cat == "quota_rate_limit":
        return t(norm, "gemini_err_quota", status=status_str)
    if cat == "timeout_network":
        return t(norm, "gemini_err_timeout_network")
    if cat == "schema_validation":
        return t(norm, "gemini_err_schema")
    if cat == "numbers_unverified":
        return t(norm, "gemini_err_numbers_unverified")
    if cat in ("bad_request", "server_error"):
        return t(norm, "gemini_err_http", status=status_str, model=eff_model)
    return t(norm, "gemini_err_unknown")


def _extract_google_error_info(resp: httpx.Response) -> tuple[str | None, str | None]:
    """Extract (google_status, google_message) from a Gemini error response safely."""
    try:
        body = resp.json()
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                g_status = str(err.get("status") or "").strip() or None
                g_msg = str(err.get("message") or "").strip() or None
                return g_status, g_msg
    except Exception:  # noqa: BLE001
        pass
    raw = (resp.text or "").strip()
    return None, (raw[:300] if raw else None)


def _classify_http_failure(
    status_code: int, google_status: str | None, google_message: str | None
) -> tuple[str, str, str]:
    """Map HTTP status + Google error body -> (category, error_type, severity)."""
    g_stat_u = (google_status or "").upper()
    g_msg_l = (google_message or "").lower()

    if status_code == 429 or g_stat_u == "RESOURCE_EXHAUSTED" or "quota" in g_msg_l or "rate limit" in g_msg_l:
        return "quota_rate_limit", "GeminiQuotaRateLimit", "WARNING"
    if status_code == 404 or g_stat_u == "NOT_FOUND" or (
        "model" in g_msg_l and ("not found" in g_msg_l or "not supported" in g_msg_l)
    ):
        return "model_not_found", "GeminiModelNotFound", "ERROR"
    if (
        status_code in (401, 403)
        or g_stat_u in ("UNAUTHENTICATED", "PERMISSION_DENIED")
        or "api key" in g_msg_l
        or "api_key" in g_msg_l
    ):
        return "auth_invalid", "GeminiAuthError", "ERROR"
    if status_code == 400 or g_stat_u == "INVALID_ARGUMENT":
        return "bad_request", "GeminiBadRequest", "ERROR"
    if 500 <= status_code <= 599:
        return "server_error", "GeminiServerError", "ERROR"
    return "server_error", f"GeminiHTTP{status_code}", "ERROR"


def _normalize_number_token(num_str: str) -> str:
    cleaned = num_str.replace(",", "").strip()
    if "." in cleaned:
        cleaned = cleaned.rstrip("0").rstrip(".")
    return cleaned or "0"


def _extract_normalized_numbers(text: str) -> set[str]:
    ascii_text = (text or "").translate(_BN_TO_ASCII_DIGITS)
    return {_normalize_number_token(m.group(0)) for m in _NUMBER_RE.finditer(ascii_text)}


def build_verified_source_facts(
    event: dict[str, Any], detail_en: dict[str, Any]
) -> dict[str, Any]:
    """Collect ONLY verified, deterministic event fields to feed Gemini (zero secrets/PII)."""
    extra = dict(detail_en.get("extra_json") or {})
    # Exclude volatile/internal/AI metadata so hash & prompt stay deterministic
    excluded_extra_keys = {
        "leaderboard_after_1000",
        "leaderboard_resource_id",
        "leaderboard_resource_id_verified",
        "leaderboard_resource_id_set_at",
        "join_guide_text",
        "join_guide_meta",
        "bn_translation_pending",
        "bn_translation_meta",
        "landing_url",
    }
    clean_extra = {
        k: v
        for k, v in extra.items()
        if k not in excluded_extra_keys and v not in (None, "", [], {})
    }
    start_at = event.get("start_at")
    end_at = event.get("end_at")
    return {
        "event_type": str(event.get("event_type") or ""),
        "status": str(event.get("status") or ""),
        "title": str(detail_en.get("title") or ""),
        "short_title": str(detail_en.get("short_title") or ""),
        "prize_pool_text": str(event.get("prize_pool_text") or ""),
        "start_utc": start_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if isinstance(start_at, datetime)
        else str(start_at or ""),
        "end_utc": end_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if isinstance(end_at, datetime)
        else str(end_at or ""),
        "how_to_join": str(detail_en.get("how_to_join") or ""),
        "reward_text": str(detail_en.get("reward_text") or ""),
        "rank_table": list(detail_en.get("rank_table_json") or [])[:12],
        "rules": clean_extra,
    }


def extract_translatable_en_fields(detail_en: dict[str, Any]) -> dict[str, str]:
    """Extract ALL user-facing translatable text fields from an EN event_details row."""
    out: dict[str, str] = {}
    for top_key in ("title", "short_title", "how_to_join", "reward_text"):
        val = detail_en.get(top_key)
        if isinstance(val, str) and val.strip():
            out[top_key] = val.strip()

    extra = detail_en.get("extra_json") or {}
    if isinstance(extra, dict):
        for k in TRANSLATABLE_EXTRA_TEXT_FIELDS:
            val = extra.get(k)
            if isinstance(val, str) and val.strip():
                out[f"extra.{k}"] = val.strip()

        quests = extra.get("quests") or []
        if isinstance(quests, list):
            for idx, q in enumerate(quests):
                if isinstance(q, dict):
                    act = str(q.get("action") or "").strip()
                    ver = str(q.get("verification") or "").strip()
                    if act:
                        out[f"extra.quest.{idx}.action"] = act
                    if ver:
                        out[f"extra.quest.{idx}.verification"] = ver
                elif isinstance(q, str) and q.strip():
                    out[f"extra.quest.{idx}"] = q.strip()

        rounds_sched = extra.get("rounds_schedule") or []
        if isinstance(rounds_sched, list):
            for idx, r in enumerate(rounds_sched):
                if isinstance(r, dict):
                    r_name = str(r.get("name") or "").strip()
                    if r_name:
                        out[f"extra.round_sched.{idx}.name"] = r_name
    return out


def compute_bn_translation_source_hash(
    event: dict[str, Any], detail_en: dict[str, Any]
) -> str:
    """Deterministic SHA256 hash over all translatable EN fields of an event."""
    fields = extract_translatable_en_fields(detail_en)
    payload = {
        "event_type": str(event.get("event_type") or ""),
        "fields": fields,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _extract_mandatory_tokens(
    en_text: str, extra_required_tokens: set[str] | None = None
) -> set[str]:
    """Identify uppercase token symbols in EN text that must remain verbatim in BN."""
    found: set[str] = set()
    for m in _TICKER_RE.finditer(en_text):
        tok = m.group(0)
        if tok not in _NON_TOKEN_UPPER_WORDS:
            found.add(tok)
    if extra_required_tokens:
        for req in extra_required_tokens:
            cleaned = (req or "").strip()
            if cleaned and re.search(rf"\b{re.escape(cleaned)}\b", en_text):
                found.add(cleaned)
    return found


def validate_bn_translation_field(
    en_text: str,
    bn_text: str,
    *,
    field_name: str = "",
    required_tokens: set[str] | None = None,
) -> tuple[bool, list[str]]:
    """Strictly validate one translated BN field against its EN source.

    Enforces:
      - Non-empty, non-truncated, sane length ratio
      - Exact normalized numbers set match (ASCII or BN digits normalized)
      - Exact percentages match
      - Exact dates / times match
      - Exact trading pairs match
      - Mandatory token symbols preserved
      - Exact URLs preserved (no altered or invented URLs)
      - Zero forbidden profit-promise phrases
    """
    reasons: list[str] = []
    src = (en_text or "").strip()
    dst = (bn_text or "").strip()
    prefix = f"{field_name}:" if field_name else ""

    if not dst:
        return False, [f"{prefix}empty_output"]

    # Sane length check (prevents silent truncation or hallucinated essays)
    if len(src) >= 16 and len(dst) < max(4, int(len(src) * 0.25)):
        reasons.append(f"{prefix}truncated_too_short")
    max_len = max(250, int(len(src) * 4.5))
    if len(dst) > max_len:
        reasons.append(f"{prefix}excessive_length")

    if _FORBIDDEN_PROMISE_RE.search(dst):
        reasons.append(f"{prefix}forbidden_profit_promise")

    dst_ascii_digits = dst.translate(_BN_TO_ASCII_DIGITS)

    # 1. Exact numbers match
    src_nums = _extract_normalized_numbers(src)
    dst_nums = _extract_normalized_numbers(dst_ascii_digits)
    if src_nums != dst_nums:
        missing_n = sorted(src_nums - dst_nums)
        extra_n = sorted(dst_nums - src_nums)
        reasons.append(f"{prefix}number_mismatch(missing={missing_n[:4]},extra={extra_n[:4]})")

    # 2. Exact percentages match
    src_pcts = {_normalize_number_token(m.group(0)[:-1]) for m in _PERCENT_RE.finditer(src)}
    dst_pcts = {_normalize_number_token(m.group(0)[:-1]) for m in _PERCENT_RE.finditer(dst_ascii_digits)}
    if src_pcts != dst_pcts:
        reasons.append(f"{prefix}percent_mismatch")

    # 3. Exact ISO dates, short dates, and HH:MM times
    for d in {m.group(0) for m in _DATE_RE.finditer(src)}:
        if d not in dst_ascii_digits:
            reasons.append(f"{prefix}missing_date({d})")
    for sd in {m.group(0) for m in _SHORT_DATE_RE.finditer(src)}:
        if sd.lower() not in dst_ascii_digits.lower():
            reasons.append(f"{prefix}missing_short_date({sd})")
    for tm in {m.group(0) for m in _TIME_RE.finditer(src)}:
        if tm not in dst_ascii_digits:
            reasons.append(f"{prefix}missing_time({tm})")

    # 4. Exact trading pairs match
    src_pairs = {m.group(0).upper() for m in _PAIR_RE.finditer(src)}
    dst_pairs = {m.group(0).upper() for m in _PAIR_RE.finditer(dst)}
    if src_pairs != dst_pairs:
        reasons.append(f"{prefix}pair_mismatch")

    # 5. Mandatory token symbols preserved
    for tok in sorted(_extract_mandatory_tokens(src, required_tokens)):
        if tok not in dst:
            reasons.append(f"{prefix}missing_token({tok})")

    # 6. Exact URLs match (no changed or invented URLs)
    src_urls = {m.group(0).rstrip(".,);]") for m in _URL_RE.finditer(src)}
    dst_urls = {m.group(0).rstrip(".,);]") for m in _URL_RE.finditer(dst)}
    if src_urls != dst_urls:
        reasons.append(f"{prefix}url_mismatch")

    return len(reasons) == 0, reasons


def validate_join_guide_text_numbers(
    guide_text: str,
    event: dict[str, Any],
    detail_en: dict[str, Any],
) -> tuple[bool, list[str]]:
    """Verify a stored or generated join guide's dates & numbers match current verified event data.

    Catches stale auto guides (e.g. old 2026-12-12/13 dates after RWA repair) and rejects any
    generated guide whose dates/amounts contradict event fields.
    """
    from bot.formatting import format_utc_dhaka

    raw_txt = (guide_text or "").strip()
    if not raw_txt:
        return True, []

    reasons: list[str] = []
    facts = build_verified_source_facts(event, detail_en)
    facts_blob = json.dumps(facts, ensure_ascii=False, default=str)
    s_at = event.get("start_at")
    e_at = event.get("end_at")
    extra_time_blob = (
        f" {format_utc_dhaka(s_at, 'en')} {format_utc_dhaka(e_at, 'en')} "
        f"{format_utc_dhaka(s_at, 'bn')} {format_utc_dhaka(e_at, 'bn')} "
    )
    # Include both UTC and Asia/Dhaka YYYY-MM-DD dates for start_at / end_at
    from zoneinfo import ZoneInfo

    dhaka_tz = ZoneInfo("Asia/Dhaka")
    allowed_iso_dates: set[str] = {m.group(0)[:10] for m in _DATE_RE.finditer(facts_blob)}
    for dt_val in (s_at, e_at):
        if isinstance(dt_val, datetime):
            utc_d = dt_val.replace(tzinfo=timezone.utc) if dt_val.tzinfo is None else dt_val.astimezone(timezone.utc)
            allowed_iso_dates.add(utc_d.strftime("%Y-%m-%d"))
            allowed_iso_dates.add(utc_d.astimezone(dhaka_tz).strftime("%Y-%m-%d"))

    allowed_blob = facts_blob + extra_time_blob + " " + " ".join(sorted(allowed_iso_dates))
    allowed_numbers = _extract_normalized_numbers(allowed_blob)
    etype = str(event.get("event_type") or "")
    if etype == "spot_tournament":
        allowed_numbers.update({"1", "1000"})
    elif etype == "alpha_points":
        allowed_numbers.update({"1", "2", "15", "24", "23", "59", "100"})
    elif etype == "alpha_trading":
        allowed_numbers.update({"1", "2", "14"})

    ascii_txt = raw_txt.translate(_BN_TO_ASCII_DIGITS)
    for iso_d in sorted({m.group(0)[:10] for m in _DATE_RE.finditer(ascii_txt)}):
        if allowed_iso_dates and iso_d not in allowed_iso_dates:
            reasons.append(f"mismatched_date({iso_d})")

    found_nums = _extract_normalized_numbers(ascii_txt)
    for num in sorted(found_nums):
        # Allow small step-list integers 1..9; verify all larger/decimal numbers against event facts
        if num in {"0", "1", "2", "3", "4", "5", "6", "7", "8", "9"}:
            continue
        if num not in allowed_numbers:
            reasons.append(f"mismatched_number({num})")
            if len(reasons) >= 6:
                break

    return len(reasons) == 0, reasons


def compute_join_guide_source_hash(
    event: dict[str, Any], detail_en: dict[str, Any]
) -> str:
    """Deterministic SHA256 hash of verified EN source fields for caching & change detection."""
    facts = build_verified_source_facts(event, detail_en)
    raw = json.dumps(facts, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def format_join_guide_section(
    guide: _JoinGuideLangSchema,
    event: dict[str, Any],
    lang: str,
) -> str:
    """Format the 5-part compact user-friendly 'How to Join & Earn' explanation (deterministic deadline)."""
    from bot.formatting import format_utc_dhaka

    norm = normalize_lang(lang)
    lines: list[str] = []
    if norm == "bn":
        lines.append(f"📌 কী ইভেন্ট: {guide.what_is_it.strip()}")
        lines.append("🪜 কীভাবে অংশ নেবেন:")
        for idx, step in enumerate(guide.steps[:5], start=1):
            clean_step = re.sub(r"^\s*[\d০-৯]+[.)।:\-]\s*", "", step.strip())
            lines.append(f"  {idx}. {clean_step}")
        lines.append(f"🎁 রিওয়ার্ড কীভাবে পাবেন: {guide.how_reward_works.strip()}")
        if guide.warnings:
            lines.append("⚠️ জরুরি সতর্কতা:")
            for w in guide.warnings[:4]:
                lines.append(f"  • {w.strip()}")
        lines.append(f"⏰ শেষ সময়: {format_utc_dhaka(event.get('end_at'), 'bn')}")
    else:
        lines.append(f"📌 What it is: {guide.what_is_it.strip()}")
        lines.append("🪜 How to join:")
        for idx, step in enumerate(guide.steps[:5], start=1):
            clean_step = re.sub(r"^\s*\d+[.):\-]\s*", "", step.strip())
            lines.append(f"  {idx}. {clean_step}")
        lines.append(f"🎁 How rewards work: {guide.how_reward_works.strip()}")
        if guide.warnings:
            lines.append("⚠️ Important warnings:")
            for w in guide.warnings[:4]:
                lines.append(f"  • {w.strip()}")
        lines.append(f"⏰ Deadline: {format_utc_dhaka(event.get('end_at'), 'en')}")
    return "\n".join(lines)


def validate_join_guide_bundle(
    bundle: _JoinGuideBundleSchema,
    event: dict[str, Any],
    detail_en: dict[str, Any],
) -> tuple[bool, list[str]]:
    """Strictly validate Gemini's BN + EN join guide against verified source facts.

    Rejects:
      - Forbidden profit promises ('guaranteed', 'risk-free', 'নিশ্চিত লাভ', etc.)
      - Any altered or invented number not present in verified source facts
      - Any invented trading pair not present in verified source facts
      - Invented join conditions/steps not grounded in source (referral, futures, staking, etc.)
      - Category contradictions (e.g. telling Alpha Trading users that selling counts)
      - Excessively long text exceeding compact bounds
    """
    from bot.formatting import format_utc_dhaka

    reasons: list[str] = []
    facts = build_verified_source_facts(event, detail_en)
    facts_blob = json.dumps(facts, ensure_ascii=False, default=str)
    # Include both UTC and Dhaka formatted timestamps as allowed date/time numbers
    extra_time_blob = (
        f" {format_utc_dhaka(event.get('start_at'), 'en')} "
        f"{format_utc_dhaka(event.get('end_at'), 'en')} "
    )
    allowed_blob = facts_blob + extra_time_blob
    allowed_lower = allowed_blob.lower()
    allowed_numbers = _extract_normalized_numbers(allowed_blob)
    # Standard structural numbers intrinsic to Binance rules / step explanations
    etype = str(event.get("event_type") or "")
    if etype == "spot_tournament":
        allowed_numbers.update({"1", "1000"})
    elif etype == "alpha_points":
        allowed_numbers.update({"1", "2", "15", "24", "23", "59", "100"})
    elif etype == "alpha_trading":
        allowed_numbers.update({"1", "2", "14"})

    allowed_pairs = {m.group(0).upper() for m in _PAIR_RE.finditer(facts_blob)}
    # Also include explicit pairs from rules
    raw_pairs = (facts.get("rules") or {}).get("pairs")
    if isinstance(raw_pairs, list):
        for p in raw_pairs:
            allowed_pairs.add(str(p).strip().upper())

    for lang_key, guide in (("en", bundle.en), ("bn", bundle.bn)):
        all_parts = [
            guide.what_is_it,
            *guide.steps,
            guide.how_reward_works,
            *guide.warnings,
        ]
        joined = "\n".join(all_parts)

        # 1. Forbidden profit/guarantee promises
        m_prom = _FORBIDDEN_PROMISE_RE.search(joined)
        if m_prom:
            reasons.append(f"{lang_key}:forbidden_promise:{m_prom.group(0)}")

        # 2. Length bounds
        if not guide.steps or len(guide.steps) > 5:
            reasons.append(f"{lang_key}:invalid_step_count:{len(guide.steps)}")
        if any(not s.strip() or len(s.strip()) > 240 for s in guide.steps):
            reasons.append(f"{lang_key}:step_length_out_of_bounds")
        rendered = format_join_guide_section(guide, event, lang_key)
        if len(rendered) > MAX_JOIN_GUIDE_LENGTH:
            reasons.append(f"{lang_key}:too_long:{len(rendered)}")

        # 3. Every number in explanation must come from verified source facts
        # Strip leading step numbers if model accidentally put "1. ..." inside a step
        cleaned_parts = [
            re.sub(r"^\s*[\d০-৯]+[.)।:\-]\s*", "", p) for p in all_parts
        ]
        cand_nums = _extract_normalized_numbers("\n".join(cleaned_parts))
        unverified_nums = sorted(cand_nums - allowed_numbers)
        if unverified_nums:
            reasons.append(f"{lang_key}:unverified_numbers:{','.join(unverified_nums[:5])}")

        # 4. No invented trading pairs
        cand_pairs = {m.group(0).upper() for m in _PAIR_RE.finditer(joined)}
        invented_pairs = sorted(cand_pairs - allowed_pairs)
        if invented_pairs:
            reasons.append(f"{lang_key}:invented_pairs:{','.join(invented_pairs[:4])}")

        # 5. No invented join steps/conditions ungrounded in source
        for cond_name, pat, required_src_tokens in _INVENTED_CONDITION_PATTERNS:
            if pat.search(joined) and not any(tok in allowed_lower for tok in required_src_tokens):
                reasons.append(f"{lang_key}:{cond_name}")

        # 6. Category contradiction guard for Alpha Trading (purchases only!)
        if etype == "alpha_trading":
            if re.search(
                r"\b(?:buy\s+and\s+sell\s+volume\s+count|selling\s+also\s+counts)\b|বিক্রি\s*করলেও\s*ভলিউম",
                joined,
                re.IGNORECASE,
            ):
                reasons.append(f"{lang_key}:alpha_trading_sell_contradiction")

    return len(reasons) == 0, reasons


def _all_numbers_present_in_source(candidate_text: str | None, source_numbers: set[str]) -> bool:
    """Every numeric value in a Gemini-suggested field MUST exist verbatim in the source text."""
    if not candidate_text:
        return True
    cand_nums = _extract_normalized_numbers(candidate_text)
    return cand_nums.issubset(source_numbers)


def verify_draft_against_source(
    draft: _FieldDraftSchema, source_text: str
) -> GeminiFieldDraft:
    """Verify every Gemini-extracted number, date, and trading pair against raw source text.

    Any unverified/hallucinated value is DISCARDED and recorded in `discarded_unverified`.
    """
    src = source_text or ""
    src_lower = src.lower()
    src_numbers = _extract_normalized_numbers(src)
    discarded: list[str] = []

    out = GeminiFieldDraft()

    # Title: accept only if all numbers in suggested title exist in source
    if draft.title and draft.title.strip():
        if _all_numbers_present_in_source(draft.title, src_numbers):
            out.title = draft.title.strip()
        else:
            discarded.append("title:unverified_number")

    # Dates: YYYY-MM-DD (and HH:MM if given) MUST appear in source text
    for field_name in ("period_start_utc", "period_end_utc"):
        raw_dt = getattr(draft, field_name)
        if raw_dt and raw_dt.strip():
            clean_dt = raw_dt.strip().replace("UTC", "").replace("(UTC)", "").strip()
            m_dt = _DATE_RE.search(clean_dt)
            if m_dt and m_dt.group(0) in src:
                setattr(out, field_name, f"{m_dt.group(0)} UTC")
            else:
                discarded.append(f"{field_name}:unverified_date")

    # Pairs: each trading pair MUST appear case-insensitively in source text
    verified_pairs: list[str] = []
    for pair in draft.pairs:
        p_clean = str(pair).strip().upper()
        if p_clean and p_clean.lower() in src_lower and p_clean not in verified_pairs:
            verified_pairs.append(p_clean)
        elif p_clean:
            discarded.append(f"pair:{p_clean}:unverified")
    out.pairs = verified_pairs

    # Prize pool wording: all numbers AND token symbol MUST appear in source text
    if draft.prize_pool_text and draft.prize_pool_text.strip():
        pool = draft.prize_pool_text.strip()
        pool_nums = _extract_normalized_numbers(pool)
        toks = re.findall(r"\b[A-Za-z]{2,12}\b", pool)
        if (
            pool_nums
            and pool_nums.issubset(src_numbers)
            and all(tok.lower() in src_lower for tok in toks)
        ):
            out.prize_pool_text = pool
        else:
            discarded.append("prize_pool_text:unverified_number_or_token")

    # Minimum volume: all numbers MUST exist in source text
    if draft.min_volume and draft.min_volume.strip():
        mv = draft.min_volume.strip()
        mv_nums = _extract_normalized_numbers(mv)
        if mv_nums and mv_nums.issubset(src_numbers):
            out.min_volume = mv
        else:
            discarded.append("min_volume:unverified_number")

    out.discarded_unverified = discarded
    return out


DEFAULT_MODEL_UNAVAILABLE_COOLDOWN_SECONDS = 3600.0
GEMINI_RATE_LIMIT_COOLDOWN_SECONDS = 900.0
GEMINI_DAILY_FALLBACK_COOLDOWN_SECONDS = 3600.0
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


def _seconds_until_pacific_midnight(now_utc: datetime | None = None) -> float:
    now_pt = (now_utc or datetime.now(timezone.utc)).astimezone(PACIFIC_TZ)
    next_mid = (now_pt + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    return max(60.0, (next_mid - now_pt).total_seconds())


@dataclass
class GeminiSlotState:
    """In-memory health/cooldown state for one Gemini API key slot (1..5). Never stores raw key in repr."""

    slot: int
    configured: bool
    _key: str = field(default="", repr=False)
    status: str = "healthy"  # healthy | cooling | dead | unconfigured
    cooldown_until: float = 0.0
    cooldown_reason: str = ""
    consecutive_failures: int = 0
    last_error_class: str | None = None
    last_success_at: datetime | None = None
    last_error_at: datetime | None = None
    calls_today: int = 0
    quota_day: str = field(default_factory=lambda: datetime.now(PACIFIC_TZ).strftime("%Y-%m-%d"))

    def ensure_day(self) -> None:
        today = datetime.now(PACIFIC_TZ).strftime("%Y-%m-%d")
        if today != self.quota_day:
            self.quota_day = today
            self.calls_today = 0

    def is_available(self, now_m: float) -> bool:
        if not self.configured or not self._key or self.status == "dead":
            return False
        if self.status == "cooling" and now_m < self.cooldown_until:
            return False
        if self.status == "cooling" and now_m >= self.cooldown_until:
            self.status = "healthy"
            self.cooldown_reason = ""
        return True

    def public_summary(self, now_m: float | None = None) -> dict[str, Any]:
        nm = time.monotonic() if now_m is None else now_m
        self.ensure_day()
        eff_status = self.status
        rem_s = 0
        if self.status == "cooling":
            if nm < self.cooldown_until:
                rem_s = int(max(1, self.cooldown_until - nm))
            else:
                eff_status = "healthy"
        return {
            "slot": self.slot,
            "configured": self.configured,
            "status": eff_status if self.configured else "unconfigured",
            "cooldown_seconds_remaining": rem_s,
            "last_error_class": self.last_error_class,
            "last_success_at": self.last_success_at,
            "last_error_at": self.last_error_at,
            "calls_today": self.calls_today,
        }


class GeminiKeyPool:
    """Automatic 1..5 key rotation pool across separate Google Cloud accounts/projects.

    IMPORTANT QUOTA TRUTH (Section 9.3): Gemini API rate and daily quotas apply PER GOOGLE CLOUD
    PROJECT, not per API key string. Multiple keys created inside one project share one quota and
    rotating between them gains zero extra capacity; only keys from separate accounts/projects add
    capacity. Rotation works safely with 1 key, 5 same-project keys, or 5 separate-project keys.
    """

    def __init__(self, key_slots: dict[int, str] | list[str] | tuple[str, ...] | None = None) -> None:
        self._slots: dict[int, GeminiSlotState] = {}
        self.last_healthy_slot: int | None = None
        self.rotations_today: int = 0
        self.rotations_day: str = datetime.now(PACIFIC_TZ).strftime("%Y-%m-%d")
        if isinstance(key_slots, dict):
            for s in sorted(key_slots):
                cleaned = str(key_slots[s] or "").strip()
                if cleaned:
                    self._slots[int(s)] = GeminiSlotState(slot=int(s), configured=True, _key=cleaned)
        elif key_slots:
            for idx, val in enumerate(key_slots, start=1):
                cleaned = str(val or "").strip()
                if cleaned:
                    self._slots[idx] = GeminiSlotState(slot=idx, configured=True, _key=cleaned)
        if self._slots:
            self.last_healthy_slot = min(self._slots)

    def raw_keys(self) -> list[str]:
        return [st._key for st in self._slots.values() if st._key]

    @property
    def configured_count(self) -> int:
        return len(self._slots)

    def candidate_slots(self, now_m: float | None = None) -> list[GeminiSlotState]:
        nm = time.monotonic() if now_m is None else now_m
        ordered_ids = sorted(self._slots)
        if not ordered_ids:
            return []
        if self.last_healthy_slot in self._slots:
            pos = ordered_ids.index(self.last_healthy_slot)
            ordered_ids = ordered_ids[pos:] + ordered_ids[:pos]
        return [self._slots[sid] for sid in ordered_ids if self._slots[sid].is_available(nm)]

    def first_active_key(self) -> str:
        cands = self.candidate_slots()
        if cands:
            return cands[0]._key
        for sid in sorted(self._slots):
            if self._slots[sid]._key:
                return self._slots[sid]._key
        return ""

    def record_success(self, slot_num: int) -> None:
        st = self._slots.get(slot_num)
        if st is None:
            return
        st.ensure_day()
        st.consecutive_failures = 0
        st.status = "healthy"
        st.cooldown_until = 0.0
        st.cooldown_reason = ""
        st.last_error_class = None
        st.last_success_at = datetime.now(timezone.utc)
        self.last_healthy_slot = slot_num

    def record_rotation(self) -> None:
        today = datetime.now(PACIFIC_TZ).strftime("%Y-%m-%d")
        if today != self.rotations_day:
            self.rotations_day = today
            self.rotations_today = 0
        self.rotations_today += 1

    def record_rate_limit(self, slot_num: int, google_message: str | None = None, retry_after_s: float = 0.0) -> None:
        st = self._slots.get(slot_num)
        if st is None:
            return
        msg_l = (google_message or "").lower()
        if any(tok in msg_l for tok in ("per day", "daily", "rpd", "day limit")):
            cd = _seconds_until_pacific_midnight()
            reason = "daily_quota"
        elif "quota" in msg_l and "minute" not in msg_l and "rpm" not in msg_l:
            cd = GEMINI_DAILY_FALLBACK_COOLDOWN_SECONDS
            reason = "quota_60m"
        else:
            cd = GEMINI_RATE_LIMIT_COOLDOWN_SECONDS
            reason = "rate_limit_15m"
        cd = max(float(cd), min(86400.0, float(retry_after_s or 0.0)))
        st.status = "cooling"
        st.cooldown_until = time.monotonic() + cd
        st.cooldown_reason = reason
        st.consecutive_failures += 1
        st.last_error_class = "quota_rate_limit"
        st.last_error_at = datetime.now(timezone.utc)

    def record_dead(self, slot_num: int, err_class: str = "auth_invalid") -> None:
        st = self._slots.get(slot_num)
        if st is None:
            return
        st.status = "dead"
        st.cooldown_until = 0.0
        st.cooldown_reason = err_class
        st.consecutive_failures += 1
        st.last_error_class = err_class
        st.last_error_at = datetime.now(timezone.utc)

    def record_transient_failure(self, slot_num: int, err_class: str) -> None:
        st = self._slots.get(slot_num)
        if st is None:
            return
        st.consecutive_failures += 1
        st.last_error_class = err_class
        st.last_error_at = datetime.now(timezone.utc)

    def slot_statuses(self) -> list[dict[str, Any]]:
        nm = time.monotonic()
        return [
            self._slots[s].public_summary(nm)
            if s in self._slots
            else GeminiSlotState(slot=s, configured=False).public_summary(nm)
            for s in range(1, 6)
        ]


class GeminiAdvisor:
    """Optional guarded Gemini API helper with 1..5 key rotation (OFF unless keys configured)."""

    def __init__(
        self,
        api_key: str = "",
        *,
        api_keys: dict[int, str] | list[str] | tuple[str, ...] | None = None,
        model: str = DEFAULT_GEMINI_MODEL,
        redactor: ErrorSecretRedactor | None = None,
        db: Any | None = None,
        error_log: Any | None = None,
        timeout: float = 20.0,
        max_retries: int = 1,
        cache_ttl: float = 1800.0,
        max_cache_entries: int = 256,
        daily_quota_limit: int = DEFAULT_GEMINI_DAILY_QUOTA,
        model_unavailable_cooldown_seconds: float = DEFAULT_MODEL_UNAVAILABLE_COOLDOWN_SECONDS,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        slots_input: dict[int, str] | list[str] | tuple[str, ...] = {}
        if api_keys:
            slots_input = api_keys
        elif (api_key or "").strip():
            slots_input = {1: (api_key or "").strip()}
        self.key_pool = GeminiKeyPool(slots_input)
        self._api_key = self.key_pool.first_active_key()
        self._model = (model or DEFAULT_GEMINI_MODEL).strip()
        all_secrets = self.key_pool.raw_keys()
        if redactor is not None:
            for rk in all_secrets:
                if hasattr(redactor, "add_secrets"):
                    redactor.add_secrets([rk])
            self._redactor = redactor
        else:
            self._redactor = ErrorSecretRedactor(all_secrets)
        self._db = db
        self.error_log = error_log
        self._timeout = timeout
        self._max_retries = max(0, min(max_retries, 1))
        self._cache_ttl = cache_ttl
        self._max_cache_entries = max_cache_entries
        self._daily_quota_limit = max(1, int(daily_quota_limit))
        self._model_unavailable_cooldown_seconds = max(
            60.0, float(model_unavailable_cooldown_seconds)
        )
        self._calls_today: int = 0
        self._quota_day: str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self._rate_limit_backoff_until: float = 0.0
        self._rate_limit_streak: int = 0
        self._last_rate_limit_info: tuple[str | None, str | None] = (
            "RESOURCE_EXHAUSTED",
            "Gemini rate-limit backoff active",
        )
        self._model_unavailable_until: float = 0.0
        self._last_model_unavailable_info: tuple[str | None, str | None] = (
            "NOT_FOUND",
            "Gemini model unavailable (cooldown active)",
        )
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
        )
        self.last_failure: GeminiFailure | None = None
        self._last_failure_by_feature: dict[str, GeminiFailure] = {}
        self.last_success_at: datetime | None = None
        self.last_error_at: datetime | None = None
        self.last_usage_tokens: dict[str, int] = {"input_tokens": 0, "output_tokens": 0}
        self._advisor_concurrency_sem: asyncio.Semaphore | None = None
        self._advisor_concurrency_loop: Any | None = None

    @property
    def calls_today(self) -> int:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today != self._quota_day:
            self._quota_day = today
            self._calls_today = 0
        return self._calls_today

    def quota_remaining(self) -> int:
        return max(0, self._daily_quota_limit - self.calls_today)

    def rate_limit_backoff_remaining(self) -> float:
        return max(0.0, self._rate_limit_backoff_until - time.monotonic())

    def model_unavailable_remaining(self) -> float:
        """Seconds remaining in model_not_found cooldown (prevents retry loops across events)."""
        return max(0.0, self._model_unavailable_until - time.monotonic())

    @property
    def enabled(self) -> bool:
        return bool(self.key_pool.configured_count > 0 or self._api_key)

    @property
    def keys_configured(self) -> int:
        return max(self.key_pool.configured_count, 1 if self._api_key else 0)

    @property
    def model(self) -> str:
        return self._model

    def slot_statuses(self) -> list[dict[str, Any]]:
        return self.key_pool.slot_statuses()

    def get_advisor_concurrency_sem(self, limit: int = 4) -> asyncio.Semaphore:
        cur_loop = asyncio.get_running_loop()
        if self._advisor_concurrency_sem is None or self._advisor_concurrency_loop is not cur_loop:
            self._advisor_concurrency_sem = asyncio.Semaphore(max(1, int(limit)))
            self._advisor_concurrency_loop = cur_loop
        return self._advisor_concurrency_sem

    def get_last_failure(self, feature: str | None = None) -> GeminiFailure | None:
        if feature and feature in self._last_failure_by_feature:
            return self._last_failure_by_feature[feature]
        return self.last_failure

    def status_summary(self) -> dict[str, Any]:
        """Secret-free status snapshot for /healthz, Error Logs header, Admin Panel, and .txt exports."""
        return {
            "configured": self.enabled,
            "keys_configured": self.keys_configured,
            "rotations_today": self.key_pool.rotations_today,
            "slots": self.key_pool.slot_statuses(),
            "model": self._model,
            "last_success_at": self.last_success_at,
            "last_error_at": self.last_error_at,
            "last_error_category": (
                self.last_failure.category if self.last_failure is not None else None
            ),
            "model_unavailable": self.model_unavailable_remaining() > 0,
        }

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def sanitize_for_gemini(self, text: str) -> str:
        """Redact all configured secrets, tokens, DB passwords, owner ID, emails, and user IDs before sending."""
        out = self._redactor.redact(text or "")
        out = _EMAIL_RE.sub("[REDACTED_EMAIL]", out)
        out = _TG_USER_ID_RE.sub("[REDACTED_USER_ID]", out)
        return out

    def _endpoint_url(self) -> str:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", self._model or ""):
            raise ValueError(f"Invalid Gemini model identifier: {self._model!r}")
        url = f"{GEMINI_API_BASE}/{self._model}:generateContent"
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname != "generativelanguage.googleapis.com":
            raise ValueError("Invalid Gemini endpoint host")
        return url

    async def _audit(
        self,
        action: str,
        details: dict[str, Any],
        *,
        admin_id: int = 0,
        event_id: str | None = None,
    ) -> None:
        if self._db is None or not hasattr(self._db, "log_audit"):
            return
        try:
            await self._db.log_audit(admin_id, action, event_id, details)
        except Exception:  # noqa: BLE001
            pass

    async def _record_failure(
        self,
        *,
        feature: str,
        category: str,
        error_type: str,
        severity: str,
        http_status: int | None = None,
        google_status: str | None = None,
        google_message: str | None = None,
        duration_ms: int = 0,
        retry_count: int = 0,
        exc: BaseException | None = None,
        event_id: str | None = None,
        log_to_error_db: bool = True,
    ) -> GeminiFailure:
        safe_g_msg = self._redactor.redact(google_message or "")[:400] or None
        safe_g_stat = self._redactor.redact(google_status or "")[:80] or None
        now = datetime.now(timezone.utc)
        failure = GeminiFailure(
            category=category,
            feature=feature,
            model=self._model,
            error_type=error_type,
            http_status=http_status,
            google_status=safe_g_stat,
            google_message=safe_g_msg,
            duration_ms=duration_ms,
            retry_count=retry_count,
            occurred_at=now,
        )
        self.last_failure = failure
        self._last_failure_by_feature[feature] = failure
        self.last_error_at = now

        parts = [
            f"feature={feature}",
            f"model={self._model}",
            f"category={category}",
        ]
        if http_status is not None:
            parts.append(f"http={http_status}")
        if safe_g_stat:
            parts.append(f"google_status={safe_g_stat}")
        if safe_g_msg:
            parts.append(f"detail={safe_g_msg}")
        parts.append(f"duration={duration_ms}ms")
        parts.append(f"retries={retry_count}")
        msg = " | ".join(parts)

        if log_to_error_db and self.error_log is not None:
            try:
                await self.error_log.log(
                    severity=severity,
                    component="gemini",
                    error_type=error_type,
                    message=msg,
                    exc=exc,
                    event_id=event_id,
                    bot_action=f"non-blocking; returned fallback for AI {feature}",
                    retry_count=retry_count,
                )
            except Exception as log_exc:  # noqa: BLE001
                logger.warning(
                    "Failed writing Gemini error log: %s",
                    self._redactor.redact(str(log_exc)),
                )
        else:
            logger.warning("Gemini failure (%s): %s", error_type, msg)
        return failure

    async def record_not_configured(
        self, feature: str, *, event_id: str | None = None
    ) -> GeminiFailure:
        """Record an explicit admin attempt when GEMINI_API_KEY is not configured."""
        return await self._record_failure(
            feature=feature,
            category="not_configured",
            error_type="GeminiNotConfigured",
            severity="WARNING",
            google_message="GEMINI_API_KEY is not set in environment",
            event_id=event_id,
            log_to_error_db=True,
        )

    async def _call_json(
        self,
        feature: str,
        system_instruction: str,
        user_prompt: str,
        *,
        event_id: str | None = None,
        max_output_tokens: int = 1500,
        bypass_cache: bool = False,
        store_in_cache: bool = True,
        request_timeout: float | None = None,
    ) -> dict[str, Any] | None:
        self._last_failure_by_feature.pop(feature, None)
        if not self.enabled:
            self.last_failure = GeminiFailure(
                category="not_configured",
                feature=feature,
                model=self._model,
                error_type="GeminiNotConfigured",
            )
            self._last_failure_by_feature[feature] = self.last_failure
            return None

        safe_prompt = self.sanitize_for_gemini(user_prompt)[:6000]
        sys_hash = hashlib.sha256(system_instruction.encode("utf-8")).hexdigest()[:16]
        cache_key = hashlib.sha256(
            f"{feature}|{self._model}|{sys_hash}|{safe_prompt}".encode("utf-8")
        ).hexdigest()
        now = time.monotonic()
        if not bypass_cache:
            cached = self._cache.get(cache_key)
            if cached and now < cached[0]:
                return dict(cached[1])

        # Enforce model_not_found cooldown (1h): stop hammering Google in a loop, keep 1 error incident
        if now < self._model_unavailable_until:
            g_stat_prev, g_msg_prev = self._last_model_unavailable_info
            cooldown_failure = GeminiFailure(
                category="model_not_found",
                feature=feature,
                model=self._model,
                error_type="GeminiModelNotFound",
                http_status=404,
                google_status=g_stat_prev,
                google_message=g_msg_prev,
                occurred_at=datetime.now(timezone.utc),
            )
            self.last_failure = cooldown_failure
            self._last_failure_by_feature[feature] = cooldown_failure
            return None

        # Enforce 429 cooldown backoff (deduped in error_logs via dedupe_hash)
        if now < self._rate_limit_backoff_until:
            g_stat_prev, g_msg_prev = self._last_rate_limit_info
            await self._record_failure(
                feature=feature,
                category="quota_rate_limit",
                error_type="GeminiQuotaRateLimit",
                severity="WARNING",
                http_status=429,
                google_status=g_stat_prev,
                google_message=g_msg_prev,
                event_id=event_id,
            )
            return None

        eff_daily_cap = self._daily_quota_limit * max(1, self.key_pool.configured_count)
        if self.calls_today >= eff_daily_cap:
            await self._record_failure(
                feature=feature,
                category="quota_rate_limit",
                error_type="GeminiDailyQuotaCap",
                severity="WARNING",
                http_status=429,
                google_message=f"Local daily Gemini call cap ({eff_daily_cap}) reached",
                event_id=event_id,
            )
            return None

        if self.key_pool.configured_count == 1 and now >= self._rate_limit_backoff_until:
            for st in self.key_pool._slots.values():
                if st.status == "cooling":
                    st.cooldown_until = 0.0
                    st.status = "healthy"

        cands = self.key_pool.candidate_slots(now)
        if not cands:
            prev_f = self.last_failure
            if prev_f is not None and prev_f.category == "auth_invalid":
                await self._record_failure(
                    feature=feature,
                    category="auth_invalid",
                    error_type=prev_f.error_type or "GeminiAuthError",
                    severity="CRITICAL",
                    http_status=prev_f.http_status or 403,
                    google_status=prev_f.google_status,
                    google_message=prev_f.google_message or "Gemini API key invalid or unauthorized",
                    event_id=event_id,
                )
                return None
            g_stat_prev, _ = self._last_rate_limit_info
            await self._record_failure(
                feature=feature,
                category="quota_rate_limit",
                error_type="GeminiAllKeysExhausted",
                severity="WARNING",
                http_status=429,
                google_status=g_stat_prev,
                google_message=f"All {self.keys_configured} Gemini key slot(s) cooling down or dead",
                event_id=event_id,
            )
            return None

        gen_config: dict[str, Any] = {
            "temperature": 0.1,
            "maxOutputTokens": max(700, int(max_output_tokens)),
            "responseMimeType": "application/json",
        }
        if "2.5" in self._model:
            gen_config["thinkingConfig"] = {"thinkingBudget": 0}

        payload = {
            "systemInstruction": {"parts": [{"text": system_instruction}]},
            "contents": [{"role": "user", "parts": [{"text": safe_prompt}]}],
            "generationConfig": gen_config,
        }
        url = self._endpoint_url()
        started = time.monotonic()
        retries_used = 0
        last_err_category = "quota_rate_limit"
        last_err_type = "GeminiAllKeysExhausted"
        last_err_sev = "WARNING"
        last_http_status: int | None = 429
        last_g_stat: str | None = None
        last_g_msg: str | None = None

        allow_single_retry = self.key_pool.configured_count > 1
        for slot_idx, slot_state in enumerate(cands):
            if slot_idx > 0:
                self.key_pool.record_rotation()
            headers = {
                "Content-Type": "application/json",
                "x-goog-api-key": slot_state._key,
            }
            max_attempts = (self._max_retries + 1) if allow_single_retry else 1
            for attempt in range(max_attempts):
                try:
                    slot_state.ensure_day()
                    slot_state.calls_today += 1
                    self._calls_today += 1
                    post_coro = self._client.post(url, json=payload, headers=headers)
                    resp = (
                        await asyncio.wait_for(post_coro, timeout=float(request_timeout))
                        if request_timeout is not None and request_timeout > 0
                        else await post_coro
                    )
                    if resp.status_code == 503 and attempt + 1 < max_attempts:
                        retries_used += 1
                        await asyncio.sleep(0.5)
                        continue

                    dur_ms = int((time.monotonic() - started) * 1000)
                    if resp.status_code != 200:
                        g_stat, g_msg = _extract_google_error_info(resp)
                        safe_g_msg = self._redactor.redact(g_msg)[:300] if g_msg else None
                        category, err_type, sev = _classify_http_failure(
                            resp.status_code, g_stat, safe_g_msg
                        )
                        last_err_category, last_err_type, last_err_sev = category, err_type, sev
                        last_http_status, last_g_stat, last_g_msg = resp.status_code, g_stat, safe_g_msg

                        if category == "model_not_found":
                            self._model_unavailable_until = (
                                time.monotonic() + self._model_unavailable_cooldown_seconds
                            )
                            self._last_model_unavailable_info = (g_stat, safe_g_msg)
                            await self._record_failure(
                                feature=feature,
                                category=category,
                                error_type=err_type,
                                severity=sev,
                                http_status=resp.status_code,
                                google_status=g_stat,
                                google_message=f"slot={slot_state.slot} | {safe_g_msg or ''}",
                                duration_ms=dur_ms,
                                retry_count=retries_used,
                                event_id=event_id,
                            )
                            return None

                        if category == "auth_invalid" or (
                            resp.status_code == 400
                            and ("api key" in (safe_g_msg or "").lower() or "api_key" in (safe_g_msg or "").lower())
                        ):
                            self.key_pool.record_dead(slot_state.slot, "auth_invalid")
                            last_err_category, last_err_type, last_err_sev = "auth_invalid", err_type, "CRITICAL"
                            last_http_status, last_g_stat = resp.status_code, g_stat
                            last_g_msg = safe_g_msg or "invalid key"
                            if len(cands) > 1 and slot_idx < len(cands) - 1:
                                # Log dead slot immediately when rotating to remaining slots
                                await self._record_failure(
                                    feature=feature,
                                    category="auth_invalid",
                                    error_type=f"{err_type}Slot{slot_state.slot}",
                                    severity="CRITICAL",
                                    http_status=resp.status_code,
                                    google_status=g_stat,
                                    google_message=f"slot={slot_state.slot} dead ({last_g_msg})",
                                    duration_ms=dur_ms,
                                    retry_count=retries_used,
                                    event_id=event_id,
                                )
                                retries_used += 1
                                break
                            break

                        if category == "quota_rate_limit":
                            retry_hdr = resp.headers.get("Retry-After")
                            retry_s = 0.0
                            if retry_hdr:
                                try:
                                    retry_s = max(0.0, min(86400.0, float(retry_hdr.strip())))
                                except ValueError:
                                    retry_s = 0.0
                            self.key_pool.record_rate_limit(slot_state.slot, safe_g_msg, retry_after_s=retry_s)
                            self._last_rate_limit_info = (g_stat, safe_g_msg)
                            if len(cands) == 1 and self.key_pool.configured_count == 1:
                                step = GEMINI_429_BACKOFF_STEPS[
                                    min(self._rate_limit_streak, len(GEMINI_429_BACKOFF_STEPS) - 1)
                                ]
                                self._rate_limit_streak += 1
                                self._rate_limit_backoff_until = time.monotonic() + max(float(step), retry_s)
                            else:
                                retries_used += 1
                            break

                        if resp.status_code >= 500:
                            if attempt + 1 < max_attempts:
                                retries_used += 1
                                await asyncio.sleep(0.5)
                                continue
                            self.key_pool.record_transient_failure(slot_state.slot, category)
                            retries_used += 1
                            break

                        await self._record_failure(
                            feature=feature,
                            category=category,
                            error_type=err_type,
                            severity=sev,
                            http_status=resp.status_code,
                            google_status=g_stat,
                            google_message=f"slot={slot_state.slot} | {safe_g_msg or ''}",
                            duration_ms=dur_ms,
                            retry_count=retries_used,
                            event_id=event_id,
                        )
                        return None

                    try:
                        data = resp.json()
                    except ValueError as exc:
                        await self._record_failure(
                            feature=feature,
                            category="schema_validation",
                            error_type="GeminiInvalidEnvelopeJSON",
                            severity="WARNING",
                            http_status=200,
                            google_message=f"slot={slot_state.slot} | HTTP 200 invalid JSON: {exc}",
                            duration_ms=dur_ms,
                            retry_count=retries_used,
                            exc=exc,
                            event_id=event_id,
                        )
                        return None

                    usage_meta = data.get("usageMetadata") or {}
                    self.last_usage_tokens = {
                        "input_tokens": int(usage_meta.get("promptTokenCount") or 0),
                        "output_tokens": int(usage_meta.get("candidatesTokenCount") or 0),
                    }

                    candidates = data.get("candidates") or []
                    if not candidates:
                        block_reason = (data.get("promptFeedback") or {}).get("blockReason")
                        await self._record_failure(
                            feature=feature,
                            category="schema_validation",
                            error_type="GeminiEmptyCandidates",
                            severity="WARNING",
                            http_status=200,
                            google_status=str(block_reason) if block_reason else None,
                            google_message=f"slot={slot_state.slot} | Gemini returned no candidates",
                            duration_ms=dur_ms,
                            retry_count=retries_used,
                            event_id=event_id,
                        )
                        return None

                    cand0 = candidates[0]
                    finish_reason = cand0.get("finishReason")
                    parts = (cand0.get("content") or {}).get("parts") or []
                    text_parts = [
                        str(p["text"])
                        for p in parts
                        if isinstance(p, dict) and not p.get("thought") and p.get("text")
                    ]
                    raw_text = "".join(text_parts).strip()
                    if not raw_text and parts and isinstance(parts[0], dict):
                        raw_text = str(parts[0].get("text") or "").strip()

                    if not raw_text:
                        await self._record_failure(
                            feature=feature,
                            category="schema_validation",
                            error_type="GeminiEmptyOutput",
                            severity="WARNING",
                            http_status=200,
                            google_status=str(finish_reason) if finish_reason else None,
                            google_message=f"slot={slot_state.slot} | Empty text part (finishReason={finish_reason})",
                            duration_ms=dur_ms,
                            retry_count=retries_used,
                            event_id=event_id,
                        )
                        return None

                    if raw_text.startswith("```"):
                        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.DOTALL).strip()

                    try:
                        parsed = json.loads(raw_text)
                    except ValueError as exc:
                        await self._record_failure(
                            feature=feature,
                            category="schema_validation",
                            error_type="GeminiInvalidOutputJSON",
                            severity="WARNING",
                            http_status=200,
                            google_status=str(finish_reason) if finish_reason else None,
                            google_message=f"slot={slot_state.slot} | Output JSON parse error: {exc}",
                            duration_ms=dur_ms,
                            retry_count=retries_used,
                            exc=exc,
                            event_id=event_id,
                        )
                        return None

                    if not isinstance(parsed, dict):
                        await self._record_failure(
                            feature=feature,
                            category="schema_validation",
                            error_type="GeminiNonObjectJSON",
                            severity="WARNING",
                            http_status=200,
                            google_message=f"slot={slot_state.slot} | Returned JSON non-object",
                            duration_ms=dur_ms,
                            retry_count=retries_used,
                            event_id=event_id,
                        )
                        return None

                    if store_in_cache:
                        if len(self._cache) >= self._max_cache_entries:
                            expired_k = [k for k, (exp, _) in self._cache.items() if now >= exp]
                            for k in expired_k:
                                self._cache.pop(k, None)
                            while len(self._cache) >= self._max_cache_entries:
                                self._cache.pop(next(iter(self._cache)), None)
                        self._cache[cache_key] = (now + self._cache_ttl, parsed)
                    self.key_pool.record_success(slot_state.slot)
                    self._rate_limit_streak = 0
                    self._rate_limit_backoff_until = 0.0
                    self.last_success_at = datetime.now(timezone.utc)
                    return dict(parsed)

                except (httpx.TimeoutException, asyncio.TimeoutError, TimeoutError) as exc:
                    last_err_category = "timeout_network"
                    last_err_type = type(exc).__name__
                    last_g_msg = f"slot={slot_state.slot} | Request timed out: {exc}"
                    if attempt + 1 < max_attempts and request_timeout is None:
                        retries_used += 1
                        await asyncio.sleep(0.5)
                        continue
                    self.key_pool.record_transient_failure(slot_state.slot, "timeout_network")
                    retries_used += 1
                    break
                except httpx.HTTPError as exc:
                    last_err_category = "timeout_network"
                    last_err_type = type(exc).__name__
                    last_g_msg = f"slot={slot_state.slot} | {exc}"
                    self.key_pool.record_transient_failure(slot_state.slot, "timeout_network")
                    retries_used += 1
                    break
                except Exception as exc:  # noqa: BLE001
                    last_err_category = "timeout_network"
                    last_err_type = type(exc).__name__
                    last_err_sev = "ERROR"
                    last_g_msg = f"slot={slot_state.slot} | {exc}"
                    self.key_pool.record_transient_failure(slot_state.slot, "timeout_network")
                    retries_used += 1
                    break

        dur_ms = int((time.monotonic() - started) * 1000)
        all_dead = all(st.status == "dead" for st in self.key_pool._slots.values()) if self.key_pool._slots else False
        await self._record_failure(
            feature=feature,
            category=last_err_category,
            error_type=last_err_type,
            severity="CRITICAL" if all_dead else last_err_sev,
            http_status=last_http_status,
            google_status=last_g_stat,
            google_message=last_g_msg or "All Gemini key slots failed",
            duration_ms=dur_ms,
            retry_count=retries_used,
            event_id=event_id,
        )
        return None

    async def generate_advisor_json(
        self,
        *,
        feature: str = "advisor_answer",
        system_instruction: str,
        user_prompt: str,
        max_output_tokens: int = 850,
        bypass_cache: bool = True,
        request_timeout: float | None = None,
    ) -> dict[str, Any] | None:
        """Execute one concurrency-bounded Advisor Gemini JSON call using the shared 5-key pool."""
        sem = self.get_advisor_concurrency_sem(4)
        async with sem:
            return await self._call_json(
                feature,
                system_instruction,
                user_prompt,
                max_output_tokens=max_output_tokens,
                bypass_cache=bypass_cache,
                store_in_cache=False,
                request_timeout=request_timeout,
            )

    async def classify_ambiguous_announcement(
        self, title: str, body: str
    ) -> GeminiClassificationDraft | None:
        """Classify an ambiguous announcement as an admin-review draft ONLY (never auto-publish)."""
        if not self.enabled:
            return None
        sys_prompt = (
            "You classify official Binance announcements into exactly one of: "
            "spot_tournament, alpha_trading, alpha_points, defi, booster, or none. "
            "Return JSON ONLY: {\"event_type\": ..., \"confidence\": 0.0-1.0, \"reason\": \"...\"}. "
            "Never invent facts."
        )
        user_prompt = f"Title: {title}\n\nBody excerpt:\n{body[:3000]}"
        raw = await self._call_json("classify", sys_prompt, user_prompt)
        if not raw:
            return None
        try:
            validated = _ClassifySchema.model_validate(raw)
        except ValidationError as exc:
            await self._record_failure(
                feature="classify",
                category="schema_validation",
                error_type="GeminiSchemaValidationError",
                severity="WARNING",
                http_status=200,
                google_message=str(exc),
                exc=exc,
            )
            return None
        if validated.event_type == "none" or validated.event_type not in ALLOWED_EVENT_TYPES:
            return None
        if validated.confidence < 0.6:
            return None
        draft = GeminiClassificationDraft(
            event_type=validated.event_type,
            confidence=validated.confidence,
            reason=self.sanitize_for_gemini(validated.reason),
        )
        await self._audit(
            "gemini_classify_draft",
            {
                "event_type": draft.event_type,
                "confidence": draft.confidence,
                "label": AI_LABEL_EN,
            },
        )
        return draft

    async def extract_draft_fields(
        self, title: str, body: str, event_type: str
    ) -> GeminiFieldDraft | None:
        """Extract draft fields from already-fetched text; verify EVERY number/date/pair against source."""
        if not self.enabled or event_type not in ALLOWED_EVENT_TYPES:
            return None
        sys_prompt = (
            "Extract ONLY facts explicitly written in this Binance announcement. "
            "Do NOT guess or invent any number, date, or trading pair. "
            "Return JSON ONLY with keys: title, period_start_utc, period_end_utc, pairs, "
            "prize_pool_text, min_volume. Use null or [] when not explicitly present."
        )
        source_text = f"{title}\n\n{body}"
        raw = await self._call_json(
            "extract",
            sys_prompt,
            f"Event type: {event_type}\n\n{source_text[:3500]}",
        )
        if not raw:
            return None
        try:
            validated = _FieldDraftSchema.model_validate(raw)
        except ValidationError as exc:
            await self._record_failure(
                feature="extract",
                category="schema_validation",
                error_type="GeminiSchemaValidationError",
                severity="WARNING",
                http_status=200,
                google_message=str(exc),
                exc=exc,
            )
            return None

        verified = verify_draft_against_source(validated, source_text)
        await self._audit(
            "gemini_field_draft",
            {
                "event_type": event_type,
                "discarded_count": len(verified.discarded_unverified),
                "label": AI_LABEL_EN,
            },
        )
        return verified

    async def draft_bengali_translation(
        self,
        detail_en: dict[str, Any],
        *,
        admin_id: int = 0,
        event_id: str | None = None,
    ) -> GeminiBengaliDraft | None:
        """Produce a Bengali translation draft for admin review; discards any field with altered numbers."""
        if not self.enabled:
            await self.record_not_configured("bn_draft", event_id=event_id)
            return None
        title_en = str(detail_en.get("title") or "").strip()
        short_en = str(detail_en.get("short_title") or "").strip()
        how_en = str(detail_en.get("how_to_join") or "").strip()
        if not title_en:
            return None

        sys_prompt = (
            "Translate the Binance event title, short_title, and how_to_join into clear natural Bengali. "
            "Keep ALL numbers, dates, token symbols, and trading pairs EXACTLY unchanged in ASCII digits. "
            "Return JSON ONLY: {\"title_bn\": ..., \"short_title_bn\": ..., \"how_to_join_bn\": ...}."
        )
        raw = await self._call_json(
            "bn_draft",
            sys_prompt,
            f"title: {title_en}\nshort_title: {short_en}\nhow_to_join:\n{how_en[:2000]}",
            event_id=event_id,
        )
        if not raw:
            return None
        try:
            validated = _BengaliDraftSchema.model_validate(raw)
        except ValidationError as exc:
            await self._record_failure(
                feature="bn_draft",
                category="schema_validation",
                error_type="GeminiSchemaValidationError",
                severity="WARNING",
                http_status=200,
                google_message=str(exc),
                exc=exc,
                event_id=event_id,
            )
            return None

        discarded: list[str] = []
        out = GeminiBengaliDraft()
        src_title_nums = _extract_normalized_numbers(title_en)
        src_short_nums = _extract_normalized_numbers(short_en or title_en)
        src_how_nums = _extract_normalized_numbers(how_en)

        if validated.title_bn:
            if _extract_normalized_numbers(validated.title_bn) == src_title_nums:
                out.title_bn = validated.title_bn.strip()
            else:
                discarded.append("title_bn:number_mismatch")
        if validated.short_title_bn:
            if _all_numbers_present_in_source(validated.short_title_bn, src_short_nums):
                out.short_title_bn = validated.short_title_bn.strip()
            else:
                discarded.append("short_title_bn:number_mismatch")
        if validated.how_to_join_bn:
            if _all_numbers_present_in_source(validated.how_to_join_bn, src_how_nums):
                out.how_to_join_bn = validated.how_to_join_bn.strip()
            else:
                discarded.append("how_to_join_bn:number_mismatch")

        out.discarded_unverified = discarded
        if (
            out.title_bn is None
            and out.short_title_bn is None
            and out.how_to_join_bn is None
            and discarded
        ):
            await self._record_failure(
                feature="bn_draft",
                category="numbers_unverified",
                error_type="GeminiNumbersUnverified",
                severity="WARNING",
                http_status=200,
                google_message=f"All translated fields discarded: {', '.join(discarded)}",
                event_id=event_id,
            )
            return None

        await self._audit(
            "gemini_bn_draft",
            {"discarded": discarded, "label": AI_LABEL_BN},
            admin_id=admin_id,
            event_id=event_id,
        )
        return out

    async def explain_error_log_bn(
        self, error_entry: dict[str, Any], *, admin_id: int = 0
    ) -> GeminiErrorExplanation | None:
        """Explain an Error Log entry in simple Bengali for admin/owner only (redacted before send)."""
        if not self.enabled:
            await self.record_not_configured("explain")
            return None
        safe_payload = {
            "severity": str(error_entry.get("severity") or "ERROR"),
            "component": str(error_entry.get("component") or "main"),
            "error_type": self.sanitize_for_gemini(str(error_entry.get("error_type") or "")),
            "error_message": self.sanitize_for_gemini(str(error_entry.get("error_message") or ""))[:800],
            "bot_action": self.sanitize_for_gemini(str(error_entry.get("bot_action") or ""))[:200],
        }
        sys_prompt = (
            "Explain this bot error log entry in simple, clear Bengali for a non-expert bot owner. "
            "Never suggest bypassing security or WAF blocks. "
            "Return JSON ONLY: {\"summary_bn\": ..., \"likely_cause_bn\": ..., \"suggested_check_bn\": ...}."
        )
        raw = await self._call_json(
            "explain",
            sys_prompt,
            json.dumps(safe_payload, ensure_ascii=False),
        )
        if not raw:
            return None
        try:
            validated = _ErrorExplainSchema.model_validate(raw)
        except ValidationError as exc:
            await self._record_failure(
                feature="explain",
                category="schema_validation",
                error_type="GeminiSchemaValidationError",
                severity="WARNING",
                http_status=200,
                google_message=str(exc),
                exc=exc,
            )
            return None
        res = GeminiErrorExplanation(
            summary_bn=self.sanitize_for_gemini(validated.summary_bn),
            likely_cause_bn=self.sanitize_for_gemini(validated.likely_cause_bn),
            suggested_check_bn=self.sanitize_for_gemini(validated.suggested_check_bn),
        )
        await self._audit(
            "gemini_explain_error_bn",
            {"log_id": str(error_entry.get("log_id") or "-"), "label": AI_LABEL_BN},
            admin_id=admin_id,
        )
        return res

    async def generate_join_guide_bundle(
        self,
        event: dict[str, Any],
        detail_en: dict[str, Any],
        *,
        source_hash: str | None = None,
        admin_id: int = 0,
        event_id: str | None = None,
        bypass_cache: bool = False,
    ) -> GeminiJoinGuideBundle | None:
        """Generate batched BN + EN 'How to Join & Earn' explanations + BN title translation in ONE call.

        Validates every number, pair, forbidden promise word, and ungrounded join step against
        verified source facts; rejects and logs any violation.
        """
        eff_event_id = event_id or (str(event["id"]) if event.get("id") else None)
        if not self.enabled:
            await self.record_not_configured("join_guide", event_id=eff_event_id)
            return None

        facts = build_verified_source_facts(event, detail_en)
        eff_hash = source_hash or compute_join_guide_source_hash(event, detail_en)
        etype = str(event.get("event_type") or "")
        cat_hint = _CATEGORY_GUIDE_HINTS.get(
            etype,
            "Explain clearly how to join and how rewards work using ONLY the verified facts provided.",
        )

        sys_prompt = (
            "You explain verified Binance event join rules very simply and clearly for everyday users, "
            "in BOTH English (en) and everyday Bangladeshi Bengali (bn), plus optional Bengali title translation.\n"
            f"{cat_hint}\n"
            "STRICT RULES:\n"
            "1. Use ONLY the verified JSON facts provided. NEVER invent numbers, dates, pairs, minimums, "
            "steps, referrals, futures, or extra conditions.\n"
            "2. Keep ALL numbers, token symbols, and trading pairs EXACTLY identical to the source.\n"
            "3. Short sentences. Explain any jargon inline (e.g. 'volume = মোট কেনা+বেচার পরিমাণ').\n"
            "4. NEVER promise profit or use words like 'guaranteed', 'risk-free', '100% safe', 'নিশ্চিত লাভ', 'গ্যারান্টি'.\n"
            "5. If any detail is unclear in the source, say 'check official page' / 'official page-এ দেখুন'.\n"
            "6. Steps: numbered plain steps (1 to 5 items max, do not prefix with numbers inside strings).\n"
            "7. Warnings: ONLY warnings grounded in the source (0 to 4 items max).\n"
            "Return JSON ONLY with exact schema:\n"
            "{\n"
            '  "title_bn": "<Bengali title keeping exact numbers/symbols or null>",\n'
            '  "short_title_bn": "<short Bengali title <=60 chars or null>",\n'
            '  "en": {"what_is_it": "...", "steps": ["..."], "how_reward_works": "...", "warnings": ["..."]},\n'
            '  "bn": {"what_is_it": "...", "steps": ["..."], "how_reward_works": "...", "warnings": ["..."]}\n'
            "}"
        )
        raw = await self._call_json(
            "join_guide",
            sys_prompt,
            json.dumps(facts, ensure_ascii=False, default=str),
            event_id=eff_event_id,
            max_output_tokens=2200,
            bypass_cache=bypass_cache,
            store_in_cache=False,
        )
        if not raw:
            return None

        try:
            validated = _JoinGuideBundleSchema.model_validate(raw)
        except ValidationError as exc:
            await self._record_failure(
                feature="join_guide",
                category="schema_validation",
                error_type="GeminiSchemaValidationError",
                severity="WARNING",
                http_status=200,
                google_message=str(exc),
                exc=exc,
                event_id=eff_event_id,
            )
            return None

        ok, reasons = validate_join_guide_bundle(validated, event, detail_en)
        if not ok:
            await self._record_failure(
                feature="join_guide",
                category="numbers_unverified",
                error_type="GeminiExplanationRejected",
                severity="WARNING",
                http_status=200,
                google_message=f"Rejected join guide: {'; '.join(reasons[:6])}",
                event_id=eff_event_id,
            )
            return None

        # Verify optional BN title translation numbers match EN title verbatim
        src_title_nums = _extract_normalized_numbers(str(detail_en.get("title") or ""))
        src_short_nums = _extract_normalized_numbers(
            str(detail_en.get("short_title") or detail_en.get("title") or "")
        )
        safe_title_bn: str | None = None
        if validated.title_bn and validated.title_bn.strip():
            if (
                _extract_normalized_numbers(validated.title_bn) == src_title_nums
                and not _FORBIDDEN_PROMISE_RE.search(validated.title_bn)
            ):
                safe_title_bn = self.sanitize_for_gemini(validated.title_bn.strip())
        safe_short_bn: str | None = None
        if validated.short_title_bn and validated.short_title_bn.strip():
            if (
                _all_numbers_present_in_source(validated.short_title_bn, src_short_nums)
                and not _FORBIDDEN_PROMISE_RE.search(validated.short_title_bn)
            ):
                safe_short_bn = self.sanitize_for_gemini(validated.short_title_bn.strip())

        explanation_en = self.sanitize_for_gemini(
            format_join_guide_section(validated.en, event, "en")
        )
        explanation_bn = self.sanitize_for_gemini(
            format_join_guide_section(validated.bn, event, "bn")
        )
        now = datetime.now(timezone.utc)
        res = GeminiJoinGuideBundle(
            explanation_en=explanation_en,
            explanation_bn=explanation_bn,
            title_bn=safe_title_bn,
            short_title_bn=safe_short_bn,
            model=self._model,
            source_hash=eff_hash,
            generated_at=now,
        )
        await self._audit(
            "gemini_join_guide_generated",
            {
                "event_type": etype,
                "source_hash": eff_hash[:12],
                "model": self._model,
                "len_en": len(explanation_en),
                "len_bn": len(explanation_bn),
                "translated_title_bn": bool(safe_title_bn),
            },
            admin_id=admin_id,
            event_id=eff_event_id,
        )
        return res

    @staticmethod
    def _chunk_translation_fields(
        fields: dict[str, str], *, max_chars_per_chunk: int = 3500
    ) -> list[dict[str, str]]:
        """Batch fields into as few chunks as possible while keeping each prompt compact."""
        chunks: list[dict[str, str]] = []
        current: dict[str, str] = {}
        cur_len = 0
        for key, val in fields.items():
            item_len = len(key) + len(val) + 16
            if current and cur_len + item_len > max_chars_per_chunk:
                chunks.append(current)
                current = {}
                cur_len = 0
            current[key] = val
            cur_len += item_len
        if current:
            chunks.append(current)
        return chunks

    @staticmethod
    def _collect_event_required_tokens(
        event: dict[str, Any], detail_en: dict[str, Any]
    ) -> set[str]:
        """Gather known exact token symbols for this event so validation always enforces them."""
        extra = detail_en.get("extra_json") or {}
        toks: set[str] = set()
        for raw in (
            event.get("prize_token"),
            extra.get("token"),
            extra.get("deposit_token"),
            extra.get("receipt_token_symbol"),
            extra.get("proportional_pool_token"),
        ):
            if isinstance(raw, str) and raw.strip():
                toks.add(raw.strip())
        pairs = extra.get("pairs") or []
        if isinstance(pairs, list):
            for p in pairs:
                for part in str(p).split("/"):
                    cleaned = part.strip()
                    if cleaned:
                        toks.add(cleaned)
        return toks

    async def translate_event_fields_bn(
        self,
        event: dict[str, Any],
        detail_en: dict[str, Any],
        fields_to_translate: dict[str, str],
        *,
        source_hash: str | None = None,
        admin_id: int = 0,
        event_id: str | None = None,
    ) -> GeminiBengaliTranslationResult | None:
        """Translate all provided EN event fields to natural Bangladeshi Bengali with strict validation.

        - Batches fields into minimal Gemini calls (chunks safely if long).
        - Validates every field (numbers, dates, pairs, tokens, URLs, length, no promises).
        - On validation failure: logs reason in Error Logs, retries ONCE with correction hint;
          if still invalid, saves NOTHING and returns None.
        """
        eff_event_id = event_id or (str(event["id"]) if event.get("id") else None)
        if not fields_to_translate:
            return None
        if not self.enabled:
            await self.record_not_configured("bn_translate", event_id=eff_event_id)
            return None

        eff_hash = source_hash or compute_bn_translation_source_hash(event, detail_en)
        required_tokens = self._collect_event_required_tokens(event, detail_en)
        chunks = self._chunk_translation_fields(fields_to_translate)

        base_sys_prompt = (
            "You translate verified Binance event details from English into natural, simple Bengali "
            "that a Bangladeshi user understands clearly.\n"
            "STRICT ACCURACY RULES:\n"
            "1. Keep common crypto/trading terms where natural in Bengali (e.g., Leaderboard, volume, reward, Top 1,000, Spot, DeFi, APY).\n"
            "2. Keep ALL token symbols (e.g., BNB, USDT, USDC, STRN, SENT, nFXCF), trading pairs (e.g., ETH/USDC), "
            "numbers, percentages, dates, times, and URLs EXACTLY UNCHANGED (use ASCII digits for numbers/dates/times).\n"
            "3. Preserve exact structure, line breaks, bullet/numbered formatting, and emojis.\n"
            "4. Do NOT add or remove facts, conditions, or deadlines. Do NOT explain beyond the source. NEVER promise profit.\n"
            "5. Return JSON ONLY with the exact same keys inside \"translations\":\n"
            '{"translations": {"<same_key>": "<Bengali translation>", ...}}'
        )

        merged_bn: dict[str, str] = {}
        any_retried = False

        for chunk_idx, chunk in enumerate(chunks):
            chunk_ok = False
            last_errors: list[str] = []

            for attempt in range(2):
                if attempt == 1:
                    any_retried = True
                    sys_prompt = (
                        base_sys_prompt
                        + "\nPREVIOUS ATTEMPT FAILED VALIDATION FOR THESE EXACT REASONS: "
                        + "; ".join(last_errors[:6])
                        + "\nFix EVERY issue above. Keep every number, percentage, date, time, token symbol, pair, and URL verbatim."
                    )
                else:
                    sys_prompt = base_sys_prompt

                raw = await self._call_json(
                    "bn_translate",
                    sys_prompt,
                    json.dumps(
                        {
                            "event_type": str(event.get("event_type") or ""),
                            "fields": chunk,
                        },
                        ensure_ascii=False,
                    ),
                    event_id=eff_event_id,
                    max_output_tokens=2400,
                    bypass_cache=(attempt > 0),
                )
                if not raw:
                    return None

                # Accept {"translations": {...}} or flat {...}
                cand_map: dict[str, Any]
                if isinstance(raw.get("translations"), dict):
                    try:
                        parsed = _FullBnTranslationSchema.model_validate(raw)
                        cand_map = dict(parsed.translations)
                    except ValidationError as exc:
                        last_errors = [f"schema:{exc}"]
                        await self._record_failure(
                            feature="bn_translate",
                            category="schema_validation",
                            error_type="GeminiSchemaValidationError",
                            severity="WARNING",
                            http_status=200,
                            google_message=str(exc),
                            exc=exc,
                            event_id=eff_event_id,
                        )
                        continue
                elif all(isinstance(v, str) for v in raw.values()):
                    cand_map = dict(raw)
                else:
                    last_errors = ["schema:missing_translations_dict"]
                    await self._record_failure(
                        feature="bn_translate",
                        category="schema_validation",
                        error_type="GeminiSchemaValidationError",
                        severity="WARNING",
                        http_status=200,
                        google_message="Gemini response missing translations object",
                        event_id=eff_event_id,
                    )
                    continue

                chunk_errors: list[str] = []
                validated_chunk: dict[str, str] = {}
                for k, en_val in chunk.items():
                    bn_raw = cand_map.get(k)
                    if not isinstance(bn_raw, str) or not bn_raw.strip():
                        chunk_errors.append(f"{k}:missing_or_empty")
                        continue
                    clean_bn = self.sanitize_for_gemini(bn_raw.strip())
                    ok, errs = validate_bn_translation_field(
                        en_val,
                        clean_bn,
                        field_name=k,
                        required_tokens=required_tokens,
                    )
                    if not ok:
                        chunk_errors.extend(errs)
                    else:
                        validated_chunk[k] = clean_bn

                if not chunk_errors:
                    merged_bn.update(validated_chunk)
                    chunk_ok = True
                    break

                last_errors = chunk_errors
                await self._record_failure(
                    feature="bn_translate",
                    category="numbers_unverified",
                    error_type="GeminiTranslationRejected",
                    severity="WARNING",
                    http_status=200,
                    google_message=(
                        f"BN translation chunk {chunk_idx + 1}/{len(chunks)} attempt {attempt + 1} "
                        f"rejected: {'; '.join(chunk_errors[:6])}"
                    ),
                    retry_count=attempt,
                    event_id=eff_event_id,
                )

            if not chunk_ok:
                return None

        now = datetime.now(timezone.utc)
        res = GeminiBengaliTranslationResult(
            translated_fields=merged_bn,
            model=self._model,
            source_hash=eff_hash,
            translated_at=now,
            chunks_used=len(chunks),
            retried=any_retried,
        )
        await self._audit(
            "gemini_bn_translation_saved",
            {
                "event_type": str(event.get("event_type") or ""),
                "source_hash": eff_hash[:12],
                "model": self._model,
                "field_count": len(merged_bn),
                "chunks_used": len(chunks),
                "retried": any_retried,
            },
            admin_id=admin_id,
            event_id=eff_event_id,
        )
        return res
