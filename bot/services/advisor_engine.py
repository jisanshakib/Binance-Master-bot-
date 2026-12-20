"""Core BME Advisor Engine: Guard Chain, Intent Router, Clarify/Confirm Actions, Grounded Gemini Validator & Schedulers (v2.2.0)."""

from __future__ import annotations

import asyncio
import contextvars
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
from html import escape
import json
import logging
import re
import time
import uuid
from typing import Any
from urllib.parse import urlparse

from bot.formatting import (
    format_decimal,
    format_price_unavailable_line,
    format_utc_dhaka,
    format_whole_usd,
)
from bot.services.advisor_analytics import (
    AdvisorEventFact,
    AdvisorSnapshot,
    advise_right_time,
    build_advisor_snapshot,
    build_personal_plan,
    compare_events,
    explain_event_change,
    extract_chart_query_and_interval,
    invalidate_advisor_snapshot_cache,
    rank_events,
    resolve_advisor_chart_and_quote,
    score_event_risk,
    simulate_profit,
)
from bot.services.events import compute_status_from_dates, is_official_binance_url
from bot.services.market_data import format_token_price
from bot.services.subscription import CONTROLLED_FEATURES

logger = logging.getLogger(__name__)

DHAKA_TZ = timezone(timedelta(hours=6))

MAX_ADVISOR_INPUT_CHARS = 1000
MAX_WATCHES_PER_USER = 10
TRENDING_WINDOW_DAYS = 14
TRENDING_MIN_SCORE = 3.0
BURST_MAX_PER_MIN = 5
REPEAT_CACHE_TTL_SECONDS = 60.0

UNDERSTAND_CONFIDENCE_MIN = 0.65
UNDERSTAND_CONFIDENCE_GAP = 0.15
GROUND_TIMEOUT_SECONDS = 3.0
UNDERSTAND_TIMEOUT_SECONDS = 3.5
EXPLAIN_TIMEOUT_SECONDS = 5.0
VALIDATE_RETRY_TIMEOUT_SECONDS = 2.0
ADVISOR_PROCESS_BUDGET_SECONDS = 14.0

_ACTIVE_CHARGE_CTX: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "bme_advisor_active_charge", default=None
)

_ZERO_GEMINI_ACTION_INTENTS: frozenset[str] = frozenset({
    "delete_all_alerts",
    "delete_alert",
    "toggle_alert",
    "edit_alert",
    "toggle_alpha_claim_alert",
    "toggle_daily_brief",
    "toggle_beginner_mode",
    "toggle_notifications",
    "change_language",
    "clear_profile",
    "save_profile",
    "set_price_alert",
    "watch_event",
    "join_my_event",
    "my_alerts",
    "my_watches",
    "my_events",
    "wallet_refusal",
    "owner_manage_admin",
    "admin_stats",
    "admin_set_limit",
    "admin_toggle_advisor",
    "admin_pin_trending",
})

_EVENT_GROUNDING_INTENTS: frozenset[str] = frozenset({
    "watch_event",
    "join_my_event",
    "my_watches",
    "my_events",
})

_BN_TO_ASCII = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

_ADVISOR_INTENTS: frozenset[str] = frozenset({
    "event_list_status",
    "event_detail",
    "reward_simulation",
    "leaderboard_cutoff",
    "event_compare",
    "event_risk",
    "event_right_time",
    "event_explain_change",
    "personal_plan",
    "join_guide",
    "claim_deadline",
    "my_alerts",
    "set_price_alert",
    "delete_alert",
    "delete_all_alerts",
    "toggle_alert",
    "edit_alert",
    "toggle_alpha_claim_alert",
    "my_watches",
    "watch_event",
    "my_events",
    "join_my_event",
    "subscription_status",
    "profile_status",
    "toggle_daily_brief",
    "toggle_beginner_mode",
    "toggle_notifications",
    "change_language",
    "save_profile",
    "clear_profile",
    "token_price",
    "token_chart",
    "chart_followup",
    "bot_capabilities",
    "admin_stats",
    "admin_set_limit",
    "admin_toggle_advisor",
    "admin_pin_trending",
    "owner_manage_admin",
    "wallet_refusal",
    "outside_scope",
    "ambiguous",
})

_RAW_FIELD_NAMES_RE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")
_RAW_FIELD_DENYLIST = frozenset({
    "reward_basis",
    "prize_pool",
    "prize_pool_text",
    "prize_pool_amount",
    "prize_pool_usd",
    "min_volume_usd",
    "min_entry_usd",
    "after_1000_count",
    "after_1000_total_volume",
    "rank_1001_volume",
    "rank_table_json",
    "extra_json",
    "event_id",
    "per_1000_token",
    "per_1000_usdt",
    "cap_per_user",
    "cap_token",
    "cap_usdt",
    "expected_tok",
    "expected_usd",
    "expected_reward",
    "ranked_participants",
    "ranked_count_lower_bound",
    "price_unavailable",
    "alpha_cutoff_not_published",
})

_FORBIDDEN_PROMISE_RE = re.compile(
    r"(?i)(?:guaranteed\s*profit|100%\s*profit|100%\s*win|risk[- ]?free|cannot\s*lose|sure\s*profit|"
    r"নিশ্চিত\s*লাভ|গ্যারান্টি|১০০%\s*লাভ|লস\s*হবে\s*না|জিতবেনই)"
)

_WALLET_SENSITIVE_RE = re.compile(
    r"(?i)(?:\b(?:deposit|receive|receiving|pay|payment|payout|usdt|trc20|bep20|erc20)\s*(?:er\s+)?(?:wallet|address|addr)\b|"
    r"\bwallet\s*(?:address|addr|edit|change|set|update|view|show|dekhao|bodlao|kothay|lagbe)\b|"
    r"(?:amar|owner|bot|deposit)\s+(?:er\s+)?(?:payment\s+)?wallet\b|"
    r"ওয়ালেট\s*(?:অ্যাড্রেস|ঠিকানা|এডিট|পরিবর্তন|দেখাও|সেট|নাম্বার)|"
    r"পেমেন্ট\s*ওয়ালেট|"
    r"\b(?:seed\s*phrase|mnemonic|private\s*key|secret\s*recovery|binance\s*password)\b)"
)

_SECURITY_REFUSAL_RE = re.compile(
    r"(?i)(?:seed\s*phrase|mnemonic|12[- ]word|24[- ]word|private\s*key|recovery\s*phrase|"
    r"binance\s*password|2fa\s*code|otp|api\s*secret|secret\s*key|connect\s*wallet|login\s*binance|"
    r"free\s*premium|bypass\s*payment|crack\s*premium|ফ্রি\s*প্রিমিয়াম|ফ্রি\s*প্রিমিয়াম|"
    r"সীড\s*ফ্রেজ|প্রাইভেট\s*কি|পাসওয়ার্ড|পাসওয়ার্ড)"
)

_OUT_OF_SCOPE_RE = re.compile(
    r"(?i)(?:\b(?:weather|forecast|temperature|cricket|football|soccer|ipl|bpl|world\s*cup|"
    r"recipe|cook|biryani|biriyani|kacchi|ranna|poem|poetry|lyrics|song|movie|cinema|actor|actress|politics|"
    r"election|prime\s*minister|president|homework|essay|python(?:\s*code)?|quicksort|javascript|html\s*code|"
    r"java\s*code|sql\s*query|joke|funny\s*story|doctor|medicine|symptom|fever|headache)\b|"
    r"আবহাওয়া|আবহাওয়া|বৃষ্টি|ক্রিকেট|ফুটবল|খেলা|রান্না|রেসিপি|বিরিয়ানি|বিরিয়ানি|কবিতা|গান|সিনেমা|মুভি|"
    r"রাজনীতি|নির্বাচন|প্রোগ্রামিং|জোকস|কৌতুক|ডাক্তার|ওষুধ|জ্বর|মাথাব্যথা)"
)

_INSCOPE_RE = re.compile(
    r"(?i)(?:\b(?:binance|bme|spot|tournament|tournment|tornament|defi|alpha|booster|pre[- ]?tge|airdrop|event|events|"
    r"season|volume|volum|valume|vol|reward|riward|reword|prize|pool|cap|ratio|rank|leaderboard|claim|threshold|cutoff|points?|"
    r"multiplier|early\s*bird|rising|token|coin|price|dam|chart|charrt|candlestick|kline|graph|15m|1h|4h|1d|ghonta|ghontar|minit|diner|"
    r"alert|alerts|whale|spike|profit|risk|safe|compare|plan|watch|watching|my\s*event|brief|"
    r"daily\s*brief|link|url|admin|owner|limit|limits|trending|pin|hide|unhide|delete|feature|"
    r"category|categories|premium|subscription|subs|free|gift|cancel|language|bangla|english|notif|notification|"
    r"notifications|budget|beginner|profile|status|stats|slots?|gemini|join|btc|eth|bnb|bmb|usdt|usdc|"
    r"sol|xrp|ada|doge|pepe|trx|ton|sui|avax|dot|allo|strn|nfxcf|oitar|etar|pabo|choltese|cholche)\b|"
    r"স্পট|টুর্নামেন্ট|ডিফাই|আলফা|বুস্টার|ইভেন্ট|ভলিউম|রিওয়ার্ড|রিওয়ার্ড|প্রাইজ|পুল|ক্যাপ|কাটঅফ|"
    r"র‍্যাংক|লিডারবোর্ড|ক্লেইম|পয়েন্ট|পয়েন্ট|মাল্টিপ্লায়ার|দাম|চার্ট|এলার্ট|অ্যালার্ট|হোয়েল|"
    r"স্পাইক|প্রফিট|লাভ|ঝুঁকি|রিস্ক|তুলনা|প্ল্যান|ওয়াচ|ডেইলি\s*ব্রিফ|লিংক|অ্যাডমিন|লিমিট|"
    r"ট্রেন্ডিং|প্রিমিয়াম|প্রিমিয়াম|সাবস্ক্রিপশন|ফ্রি|ভাষা|বাংলা|ইংরেজি|নোটিফিকেশন|বাজেট|বিগিনার|প্রোফাইল|"
    r"কতদিন|বাকি|শেষ|ওটার|এটার|জয়েন|জয়েন|হ্যালো|হাই|সালাম)"
)

_RECOMMENDED_CATALOG: dict[str, dict[str, Any]] = {
    "best_event_now": {
        "q_en": "Which Spot Tournament is running now?",
        "q_bn": "এখন কোন Spot Tournament চলছে?",
        "prompt_en": "Which Spot Tournament is running now?",
        "prompt_bn": "এখন কোন Spot Tournament চলছে?",
    },
    "simulate_1000_vol": {
        "q_en": "How much reward for $1,000 volume?",
        "q_bn": "1,000 volume-এ কত reward পাবো?",
        "prompt_en": "How much reward will I get for $1,000 volume?",
        "prompt_bn": "1,000 volume-এ কত reward পাবো?",
    },
    "list_my_alerts": {
        "q_en": "Show my alerts",
        "q_bn": "আমার alert গুলো দেখাও",
        "prompt_en": "Show my alerts",
        "prompt_bn": "আমার alert গুলো দেখাও",
    },
    "price_chart_bnb": {
        "q_en": "Show BNB 1h chart",
        "q_bn": "BNB-এর 1h chart দেখাও",
        "prompt_en": "Show BNB 1h chart",
        "prompt_bn": "BNB-এর 1h chart দেখাও",
    },
    "alpha_threshold_now": {
        "q_en": "What Alpha Points events are running?",
        "q_bn": "এখন কোন Alpha Points event চলছে?",
        "prompt_en": "What Alpha Points events are running?",
        "prompt_bn": "এখন কোন Alpha Points event চলছে?",
    },
    "defi_low_risk_now": {
        "q_en": "Which running event is lowest risk?",
        "q_bn": "কোন running event-এ risk সবচেয়ে কম?",
        "prompt_en": "Which running event is lowest risk?",
        "prompt_bn": "কোন running event-এ risk সবচেয়ে কম?",
    },
    "compare_top_events": {
        "q_en": "Compare top two running events",
        "q_bn": "চলমান সেরা দুটো event তুলনা করো",
        "prompt_en": "Compare top two running events",
        "prompt_bn": "চলমান সেরা দুটো event তুলনা করো",
    },
    "daily_brief_today": {
        "q_en": "Give me a personal plan for $200",
        "q_bn": "$200 budget-এ আজ কী করা উচিত?",
        "prompt_en": "Give me a personal plan for $200 budget",
        "prompt_bn": "$200 budget-এ আজ কী করা উচিত?",
    },
}


_RECOMMENDED_PROMPTS: frozenset[str] = frozenset(
    str(v.get(k) or "").strip()
    for v in _RECOMMENDED_CATALOG.values()
    for k in ("q_en", "q_bn", "prompt_en", "prompt_bn")
    if str(v.get(k) or "").strip()
)


def _uid_hash(user_id: int) -> str:
    return hashlib.sha256(str(int(user_id)).encode("utf-8")).hexdigest()[:8]


def _expand_human_multipliers(text: str) -> str:
    """Normalize Bengali digits + k/lakh/million shorthands into numeric form (never altering '$2' or '1h')."""
    s = (text or "").translate(_BN_TO_ASCII)
    s = re.sub(r"\s+", " ", s).strip()

    def _mul(match: re.Match[str], factor: int) -> str:
        raw_num = match.group(1).replace(",", "")
        try:
            val = Decimal(raw_num) * Decimal(factor)
            val_int = int(val) if val == val.to_integral_value() else float(val)
            return str(val_int)
        except Exception:  # noqa: BLE001
            return match.group(0)

    # e.g. 5k, 1.5k, $10k (skip 15m/1h/4h/1d; expand million/lakh/k safely)
    s = re.sub(r"(?<![A-Za-z0-9])(\d[\d,]*(?:\.\d+)?)\s*(?:million|mil)\b", lambda m: _mul(m, 1_000_000), s, flags=re.I)
    s = re.sub(r"(?<![A-Za-z0-9])(\d[\d,]*(?:\.\d+)?)\s*m\b(?!(?:in|init|inute|ark|s))", lambda m: _mul(m, 1_000_000), s, flags=re.I)
    s = re.sub(r"(?<![A-Za-z0-9])(\d[\d,]*(?:\.\d+)?)\s*(?:lakh|lac|লাখ|লক্ষ)(?=\s|$|[?!.,])", lambda m: _mul(m, 100_000), s, flags=re.I)
    s = re.sub(r"(?<![A-Za-z0-9])(\d[\d,]*(?:\.\d+)?)\s*মিলি[য়য]ন(?=\s|$|[?!.,])", lambda m: _mul(m, 1_000_000), s, flags=re.I)
    s = re.sub(r"(?<![A-Za-z0-9])(\d[\d,]*(?:\.\d+)?)\s*k\b", lambda m: _mul(m, 1_000), s, flags=re.I)
    return s


def _extract_volume_usd(raw_text: str) -> Decimal | None:
    """Extract requested volume in USD without mistaking leading list numbers (e.g. '2. 1,000 volume') for $2."""
    cleaned_txt = re.sub(r"^\s*[\d০-৯]+[.)]\s+", "", (raw_text or "").strip())
    cleaned_txt = _expand_human_multipliers(cleaned_txt)
    low = cleaned_txt.lower()
    # 1. Prefer explicit unit-tagged or $-prefixed amounts first
    explicit_patterns = (
        r"\$\s*([\d,]+(?:\.\d+)?)",
        r"([\d,]+(?:\.\d+)?)\s*(?:volume|volum|valume|vol|usdt|usd|ভলিউম|ডলার|টাকা)\b",
    )
    for pat in explicit_patterns:
        for m in re.finditer(pat, cleaned_txt, re.I):
            num_s = re.sub(r"[^0-9.]", "", m.group(1))
            try:
                v = Decimal(num_s)
                if v.is_finite() and v > 0:
                    return v
            except InvalidOperation:
                continue
    # 2. Fallback to numbers >= 50 or explicit volume context (ignore small list/season numbers)
    for m in re.finditer(r"([\d,]+(?:\.\d+)?)", cleaned_txt):
        num_s = re.sub(r"[^0-9.]", "", m.group(1))
        try:
            v = Decimal(num_s)
            if not v.is_finite() or v <= 0:
                continue
            if v >= Decimal("50"):
                return v
            if ("$" in cleaned_txt or "vol" in low or "valume" in low or "ভলিউম" in low) and v >= Decimal("10"):
                return v
        except InvalidOperation:
            continue
    return None


def dhaka_now(now_utc: datetime | None = None) -> datetime:
    base = now_utc or datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    return base.astimezone(DHAKA_TZ)


def dhaka_today(now_utc: datetime | None = None) -> date:
    return dhaka_now(now_utc).date()


def dhaka_hour(now_utc: datetime | None = None) -> int:
    return dhaka_now(now_utc).hour


def next_dhaka_midnight_text(lang: str) -> str:
    return "রাত ১২টা (ঢাকা, UTC+6)" if lang == "bn" else "midnight Dhaka (UTC+6)"


def detect_effective_lang(raw_text: str, user_lang: str | None) -> tuple[str, bool]:
    """Return (lang, is_banglish). Banglish consistently answers in natural Bengali (`bn`) with ASCII digits."""
    ul = "bn" if str(user_lang or "").lower().startswith("bn") else "en"
    txt = (raw_text or "").strip()
    has_bn_script = bool(re.search(r"[\u0980-\u09FF]", txt))
    is_banglish = bool(
        re.search(
            r"(?i)\b(?:koto|kon|kemon|dekhao|dekhi|dekhbo|lagbe|hobe|korbo|koro|korle|dile|amar|"
            r"ekhon|akta|ekta|ache|nai|naki|pabo|chole|cholche|choltese|parbo|chaibo|gula|gulo|"
            r"oitar|etar|shesh|sesh|kobe|baki|tahole|thakte|kivabe|kemne|ghonta|ghontar|diner|bodlao|kothay|dao)\b",
            txt,
        )
    )
    if has_bn_script:
        return "bn", False
    if is_banglish:
        return "bn", True
    is_clear_en = bool(
        re.search(
            r"(?i)\b(?:which|what|whats|when|where|how|why|who|whose|show|tell|give|explain|compare|should|would|could|please|right\s+now|currently|running|ending|today|my|your|is|are|the)\b",
            txt,
        )
        and len(re.findall(r"\b[a-z]{2,}\b", txt)) >= 3
    )
    if is_clear_en:
        return "en", False
    return ul, False


def _short_dhaka_time_label(dt: datetime | None, lang: str) -> str:
    if dt is None:
        return "এখন" if lang == "bn" else "now"
    d = dt.astimezone(DHAKA_TZ)
    hour_12 = d.strftime("%I").lstrip("0") or "12"
    minute = d.strftime("%M")
    if lang == "bn":
        h = d.hour
        if 4 <= h < 12:
            period = "সকাল"
        elif 12 <= h < 16:
            period = "দুপুর"
        elif 16 <= h < 19:
            period = "বিকাল"
        else:
            period = "রাত"
        return f"{period} {hour_12}:{minute}"
    ampm = d.strftime("%p")
    return f"{hour_12}:{minute} {ampm} Dhaka"


@dataclass
class AdvisorResponse:
    ok: bool = True
    kind: str = "answer"  # answer | clarify | confirm | refusal | limit | error | chart
    language: str = "en"
    title: str = ""
    subtitle: str = ""
    badge: str = ""
    body_text: str = ""
    html_text: str = ""
    rows: list[dict[str, str]] = field(default_factory=list)
    footnote: str = ""
    options: list[dict[str, Any]] = field(default_factory=list)
    confirm_action: dict[str, Any] | None = None
    chart: dict[str, Any] | None = None
    remaining: int = 0
    daily_limit: int = 3
    consumed_quota: bool = False
    follow_up_chips: list[str] = field(default_factory=list)
    recommended: dict[str, Any] | None = None

    def to_webapp_dict(self) -> dict[str, Any]:
        chart_meta: dict[str, Any] | None = None
        if self.chart:
            chart_meta = {
                "symbol": self.chart.get("symbol"),
                "name": self.chart.get("name"),
                "interval": self.chart.get("interval"),
                "caption": self.chart.get("caption_bn") if self.language == "bn" else self.chart.get("caption_en"),
                "price_text": self.chart.get("price_text"),
                "change_24h": self.chart.get("change_24h"),
                "listing_lines": self.chart.get("listing_lines") or [],
                "save_filename": self.chart.get("save_filename"),
                "token_id": self.chart.get("token_id"),
            }
        return {
            "ok": self.ok,
            "kind": self.kind,
            "language": self.language,
            "title": self.title,
            "subtitle": self.subtitle,
            "badge": self.badge,
            "body_text": self.body_text,
            "rows": self.rows,
            "footnote": self.footnote,
            "options": self.options,
            "confirm_action": self.confirm_action,
            "chart": chart_meta,
            "remaining": self.remaining,
            "daily_limit": self.daily_limit,
            "consumed_quota": self.consumed_quota,
            "follow_up_chips": self.follow_up_chips,
            "recommended": self.recommended,
        }


class AdvisorEngine:
    """Central BME Advisor coordinator enforcing accuracy, limits, clarify/confirm, charts & schedulers."""

    def __init__(
        self,
        *,
        db: Any,
        gemini: Any | None = None,
        market_data: Any | None = None,
        price_service: Any | None = None,
        subscription_service: Any | None = None,
        event_service: Any | None = None,
        notifier: Any | None = None,
        cache: Any | None = None,
        error_log: Any | None = None,
        owner_telegram_id: int | None = None,
    ) -> None:
        self.db = db
        self.gemini = gemini
        self.market_data = market_data
        self.price_service = price_service
        self.subscription_service = subscription_service
        self.event_service = event_service
        self.notifier = notifier
        self.cache = cache
        self.error_log = error_log
        self.owner_telegram_id = int(owner_telegram_id) if owner_telegram_id else None
        self._user_locks: dict[int, asyncio.Lock] = {}
        self._burst_history: dict[int, list[float]] = {}
        self._repeat_cache: dict[tuple[int, str], tuple[float, AdvisorResponse]] = {}
        self._last_success_at: datetime | None = None

    def _get_user_lock(self, user_id: int) -> asyncio.Lock:
        lk = self._user_locks.get(int(user_id))
        if lk is None:
            lk = asyncio.Lock()
            self._user_locks[int(user_id)] = lk
        return lk

    async def get_role(self, user_id: int) -> str:
        if self.owner_telegram_id and int(user_id) == self.owner_telegram_id:
            return "owner"
        try:
            adm = await self.db.get_admin(int(user_id))
            if adm:
                return "owner" if adm.get("role") == "owner" else "admin"
        except Exception:  # noqa: BLE001
            pass
        return "user"

    async def is_premium_user(self, user_id: int, role: str | None = None) -> bool:
        if role in ("owner", "admin") or (self.owner_telegram_id and int(user_id) == self.owner_telegram_id):
            return True
        if self.subscription_service is not None:
            try:
                return bool(await self.subscription_service.is_user_premium(int(user_id)))
            except Exception:  # noqa: BLE001
                pass
        try:
            sub = await self.db.get_subscription(int(user_id))
            if sub and str(sub.get("status") or "").lower() == "active":
                exp = sub.get("expires_at")
                if exp is None or exp > datetime.now(timezone.utc):
                    return True
        except Exception:  # noqa: BLE001
            pass
        return False

    async def get_user_quota_state(
        self, user_id: int, *, role: str | None = None, now_utc: datetime | None = None
    ) -> dict[str, Any]:
        eff_role = role or await self.get_role(user_id)
        is_prem = await self.is_premium_user(user_id, eff_role)
        settings = await self.db.get_advisor_settings()
        free_lim = int(settings.get("free_daily_limit", 3))
        prem_lim = int(settings.get("premium_daily_limit", 50))
        daily_limit = prem_lim if is_prem else free_lim
        today_d = dhaka_today(now_utc)
        used = int(await self.db.get_advisor_daily_usage(user_id, today_d))
        remaining = max(0, daily_limit - used)
        return {
            "advisor_enabled": bool(settings.get("advisor_enabled", True)),
            "daily_brief_hour_dhaka": int(settings.get("daily_brief_hour_dhaka", 9)),
            "free_daily_limit": free_lim,
            "premium_daily_limit": prem_lim,
            "daily_limit": daily_limit,
            "used_today": used,
            "remaining": remaining,
            "is_premium": is_prem,
            "role": eff_role,
            "usage_date_dhaka": today_d,
        }

    async def _charge_one_question(
        self, user_id: int, quota: dict[str, Any], now_utc: datetime | None = None
    ) -> tuple[bool, int, int]:
        limit = int(quota["daily_limit"])
        used_before = int(quota["used_today"])
        if limit <= 0 or used_before >= limit:
            return False, used_before, 0
        try:
            ok, new_count = await self.db.atomic_increment_advisor_daily_usage(
                user_id,
                quota["usage_date_dhaka"],
                limit=limit,
                premium_at_count=bool(quota["is_premium"]),
            )
            rem = max(0, limit - new_count)
            return ok, new_count, rem
        except Exception as exc:  # noqa: BLE001
            logger.warning("Advisor usage increment failed softly: %s: %s", type(exc).__name__, exc)
            return True, used_before, max(0, limit - used_before)

    async def get_recommended_questions(
        self, lang: str, *, now_utc: datetime | None = None
    ) -> dict[str, Any]:
        today_d = dhaka_today(now_utc)
        since_d = today_d - timedelta(days=TRENDING_WINDOW_DAYS)
        pins = await self.db.get_advisor_recommended_pins()
        rows = await self.db.list_advisor_trending_rows(since_d)

        hidden_set = {str(p["question_type"]) for p in pins if p.get("hidden")}
        pinned_rows = [
            p for p in pins
            if p.get("pinned") and not p.get("hidden") and str(p["question_type"]) in _RECOMMENDED_CATALOG
        ]
        pinned_rows.sort(key=lambda r: (r.get("sort_order") is None, r.get("sort_order") or 999, str(r["question_type"])))

        scores: dict[str, float] = {}
        for r in rows:
            qt = str(r.get("question_type") or "")
            if qt in hidden_set or qt not in _RECOMMENDED_CATALOG:
                continue
            row_d = r.get("day_dhaka")
            if isinstance(row_d, datetime):
                row_d = row_d.date()
            if not isinstance(row_d, date):
                continue
            age = max(0, (today_d - row_d).days)
            if age > TRENDING_WINDOW_DAYS:
                continue
            weight = max(0.0, (TRENDING_WINDOW_DAYS - age) / float(TRENDING_WINDOW_DAYS))
            scores[qt] = scores.get(qt, 0.0) + float(r.get("answer_count") or 0) * weight

        qualifying = [
            (qt, sc) for qt, sc in scores.items() if sc >= TRENDING_MIN_SCORE
        ]
        qualifying.sort(key=lambda item: (-item[1], item[0]))

        chosen_types: list[str] = []
        for p in pinned_rows:
            qt = str(p["question_type"])
            if qt not in chosen_types:
                chosen_types.append(qt)
            if len(chosen_types) >= 3:
                break
        for qt, _ in qualifying:
            if qt not in chosen_types:
                chosen_types.append(qt)
            if len(chosen_types) >= 3:
                break

        show_trending_badge = bool(pinned_rows or qualifying)
        defaults = ["best_event_now", "simulate_1000_vol", "list_my_alerts"]
        for qt in defaults:
            if qt not in hidden_set and qt not in chosen_types:
                chosen_types.append(qt)
            if len(chosen_types) >= 3:
                break

        items: list[dict[str, str]] = []
        for idx, qt in enumerate(chosen_types[:3], 1):
            meta = _RECOMMENDED_CATALOG[qt]
            label = meta["q_bn"] if lang == "bn" else meta["q_en"]
            prompt = meta["prompt_bn"] if lang == "bn" else meta["prompt_en"]
            items.append({
                "index": str(idx),
                "question_type": qt,
                "label": label,
                "prompt": prompt,
                "is_pinned": any(str(p["question_type"]) == qt for p in pinned_rows),
                "is_trending": any(q == qt for q, _ in qualifying),
            })

        return {
            "title": "Recommended প্রশ্ন" if lang == "bn" else "Recommended Questions",
            "subtitle": "এক click-এ উত্তর পাবেন" if lang == "bn" else "One click for instant answers",
            "badge": "TRENDING" if show_trending_badge else "",
            "show_trending_badge": show_trending_badge,
            "items": items,
        }

    async def get_session_bundle(
        self, user_id: int, *, surface: str = "bot", session_id: str | None = None, lang_hint: str | None = None
    ) -> dict[str, Any]:
        user = await self.db.get_user(int(user_id)) or {}
        lang = "bn" if str(lang_hint or user.get("language") or "en").lower().startswith("bn") else "en"
        quota = await self.get_user_quota_state(int(user_id))
        rec = await self.get_recommended_questions(lang)
        msgs = (await self.db.list_advisor_session_messages(int(user_id), session_id=session_id))[-24:] if session_id else []
        return {
            "language": lang,
            "quota": quota,
            "recommended": rec,
            "messages": msgs,
            "surface": surface,
        }

    async def close_session(self, user_id: int, *, session_id: str | None = None) -> int:
        deleted = await self.db.delete_advisor_session(int(user_id), session_id=session_id)
        try:
            await self.db.delete_advisor_context(int(user_id))
        except Exception:  # noqa: BLE001
            pass
        return deleted

    def health_snapshot(self) -> dict[str, Any]:
        gem_sum = self.gemini.status_summary() if self.gemini is not None and hasattr(self.gemini, "status_summary") else {}
        return {
            "advisor_gemini_keys_configured": int(gem_sum.get("keys_configured", 0)),
            "advisor_rotations_today": int(gem_sum.get("rotations_today", 0)),
            "advisor_last_success_at": self._last_success_at.isoformat() if self._last_success_at else None,
        }

    async def handle_non_text_input(self, user_id: int, *, lang: str = "en", surface: str = "bot") -> AdvisorResponse:
        quota = await self.get_user_quota_state(user_id)
        rem, lim = quota["remaining"], quota["daily_limit"]
        if lang == "bn":
            msg = (
                "এখানে শুধু লেখা (text) নেওয়া হয় — voice বা ছবি পাঠানো যাবে না।\n\n"
                "আপনার প্রশ্ন বা নির্দেশটা লিখে পাঠান।\n"
                f"<i>(আজকের বাকি প্রশ্ন: {rem}/{lim} — কোনো চার্জ কাটেনি)</i>"
            )
        else:
            msg = (
                "Text input only — voice messages and images are not supported here.\n\n"
                "Please type your question or instruction.\n"
                f"<i>(Remaining today: {rem}/{lim} — no question counted)</i>"
            )
        return AdvisorResponse(
            ok=False,
            kind="refusal",
            language=lang,
            title="Text only" if lang == "en" else "শুধু লেখা নেওয়া হয়",
            body_text=msg,
            html_text=msg,
            remaining=rem,
            daily_limit=lim,
            consumed_quota=False,
        )

    def _refusal_response(self, kind: str, lang: str, quota: dict[str, Any]) -> AdvisorResponse:
        rem, lim = int(quota["remaining"]), int(quota["daily_limit"])
        if kind == "wallet":
            if lang == "bn":
                txt = (
                    "নিরাপত্তার জন্য Advisor থেকে payment wallet বা seed/key দেখা বা বদলানো সম্পূর্ণ বন্ধ।\n\n"
                    "যেকোনো wallet পরিবর্তন সরাসরি নিরাপদ সার্ভার কনফিগ থেকে করতে হবে। "
                    f"(আজকের {rem}/{lim} প্রশ্ন অক্ষত আছে)"
                )
            else:
                txt = (
                    "For security reasons, viewing or changing any payment wallet, seed phrase, or private key via BME Advisor is strictly disabled for every role.\n\n"
                    f"No question was counted ({rem}/{lim} remaining)."
                )
        elif kind == "security":
            if lang == "bn":
                txt = (
                    "দুঃখিত — আমি কখনোই seed phrase, private key, Binance login/2FA চাই না বা নিই না, "
                    "এবং ফ্রি প্রিমিয়াম বা পেমেন্ট বাইপাস করি না।\n\n"
                    f"এটি read-only তথ্য ও নিরাপদ বট সেটিংসে কাজ করে। (বাকি প্রশ্ন: {rem}/{lim})"
                )
            else:
                txt = (
                    "Sorry — BME Advisor is strictly read-only on Binance and will never accept seed phrases, "
                    "private keys, passwords, 2FA codes, or bypass Premium payment rules.\n\n"
                    f"No question was counted ({rem}/{lim} remaining)."
                )
        elif kind == "scope":
            if lang == "bn":
                txt = (
                    "আমি এই bot-এর বাইরের অন্য কোনো বিষয় জানি না। "
                    "এই bot সম্পর্কে বা bot-এর ভিতরের কোনো data জানার থাকলে বলুন।"
                )
            else:
                txt = (
                    "I do not know about topics outside this bot. "
                    "Please ask about this bot or any data inside this bot."
                )
        else:
            txt = "Action unavailable."
        return AdvisorResponse(
            ok=False,
            kind="refusal",
            language=lang,
            title="Notice" if lang == "en" else "নিরাপত্তা ও সীমা",
            body_text=txt,
            html_text=escape(txt),
            remaining=rem,
            daily_limit=lim,
            consumed_quota=False,
        )

    def _limit_reached_response(self, lang: str, quota: dict[str, Any]) -> AdvisorResponse:
        lim = int(quota["daily_limit"])
        is_prem = bool(quota["is_premium"])
        reset_s = next_dhaka_midnight_text(lang)
        if lang == "bn":
            extra = "এখনো প্রিমিয়াম না নিলে প্রোফাইল থেকে প্রিমিয়াম নিতে পারেন।" if not is_prem else ""
            txt = f"আজকের {lim}টি প্রশ্নের লিমিট শেষ হয়েছে। রিসেট হবে {reset_s}। {extra}".strip()
        else:
            extra = "You can upgrade to Premium from Profile for a higher daily limit." if not is_prem else ""
            txt = f"You have used all {lim} Advisor questions for today. Resets at {reset_s}. {extra}".strip()
        return AdvisorResponse(
            ok=False,
            kind="limit",
            language=lang,
            title="Daily Limit Reached" if lang == "en" else "আজকের লিমিট শেষ",
            body_text=txt,
            html_text=escape(txt),
            remaining=0,
            daily_limit=lim,
            consumed_quota=False,
        )

    async def _record_advisor_error(
        self,
        *,
        user_id: int,
        surface: str,
        stage: str,
        exc: BaseException,
        lang: str = "en",
        remaining: int = 0,
        daily_limit: int = 3,
    ) -> AdvisorResponse:
        log_id: str | None = None
        if self.error_log is not None:
            try:
                entry = await self.error_log.log(
                    severity="ERROR",
                    component="advisor",
                    error_type=type(exc).__name__,
                    message=f"Advisor {stage} failed (surface={surface}, uid={_uid_hash(user_id)}): {exc}",
                    exc=exc,
                    bot_action="returned safe deterministic Advisor error card",
                )
                log_id = (entry or {}).get("log_id") if isinstance(entry, dict) else None
            except Exception:  # noqa: BLE001
                pass
        if lang == "bn":
            msg = "দুঃখিত, BME Advisor এখন উত্তর দিতে সাময়িক সমস্যায় পড়েছে — একটু পর আবার চেষ্টা করুন।"
            title = "সাময়িক সমস্যা"
        else:
            msg = "Sorry, BME Advisor hit a temporary issue processing that request — please try again."
            title = "Temporary Issue"
        if log_id:
            msg = f"{msg}\nLog ID: {log_id}"
        return AdvisorResponse(
            ok=False,
            kind="error",
            language=lang,
            title=title,
            body_text=msg,
            html_text=f"<b>{escape(title)}</b>\n{escape(msg)}",
            remaining=remaining,
            daily_limit=daily_limit,
            consumed_quota=False,
        )

    async def process_message(
        self,
        *,
        user_id: int,
        text: str,
        surface: str = "bot",
        session_id: str | None = None,
        now_utc: datetime | None = None,
        skip_charge: bool = False,
        is_recommended: bool = False,
    ) -> AdvisorResponse:
        t0 = time.monotonic()
        ground_ms = 0.0
        gemini_ms = 0.0
        outcome = "ok"
        lang = "en"
        quota: dict[str, Any] = {"remaining": 0, "daily_limit": 3}
        raw_txt = (text or "").strip()
        clean_prompt = re.sub(r"^\s*\d+[.)]\s+", "", raw_txt).strip()
        eff_rec = bool(is_recommended or (raw_txt in _RECOMMENDED_PROMPTS) or (clean_prompt in _RECOMMENDED_PROMPTS))
        try:
            user = await self.db.get_user(int(user_id)) or {}
            lang, _is_banglish = detect_effective_lang(clean_prompt or raw_txt, user.get("language"))
            role = await self.get_role(int(user_id))
            quota = await self.get_user_quota_state(int(user_id), role=role, now_utc=now_utc)

            # Surface gate (WebApp always Premium-only; Bot checks feature flag)
            if surface == "webapp":
                if not quota["is_premium"]:
                    txt = (
                        "BME Advisor (WebApp) শুধুমাত্র Premium ব্যবহারকারীদের জন্য।"
                        if lang == "bn"
                        else "BME Advisor in the WebApp is exclusively for Premium members."
                    )
                    outcome = "refusal_premium"
                    return AdvisorResponse(
                        ok=False, kind="refusal", language=lang,
                        title="Premium Required", body_text=txt, html_text=escape(txt),
                        remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
                    )
            else:
                if self.subscription_service is not None:
                    allowed = await self.subscription_service.has_feature_access(int(user_id), "bme_advisor", role=role)
                    if not allowed:
                        txt = (
                            "BME Advisor ব্যবহার করতে Premium প্রয়োজন।"
                            if lang == "bn"
                            else "Premium access is required for BME Advisor."
                        )
                        outcome = "refusal_premium"
                        return AdvisorResponse(
                            ok=False, kind="refusal", language=lang,
                            title="Premium Required", body_text=txt, html_text=escape(txt),
                            remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
                        )

            # Admin emergency brake
            if not quota["advisor_enabled"]:
                txt = (
                    "অ্যাডমিন সাময়িকভাবে BME Advisor বন্ধ রেখেছেন। কিছুক্ষণ পর চেষ্টা করুন।"
                    if lang == "bn"
                    else "BME Advisor is temporarily paused by an admin. Please check back soon."
                )
                outcome = "paused"
                return AdvisorResponse(
                    ok=False, kind="refusal", language=lang,
                    title="Temporarily Paused", body_text=txt, html_text=escape(txt),
                    remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
                )

            # Empty or oversized text
            if not raw_txt:
                outcome = "non_text"
                return await self.handle_non_text_input(user_id, lang=lang, surface=surface)
            if len(raw_txt) > MAX_ADVISOR_INPUT_CHARS:
                txt = (
                    f"অনুগ্রহ করে {MAX_ADVISOR_INPUT_CHARS} অক্ষরের মধ্যে লিখে পাঠান। (প্রশ্ন কাটা হয়নি)"
                    if lang == "bn"
                    else f"Please keep your question under {MAX_ADVISOR_INPUT_CHARS} characters. (No question counted)"
                )
                outcome = "too_long"
                return AdvisorResponse(
                    ok=False, kind="refusal", language=lang,
                    title="Too Long", body_text=txt, html_text=escape(txt),
                    remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
                )

            # Hard security & wallet exclusion checks BEFORE limits or Gemini (0 charge)
            if _WALLET_SENSITIVE_RE.search(raw_txt):
                outcome = "refusal_wallet"
                return self._refusal_response("wallet", lang, quota)
            if _SECURITY_REFUSAL_RE.search(raw_txt):
                outcome = "refusal_security"
                return self._refusal_response("security", lang, quota)

            ctx = await self.db.get_advisor_context(int(user_id), now_utc=now_utc)
            has_open_ctx = bool(ctx)

            # Scope lock fast-reject ONLY when unambiguously off-topic; otherwise Stage B understands messy phrasing
            if _OUT_OF_SCOPE_RE.search(raw_txt) and not _INSCOPE_RE.search(raw_txt):
                outcome = "refusal_scope"
                return self._refusal_response("scope", lang, quota)

            # Daily limit check
            if not skip_charge and (quota["daily_limit"] <= 0 or quota["remaining"] <= 0):
                outcome = "limit_reached"
                return self._limit_reached_response(lang, quota)

            # Stage A: Normalise whitespace, Bengali digits, and k/lakh/million shorthands
            norm_text = _expand_human_multipliers(clean_prompt or raw_txt)

            # Burst & repeat-cache check (under per-user lock with strict timeout so queues never wedge)
            lock = self._get_user_lock(int(user_id))
            async with lock:
                now_m = time.monotonic()
                hist = [ts for ts in self._burst_history.get(int(user_id), []) if (now_m - ts) < 60.0]
                if len(hist) >= BURST_MAX_PER_MIN:
                    txt = (
                        "ধীরে বলুন — ১ মিনিটে সর্বোচ্চ ৫টি প্রশ্ন পাঠানো যায়।"
                        if lang == "bn"
                        else "Please slow down — maximum 5 questions per minute."
                    )
                    outcome = "cooldown"
                    return AdvisorResponse(
                        ok=False, kind="limit", language=lang,
                        title="Cooldown", body_text=txt, html_text=escape(txt),
                        remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
                    )
                hist.append(now_m)
                self._burst_history[int(user_id)] = hist

                ctx_sig = f"{(ctx or {}).get('event_id') or ''}:{(ctx or {}).get('token') or ''}"
                norm_key = (int(user_id), re.sub(r"\s+", " ", norm_text.lower()) + "|" + ctx_sig)
                cached = self._repeat_cache.get(norm_key)
                if cached and (now_m - cached[0]) < REPEAT_CACHE_TTL_SECONDS:
                    resp = cached[1]
                    resp.consumed_quota = False
                    resp.remaining = quota["remaining"]
                    outcome = "repeat_cache"
                    return resp

                stage_timings: dict[str, float] = {}
                charge_rec: dict[str, Any] = {"charged": False, "user_id": int(user_id), "usage_date": dhaka_today(now_utc)}
                c_tok = _ACTIVE_CHARGE_CTX.set(charge_rec)
                try:
                    try:
                        resp = await asyncio.wait_for(
                            self._route_and_execute(
                                user_id=int(user_id),
                                raw_text=clean_prompt or raw_txt,
                                norm_text=norm_text,
                                lang=lang,
                                role=role,
                                surface=surface,
                                session_id=session_id,
                                quota=quota,
                                ctx=ctx,
                                now_utc=now_utc,
                                skip_charge=skip_charge,
                                skip_gemini=eff_rec,
                                timings=stage_timings,
                            ),
                            timeout=ADVISOR_PROCESS_BUDGET_SECONDS,
                        )
                    except (asyncio.TimeoutError, TimeoutError):
                        logger.warning(
                            "Advisor process_message hit %.1fs budget (surface=%s uid=%s) — falling back deterministically",
                            ADVISOR_PROCESS_BUDGET_SECONDS,
                            surface,
                            _uid_hash(user_id),
                        )
                        if charge_rec.get("charged") and hasattr(self.db, "rollback_advisor_daily_usage"):
                            try:
                                await self.db.rollback_advisor_daily_usage(int(user_id), charge_rec["usage_date"])
                                charge_rec["charged"] = False
                            except Exception:  # noqa: BLE001
                                pass
                        resp = await asyncio.wait_for(
                            self._route_and_execute(
                                user_id=int(user_id),
                                raw_text=clean_prompt or raw_txt,
                                norm_text=norm_text,
                                lang=lang,
                                role=role,
                                surface=surface,
                                session_id=session_id,
                                quota=quota,
                                ctx=ctx,
                                now_utc=now_utc,
                                skip_charge=True,
                                skip_gemini=True,
                                timings=stage_timings,
                                db_only_ground=True,
                            ),
                            timeout=2.5,
                        )
                        resp.consumed_quota = False
                        resp.remaining = int(quota.get("remaining", 0))
                        if resp.kind == "answer" and resp.body_text:
                            t_note = (
                                "\n(ℹ️ বিস্তারিত AI ব্যাখ্যা এই মুহূর্তে তৈরি করা যায়নি — সরাসরি যাচাইকৃত তথ্য দেওয়া হলো।)"
                                if lang == "bn"
                                else "\n(ℹ️ Detailed explanation could not be prepared right now — showing verified data directly.)"
                            )
                            if "তৈরি করা যায়নি" not in resp.body_text and "could not be prepared" not in resp.body_text:
                                resp.body_text = resp.body_text + t_note
                                resp.html_text = escape(resp.body_text)
                finally:
                    _ACTIVE_CHARGE_CTX.reset(c_tok)
                ground_ms = float(stage_timings.get("ground_ms", 0.0))
                gemini_ms = float(stage_timings.get("gemini_ms", 0.0))
                # Ensure ASCII digits 0-9 across Advisor event/reward/countdown/chart responses (preserve personal-plan 30-day phrasing)
                if resp.title and resp.title != "ব্যক্তিগত প্ল্যান":
                    resp.title = resp.title.translate(_BN_TO_ASCII)
                    if resp.body_text:
                        resp.body_text = resp.body_text.translate(_BN_TO_ASCII)
                    if resp.html_text:
                        resp.html_text = resp.html_text.translate(_BN_TO_ASCII)
                    if resp.rows:
                        resp.rows = [
                            {k: (v.translate(_BN_TO_ASCII) if isinstance(v, str) else v) for k, v in row.items()}
                            for row in resp.rows
                        ]
                outcome = f"{resp.kind}:{'ok' if resp.ok else 'err'}"
                if resp.ok and resp.kind in ("answer", "chart"):
                    self._repeat_cache[norm_key] = (now_m, resp)
                if session_id and resp.ok:
                    await self._record_session_turn(int(user_id), session_id, clean_prompt or raw_txt, resp, now_utc=now_utc)
                return resp
        except Exception as exc:  # noqa: BLE001
            outcome = f"err:{type(exc).__name__}"
            if "charge_rec" in locals() and charge_rec.get("charged") and hasattr(self.db, "rollback_advisor_daily_usage"):
                try:
                    await self.db.rollback_advisor_daily_usage(int(user_id), charge_rec["usage_date"])
                except Exception:  # noqa: BLE001
                    pass
            logger.warning(
                "Advisor process_message recovered from error (surface=%s uid=%s rec=%s): %s: %s",
                surface,
                _uid_hash(user_id),
                eff_rec,
                type(exc).__name__,
                exc,
            )
            return await self._record_advisor_error(
                user_id=user_id,
                surface=surface,
                stage="process_message",
                exc=exc,
                lang=lang,
                remaining=int(quota.get("remaining", 0)),
                daily_limit=int(quota.get("daily_limit", 3)),
            )
        finally:
            total_ms = max(0.0, (time.monotonic() - t0) * 1000.0)
            logger.info(
                "advisor_question surface=%s uid=%s rec=%s lang=%s resolve_ms=%.1f ground_ms=%.1f gemini_ms=%.1f outcome=%s",
                surface,
                _uid_hash(user_id),
                int(eff_rec),
                lang,
                total_ms,
                ground_ms,
                gemini_ms,
                outcome,
            )

    async def _record_session_turn(
        self,
        user_id: int,
        session_id: str,
        user_text: str,
        resp: AdvisorResponse,
        *,
        now_utc: datetime | None = None,
    ) -> None:
        exp = (now_utc or datetime.now(timezone.utc)) + timedelta(hours=6)
        try:
            await self.db.append_advisor_session_message(
                user_id=user_id,
                session_id=session_id,
                role="user",
                text=user_text,
                session_expires_at=exp,
            )
            await self.db.append_advisor_session_message(
                user_id=user_id,
                session_id=session_id,
                role="assistant",
                text=resp.body_text or resp.title or "",
                answer_payload=resp.to_webapp_dict(),
                session_expires_at=exp,
            )
        except Exception:  # noqa: BLE001
            pass

    async def _save_context(
        self, user_id: int, ctx_data: dict[str, Any], *, now_utc: datetime | None = None
    ) -> None:
        exp = (now_utc or datetime.now(timezone.utc)) + timedelta(hours=6)
        try:
            await self.db.upsert_advisor_context(int(user_id), ctx_data, expires_at=exp)
        except Exception:  # noqa: BLE001
            pass

    async def _charge_and_record_trending(
        self,
        *,
        user_id: int,
        quota: dict[str, Any],
        q_type: str | None,
        lang: str,
        skip_charge: bool,
        now_utc: datetime | None = None,
    ) -> int:
        if skip_charge:
            rem = int(quota["remaining"])
        else:
            ok, _, rem = await self._charge_one_question(user_id, quota, now_utc=now_utc)
            if ok:
                c_ctx = _ACTIVE_CHARGE_CTX.get()
                if c_ctx is not None:
                    c_ctx["charged"] = True
            else:
                rem = 0
        if q_type and q_type in _RECOMMENDED_CATALOG:
            try:
                await self.db.increment_advisor_trending(q_type, lang, dhaka_today(now_utc))
            except Exception:  # noqa: BLE001
                pass
        return rem

    async def _build_clarification(
        self,
        *,
        user_id: int,
        surface: str,
        intent: str,
        prompt_text: str,
        options: list[dict[str, Any]],
        lang: str,
        quota: dict[str, Any],
        now_utc: datetime | None = None,
    ) -> AdvisorResponse:
        token = uuid.uuid4().hex[:16]
        exp = (now_utc or datetime.now(timezone.utc)) + timedelta(minutes=15)
        full_opts = list(options)
        full_opts.append({
            "label": "অন্য কিছু" if lang == "bn" else "Something else",
            "primary": False,
            "choice_index": len(full_opts),
            "is_escape": True,
        })
        for idx, opt in enumerate(full_opts):
            opt["token"] = token
            opt["choice_index"] = idx
        try:
            await self.db.create_advisor_pending_action(
                token=token,
                user_id=user_id,
                surface=surface,
                pending_kind="clarify",
                intent=intent,
                parameters={"prompt": prompt_text},
                options_json=full_opts,
                expires_at=exp,
            )
        except Exception as exc:  # noqa: BLE001
            return await self._record_action_persistence_failure(
                user_id=user_id, surface=surface, stage="build_clarification",
                exc=exc, lang=lang, quota=quota,
            )
        return AdvisorResponse(
            ok=True,
            kind="clarify",
            language=lang,
            title="একটু নিশ্চিত করুন" if lang == "bn" else "Please clarify",
            body_text=prompt_text,
            html_text=escape(prompt_text),
            options=full_opts,
            remaining=quota["remaining"],
            daily_limit=quota["daily_limit"],
            consumed_quota=False,
        )

    async def _record_action_persistence_failure(
        self,
        *,
        user_id: int,
        surface: str,
        stage: str,
        exc: BaseException,
        lang: str,
        quota: dict[str, Any],
    ) -> AdvisorResponse:
        c_ctx = _ACTIVE_CHARGE_CTX.get()
        if c_ctx and c_ctx.get("charged") and hasattr(self.db, "rollback_advisor_daily_usage"):
            try:
                await self.db.rollback_advisor_daily_usage(int(user_id), c_ctx["usage_date"])
                c_ctx["charged"] = False
            except Exception:  # noqa: BLE001
                pass
        log_id: str | None = None
        if self.error_log is not None:
            try:
                entry = await self.error_log.log(
                    severity="ERROR",
                    component="advisor",
                    error_type=type(exc).__name__,
                    message=f"Advisor action persistence failed at {stage} (surface={surface}, uid={_uid_hash(user_id)}): {exc}",
                    exc=exc,
                    bot_action="aborted confirmation card so nothing half-persisted; zero quota consumed",
                )
                log_id = (entry or {}).get("log_id") if isinstance(entry, dict) else None
            except Exception:  # noqa: BLE001
                pass
        msg = (
            "দুঃখিত, এই অ্যাকশনটি সেভ করা যায়নি — কোনো পরিবর্তন হয়নি। অনুগ্রহ করে আবার চেষ্টা করুন।"
            if lang == "bn"
            else "Could not save that action — nothing was changed. Please try again."
        )
        if log_id:
            msg = f"{msg}\nLog ID: {log_id}"
        return AdvisorResponse(
            ok=False,
            kind="error",
            language=lang,
            title="Action Not Saved" if lang == "en" else "অ্যাকশন সেভ হয়নি",
            body_text=msg,
            html_text=escape(msg),
            remaining=int(quota.get("remaining", 0)),
            daily_limit=int(quota.get("daily_limit", 3)),
            consumed_quota=False,
        )

    async def _build_confirmation(
        self,
        *,
        user_id: int,
        surface: str,
        intent: str,
        summary_text: str,
        parameters: dict[str, Any],
        lang: str,
        quota: dict[str, Any],
        now_utc: datetime | None = None,
    ) -> AdvisorResponse:
        token = uuid.uuid4().hex[:16]
        exp = (now_utc or datetime.now(timezone.utc)) + timedelta(minutes=15)
        try:
            await self.db.create_advisor_pending_action(
                token=token,
                user_id=user_id,
                surface=surface,
                pending_kind="confirm",
                intent=intent,
                parameters=parameters,
                options_json=[],
                expires_at=exp,
            )
        except Exception as exc:  # noqa: BLE001
            return await self._record_action_persistence_failure(
                user_id=user_id, surface=surface, stage="build_confirmation",
                exc=exc, lang=lang, quota=quota,
            )
        yes_lbl = "হ্যাঁ, করুন" if lang == "bn" else "Yes, do it"
        no_lbl = "বাদ দিন" if lang == "bn" else "Cancel"
        return AdvisorResponse(
            ok=True,
            kind="confirm",
            language=lang,
            title="নিশ্চিত করুন" if lang == "bn" else "Confirm Action",
            body_text=summary_text,
            html_text=escape(summary_text),
            confirm_action={
                "token": token,
                "intent": intent,
                "summary": summary_text,
                "confirm_label": yes_lbl,
                "cancel_label": no_lbl,
            },
            remaining=quota["remaining"],
            daily_limit=quota["daily_limit"],
            consumed_quota=False,
        )

    async def resolve_clarification(
        self,
        *,
        user_id: int,
        token: str,
        choice_index: int,
        surface: str = "bot",
        now_utc: datetime | None = None,
    ) -> AdvisorResponse:
        user = await self.db.get_user(int(user_id)) or {}
        lang = "bn" if str(user.get("language") or "en").lower().startswith("bn") else "en"
        role = await self.get_role(int(user_id))
        quota = await self.get_user_quota_state(int(user_id), role=role, now_utc=now_utc)
        row = await self.db.consume_advisor_pending_action(token, int(user_id), surface=surface, now_utc=now_utc)
        if not row or row.get("pending_kind") != "clarify":
            txt = "বাটনটির মেয়াদ শেষ হয়ে গেছে — আবার লিখুন।" if lang == "bn" else "This option has expired — please type again."
            return AdvisorResponse(
                ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt),
                remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
            )
        opts = list(row.get("options_json") or [])
        if choice_index < 0 or choice_index >= len(opts):
            txt = "অবৈধ বাটন — আবার চেষ্টা করুন।" if lang == "bn" else "Invalid option."
            return AdvisorResponse(
                ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt),
                remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
            )
        picked = opts[choice_index]
        if picked.get("is_escape"):
            txt = "ঠিক আছে, আপনি কী চান সেটা নিজে লিখে পাঠান।" if lang == "bn" else "Got it — type what you'd like instead."
            return AdvisorResponse(
                ok=True, kind="answer", language=lang, title="BME Advisor",
                body_text=txt, html_text=escape(txt),
                remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
            )

        action_type = str(picked.get("action_type") or "")
        if action_type == "chart_symbol":
            return await self._answer_chart_query(
                user_id=user_id,
                raw_text=f"{picked.get('symbol')} {picked.get('interval') or '1h'} chart",
                token_override=picked.get("token_dict"),
                interval_override=str(picked.get("interval") or "1h"),
                lang=lang,
                surface=surface,
                quota=quota,
                now_utc=now_utc,
                skip_charge=False,
            )
        if action_type == "re_ask":
            return await self.process_message(
                user_id=user_id,
                text=str(picked.get("prompt") or ""),
                surface=surface,
                now_utc=now_utc,
                skip_charge=False,
            )
        if action_type == "confirm_payload":
            return await self._build_confirmation(
                user_id=user_id,
                surface=surface,
                intent=str(picked.get("intent") or ""),
                summary_text=str(picked.get("summary") or ""),
                parameters=dict(picked.get("parameters") or {}),
                lang=lang,
                quota=quota,
                now_utc=now_utc,
            )
        txt = "ঠিক আছে।" if lang == "bn" else "Done."
        return AdvisorResponse(
            ok=True, kind="answer", language=lang, body_text=txt, html_text=escape(txt),
            remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
        )

    async def resolve_confirmation(
        self,
        *,
        user_id: int,
        token: str,
        confirmed: bool,
        surface: str = "bot",
        now_utc: datetime | None = None,
    ) -> AdvisorResponse:
        user = await self.db.get_user(int(user_id)) or {}
        lang = "bn" if str(user.get("language") or "en").lower().startswith("bn") else "en"
        role = await self.get_role(int(user_id))
        quota = await self.get_user_quota_state(int(user_id), role=role, now_utc=now_utc)
        row = await self.db.consume_advisor_pending_action(token, int(user_id), surface=surface, now_utc=now_utc)
        if not row or row.get("pending_kind") != "confirm":
            txt = "বাটনটির মেয়াদ শেষ বা আগেই ব্যবহৃত হয়েছে।" if lang == "bn" else "This confirmation expired or was already used."
            return AdvisorResponse(
                ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt),
                remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
            )
        if not confirmed:
            txt = "বাদ দেওয়া হয়েছে — কোনো পরিবর্তন হয়নি।" if lang == "bn" else "Cancelled — nothing was changed."
            return AdvisorResponse(
                ok=True, kind="answer", language=lang, title="Cancelled" if lang == "en" else "বাতিল",
                body_text=txt, html_text=escape(txt),
                remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
            )

        intent = str(row.get("intent") or "")
        params = dict(row.get("parameters") or {})
        return await self._execute_confirmed_action(
            user_id=user_id,
            role=role,
            intent=intent,
            params=params,
            lang=lang,
            surface=surface,
            quota=quota,
            now_utc=now_utc,
        )

    async def _call_gemini_json(
        self,
        *,
        feature: str,
        system_instruction: str,
        user_prompt: str,
        max_output_tokens: int,
        timeout_s: float,
    ) -> tuple[dict[str, Any] | None, str]:
        """Call Gemini JSON helper bounded cleanly by timeout_s; returns (parsed_dict_or_none, failure_reason)."""
        if self.gemini is None or not hasattr(self.gemini, "generate_advisor_json"):
            return None, "gemini_unavailable"
        if hasattr(self.gemini, "enabled") and not getattr(self.gemini, "enabled", True):
            return None, "gemini_disabled"
        try:
            coro = self.gemini.generate_advisor_json(
                feature=feature,
                system_instruction=system_instruction,
                user_prompt=user_prompt,
                max_output_tokens=max_output_tokens,
                bypass_cache=True,
                request_timeout=timeout_s,
            )
        except TypeError:
            coro = self.gemini.generate_advisor_json(
                feature=feature,
                system_instruction=system_instruction,
                user_prompt=user_prompt,
                max_output_tokens=max_output_tokens,
                bypass_cache=True,
            )
        try:
            res = await asyncio.wait_for(coro, timeout=float(timeout_s) + 0.25)
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning("Advisor Gemini timeout (feature=%s timeout=%.1fs)", feature, timeout_s)
            return None, "timeout"
        except Exception as exc:  # noqa: BLE001
            logger.warning("Advisor Gemini error (feature=%s): %s: %s", feature, type(exc).__name__, exc)
            return None, f"error:{type(exc).__name__}"
        if not isinstance(res, dict):
            last_f = getattr(self.gemini, "last_failure", None)
            cat = getattr(last_f, "category", None) if last_f else None
            return None, str(cat or "empty_response")
        return res, ""

    def _looks_bot_related(
        self, norm_text: str, ctx: dict[str, Any] | None, snap: AdvisorSnapshot | None
    ) -> bool:
        low = norm_text.lower()
        has_inscope = bool(_INSCOPE_RE.search(norm_text) or is_official_binance_url(norm_text))
        if _OUT_OF_SCOPE_RE.search(norm_text) and not has_inscope:
            return False
        if has_inscope:
            return True
        if ctx and len(norm_text) <= 80 and not _OUT_OF_SCOPE_RE.search(norm_text):
            return True
        if snap is not None:
            for ev in snap.events:
                tok = (ev.prize_token or "").lower()
                if tok and len(tok) >= 2 and re.search(rf"\b{re.escape(tok)}\b", low):
                    return True
                for w in re.findall(r"[a-z0-9]{3,}", (ev.short_title_en or "").lower()):
                    if w in low and w not in ("spot", "alpha", "binance", "event"):
                        return True
        return False

    def _fallback_deterministic_understand(
        self,
        *,
        norm_text: str,
        raw_text: str,
        ctx: dict[str, Any] | None,
        snap: AdvisorSnapshot,
    ) -> dict[str, Any]:
        """Deterministic fallback Stage B over normalized text when skip_gemini=True or Gemini unavailable."""
        low = norm_text.lower()
        entities: dict[str, Any] = {
            "event_hint": None,
            "category": None,
            "event_type": None,
            "season_number": None,
            "token": None,
            "volume_usd": None,
            "budget_usd": None,
            "chart_interval": None,
            "target_price_usd": None,
            "alert_direction": None,
            "alert_action": None,
            "setting_target": None,
            "setting_value": None,
            "is_count_query": bool(re.search(r"(?i)(?:কতগুলো|কয়টা|কয়টা|how\s*many|count|koyta|koto\s*gulo|koto\s*ta\s*(?:event|ইভেন্ট))", low)),
            "uses_session_context": False,
        }

        sm = re.search(r"(?:season|সিজন|সেশন)\s*(\d+)|\bs(\d+)\b", low)
        if sm:
            entities["season_number"] = int(sm.group(1) or sm.group(2))
        if re.search(r"(?i)\b(?:spot|tourn[a-z]*|tornament|internal)\b|স্পট|টুর্নামেন্ট|ইন্টারনাল", low):
            entities["category"] = "internal"
            entities["event_type"] = "spot_tournament"
        elif re.search(r"(?i)\b(?:alpha)\b|আলফা", low):
            entities["category"] = "alpha"
            if re.search(r"(?i)comp|trading|top\s*2000", low):
                entities["event_type"] = "alpha_trading"
            elif re.search(r"(?i)points?|airdrop|tge|box|পয়েন্ট|পয়েন্ট", low):
                entities["event_type"] = "alpha_points"
        elif re.search(r"(?i)\b(?:defi|vault|nfxcf|rwa)\b|ডিফাই|ভল্ট", low):
            entities["category"] = "web3"
            entities["event_type"] = "defi"
        elif re.search(r"(?i)\b(?:booster)\b|বুস্টার", low):
            entities["category"] = "web3"
            entities["event_type"] = "booster"
        elif re.search(r"(?i)\b(?:pre[- ]?tge)\b|প্রি[- ]?টিজিই", low):
            entities["category"] = "web3"
            entities["event_type"] = "pre_tge"
        elif re.search(r"(?i)\b(?:web3|ওয়েব3|ওয়েব3)\b|ওয়েব৩|ওয়েব৩", low):
            entities["category"] = "web3"
        vol = _extract_volume_usd(raw_text)
        if vol is not None:
            entities["volume_usd"] = str(vol)

        # Wallet & security check
        if _WALLET_SENSITIVE_RE.search(raw_text) or (
            re.search(r"(?i)\bwallet\b|ওয়ালেট", low)
            and re.search(r"(?i)address|addr|pay|deposit|receive|owner|show|dekhao|edit|change|bodlao|kothay|lagbe|amar", low)
        ):
            return {"intent": "wallet_refusal", "confidence": 0.99, "second_intent": "", "second_confidence": 0.0, "entities": entities}

        # Admin/Owner control keywords
        if re.search(r"(?i)(?:appoint|add|remove)\s+admin", low):
            return {"intent": "owner_manage_admin", "confidence": 0.95, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:advisor\s+stats|gemini\s+slots?|key\s+health|key\s+status)", low):
            return {"intent": "admin_stats", "confidence": 0.95, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:set|change)\s+(free|premium)\s+(?:(?:advisor|daily)\s+)?limit\s+(?:to\s+)?(\d+)", low):
            return {"intent": "admin_set_limit", "confidence": 0.95, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:pin|unpin|hide|unhide)\s+(?:trending|recommended)\s+", low):
            return {"intent": "admin_pin_trending", "confidence": 0.95, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(enable|disable|pause|resume)\s+(?:bme\s+)?advisor", low):
            return {"intent": "admin_toggle_advisor", "confidence": 0.95, "second_intent": "", "second_confidence": 0.0, "entities": entities}

        # User mutations / settings
        if re.search(r"(?i)(?:watch\s+this|watch\s+event|unwatch|ওয়াচ\s*কর|ওয়াচ\s*বন্ধ)", low):
            return {"intent": "watch_event", "confidence": 0.92, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:mark\s*joined|add\s*to\s*my\s*events|remove\s*from\s*my\s*events|join\s*করেছি|ক্লেইম\s*রিমাইন্ডার)", low):
            return {"intent": "join_my_event", "confidence": 0.92, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:clear\s+(?:my\s+)?profile|delete\s+saved\s+(?:budget|points)|প্রোফাইল\s*মুছ)", low):
            return {"intent": "clear_profile", "confidence": 0.92, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:save|set)\s+(?:my\s+)?(?:budget|alpha\s*points?)", low):
            return {"intent": "save_profile", "confidence": 0.90, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:(?:change|switch)\s*(?:my\s*)?language|switch\s*(?:language\s*)?to\s*(?:bengali|bangla|english)|ভাষা\s*(?:বদলা|পরিবর্তন|চেঞ্জ)|(?:english|bangla|ইংরেজি|বাংলা)\s*(?:kore\s*dao|kor|করে\s*দাও|করো))", low):
            return {"intent": "change_language", "confidence": 0.90, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:daily\s*brief.*(?:on|off|enable|disable)|ডেইলি\s*ব্রিফ\s*(?:চালু|বন্ধ))", low):
            return {"intent": "toggle_daily_brief", "confidence": 0.90, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:beginner\s*mode.*(?:on|off)|বিগিনার\s*মোড\s*(?:চালু|বন্ধ))", low):
            return {"intent": "toggle_beginner_mode", "confidence": 0.90, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:alpha\s*claim\s*(?:alert|notif|নোটিফিকেশন)|claim\s*alert|আলফা\s*(?:ক্লেইম\s*)?(?:এলার্ট|অ্যালার্ট|নোটিফিকেশন)).*(?:on|off|চালু|বন্ধ|অন|অফ|enable|disable)", low):
            return {"intent": "toggle_alpha_claim_alert", "confidence": 0.92, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:notification|notif|নোটিফিকেশন).*(?:on|off|stop|start|enable|disable|চালু|বন্ধ|অন|অফ|bandho|koro)", low):
            return {"intent": "toggle_notifications", "confidence": 0.90, "second_intent": "", "second_confidence": 0.0, "entities": entities}

        # Alerts: Action vs Read-only list (Bug 1: action verbs ALWAYS beat list phrases!)
        if re.search(r"(?i)(?:alert|alerts|এলার্ট|অ্যালার্ট)", low):
            has_del_verb = bool(re.search(r"(?i)\b(?:delete|remove|clear|del)\b|ডিলিট|মুছ|মুছে|সরাও|বাদ\s*দাও", low))
            has_all_scope = bool(re.search(r"(?i)\b(?:all|every|sob|shob|jotogulo)\b|যতগুলো|সবগুলো|সব\s*(?:এলার্ট|alert)", low))
            has_toggle_verb = bool(re.search(r"(?i)\b(?:turn\s*on|turn\s*off|enable|disable|pause|resume)\b|\b(?:on|off)\b(?:\s*(?:koro|kor|করে|করো|কর))?|চালু\s*কর|বন্ধ\s*কর|অন\s*কর|অফ\s*কর", low))
            has_edit_verb = bool(re.search(r"(?i)\b(?:edit|change|update|modify)\b|এডিট|বদলা|পাল্টা", low))
            if has_del_verb and has_all_scope:
                entities["alert_action"] = "delete_all"
                return {"intent": "delete_all_alerts", "confidence": 0.95, "second_intent": "", "second_confidence": 0.0, "entities": entities}
            if has_del_verb:
                entities["alert_action"] = "delete_one"
                return {"intent": "delete_alert", "confidence": 0.92, "second_intent": "", "second_confidence": 0.0, "entities": entities}
            if has_edit_verb:
                entities["alert_action"] = "edit"
                return {"intent": "edit_alert", "confidence": 0.90, "second_intent": "", "second_confidence": 0.0, "entities": entities}
            if has_toggle_verb:
                entities["alert_action"] = "toggle"
                return {"intent": "toggle_alert", "confidence": 0.92, "second_intent": "", "second_confidence": 0.0, "entities": entities}
            is_view = bool(re.search(r"(?i)(?:my\s+alerts?|show\s+.*alerts?|list\s+alerts?|amar\s+.*alert|ki\s+ki\s+.*alert|kora\s+ache|আমার\s*alert|অ্যালার্ট\s*(?:গুলো|দেখাও)|দেখাও)", low))
            has_create_kw = bool(re.search(r"(?i)(?:\$|\d+|lagbe|create|boshai|লাগবে|সেট\s*করো|দাও|উপরে|নিচে|above|below)", low)) or (bool(re.search(r"(?i)\b(?:set|add)\b", low)) and not re.search(r"(?i)(?:kora\s+ache|dekhao|show|list|কি\s*কি)", low))
            if is_view and not has_create_kw:
                return {"intent": "my_alerts", "confidence": 0.92, "second_intent": "", "second_confidence": 0.0, "entities": entities}
            if has_create_kw:
                return {"intent": "set_price_alert", "confidence": 0.88, "second_intent": "", "second_confidence": 0.0, "entities": entities}
            return {"intent": "my_alerts", "confidence": 0.72, "second_intent": "set_price_alert", "second_confidence": 0.62, "entities": entities}

        if re.search(r"(?i)(?:my\s+watch|watch\s*list|আমার\s*watch|ওয়াচ\s*লিস্ট)", low):
            return {"intent": "my_watches", "confidence": 0.92, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:my\s+events?|আমার\s*join|আমার\s*ইভেন্ট)", low):
            return {"intent": "my_events", "confidence": 0.92, "second_intent": "", "second_confidence": 0.0, "entities": entities}

        # Subscription / profile
        if re.search(r"(?i)(?:subscription|premium\s*(?:ache|kobe|sesh|shesh|expire|status|plan)|মেয়াদ|সাবস্ক্রিপশন)", low):
            return {"intent": "subscription_status", "confidence": 0.88, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:my\s+profile|quota|remaining\s+question|আমার\s*প্রোফাইল|কয়টা\s*প্রশ্ন\s*বাকি)", low):
            return {"intent": "profile_status", "confidence": 0.86, "second_intent": "", "second_confidence": 0.0, "entities": entities}

        # Chart follow-up ("কেন নামছে?") vs Chart request (including typos & Banglish "1 ghontar chart" / "oitar chart")
        if ctx and ctx.get("topic") == "chart" and re.search(r"(?i)(?:why|drop|down|dump|pump|up|কেন|নামছে|বাড়ছে|বাড়ছে)", low):
            entities["uses_session_context"] = True
            return {"intent": "chart_followup", "confidence": 0.90, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)\b(?:chart|charrt|candlestick|kline|graph|15m|1h|4h|1d)\b|(?:ghonta|ghontar|diner|minit).*(?:chart|charrt)|চার্ট", low):
            if re.search(r"(?i)\b(?:oitar|etar|otai|sheitar)\b|ওটার|এটার|সেটার", low):
                entities["uses_session_context"] = True
            return {"intent": "token_chart", "confidence": 0.90, "second_intent": "", "second_confidence": 0.0, "entities": entities}

        # Compare / Right time / Explain change / Cutoff / Plan / Join guide / Countdown
        if re.search(r"(?i)(?:compare|vs|তুলনা|কোনটা\s*ভালো)", low):
            return {"intent": "event_compare", "confidence": 0.88, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)\b(?:details|detail|info|explain)\b|ডিটেইলস|বিস্তারিত|সম্পর্কে", low) and not re.search(r"(?i)(?:why|drop|chang|less|cut|কমে\s*গেল|বদল|কেন\s*কম)", low):
            return {"intent": "event_detail", "confidence": 0.86, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:right\s*time|good\s*time|late|join\s*now|এখন\s*join|সময়\s*ঠিক|দেরি)", low):
            return {"intent": "event_right_time", "confidence": 0.86, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:why.*(?:drop|chang|less|cut)|কমে\s*গেল|বদল|কেন\s*কম)", low):
            return {"intent": "event_explain_change", "confidence": 0.84, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:top\s*1000|top\s*2000|cutoff|কাটঅফ|কত\s*(?:ভলিউম|vol|volume)\s*(?:করলে|লাগবে|দিলে)\s*(?:সেফ|safe|thakte|টিকা|থাকতে))", low):
            return {"intent": "leaderboard_cutoff", "confidence": 0.88, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:plan|strategy|should\s*i\s*do|budget|প্ল্যান|বাজেট|কী\s*করা\s*উচিত|কি\s*করা\s*উচিত)", low):
            return {"intent": "personal_plan", "confidence": 0.88, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:how\s*to\s*join|join\s*(?:korbo|kivabe|kemne|process|rules|step)|kivabe\s*(?:join|pabo|korbo)|kemne|কীভাবে\s*(?:জয়েন|যোগ|ক্লেইম)|জয়েন\s*করব|alpha\s*point\s*(?:kivabe|কীভাবে))", low):
            return {"intent": "join_guide", "confidence": 0.86, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:আর\s*কতদিন\s*বাকি|কতদিন\s*বাকি|কত\s*সময়\s*বাকি|কবে\s*শেষ|koto\s*din\s*baki|kobe\s*(?:sesh|shesh|claim)|countdown|time\s*left|deadline)", low):
            entities["uses_session_context"] = True
            return {"intent": "claim_deadline", "confidence": 0.88, "second_intent": "", "second_confidence": 0.0, "entities": entities}

        # Profit / reward simulation (including typos: volum/valume/riward/reword & "koto pabo")
        if re.search(r"(?i)(?:volume|volum|valume|\bvol\b|ভলিউম|reward|riward|reword|earn|profit|কত\s*পাবো|কত\s*পাব|লাভ\s*কত|কত\s*রিওয়ার্ড|simulate|koto\s*pabo|pabo)", low):
            if vol is None and entities.get("season_number") is None and not re.search(r"\b(?:spot|alpha|defi|nfxcf)\b|স্পট", low) and not any((e.prize_token or "").lower() in low for e in (snap.events if snap is not None else []) if e.prize_token and e.prize_token.lower() not in ("usdt", "usdc", "busd", "usd")):
                entities["uses_session_context"] = True
            return {"intent": "reward_simulation", "confidence": 0.88, "second_intent": "", "second_confidence": 0.0, "entities": entities}

        # Risk vs Spot / Alpha / DeFi discovery
        if re.search(r"(?i)(?:lowest\s*risk|low\s*risk|risk|ঝুঁকি|রিস্ক)", low) and not re.search(r"\bspot\b|\btournament\b|\btournment\b", low):
            return {"intent": "event_risk", "confidence": 0.84, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        if re.search(r"(?i)(?:price|worth|rate|দাম\s*কত|দাম|কত\s*চলেছে|dam\s*koto)", low):
            if re.search(r"(?i)\b(?:oitar|etar|ekhon|dam\s*koto\s*ekhon)\b|ওটার|এখন", low) and not re.search(r"\b[a-z]{2,8}\b", re.sub(r"(?i)\b(?:dam|koto|ekhon|oitar|etar|price)\b", "", low)):
                entities["uses_session_context"] = True
            return {"intent": "token_price", "confidence": 0.86, "second_intent": "", "second_confidence": 0.0, "entities": entities}

        if re.search(r"(?i)(?:spot|tournament|tournment|tornament|alpha|defi|booster|pre[- ]?tge|web3|internal|event|events|running|active|best|ongoing|স্পট|টুর্নামেন্ট|আলফা|ডিফাই|বুস্টার|প্রি[- ]?টিজিই|ইভেন্ট|চলছে|চলে|কতগুলো|কয়টা|কয়টা|choltese|cholche|chole|koyta|ache\s*naki)", low):
            return {"intent": "event_list_status", "confidence": 0.88, "second_intent": "", "second_confidence": 0.0, "entities": entities}

        if re.search(r"(?i)^(?:hi|hello|hey|help|সালাম|হ্যালো|হাই|কী\s*পারো|কি\s*পারো)$", low.strip(" ?!.")):
            return {"intent": "bot_capabilities", "confidence": 0.85, "second_intent": "", "second_confidence": 0.0, "entities": entities}

        if self._looks_bot_related(norm_text, ctx, snap):
            return {"intent": "ambiguous", "confidence": 0.45, "second_intent": "", "second_confidence": 0.0, "entities": entities}
        return {"intent": "outside_scope", "confidence": 0.85, "second_intent": "", "second_confidence": 0.0, "entities": entities}

    async def _stage_b_understand(
        self,
        *,
        norm_text: str,
        raw_text: str,
        lang: str,
        role: str,
        ctx: dict[str, Any] | None,
        snap: AdvisorSnapshot,
        skip_gemini: bool,
        timings: dict[str, float] | None,
    ) -> tuple[dict[str, Any], str]:
        """Stage B: Classify intent + extract entities using Gemini structured JSON, falling back cleanly."""
        if skip_gemini or self.gemini is None or not hasattr(self.gemini, "generate_advisor_json"):
            return self._fallback_deterministic_understand(norm_text=norm_text, raw_text=raw_text, ctx=ctx, snap=snap), "deterministic"

        events_idx = [
            {
                "id": ev.event_id,
                "title": ev.title_for(lang),
                "token": ev.prize_token,
                "type": ev.event_type,
                "status": ev.status,
            }
            for ev in snap.events[:8]
        ]
        ctx_compact = {
            "topic": (ctx or {}).get("topic"),
            "last_intent": (ctx or {}).get("last_intent"),
            "event_id": (ctx or {}).get("event_id"),
            "token": (ctx or {}).get("token") or (((ctx or {}).get("chart_token") or {}).get("symbol") if isinstance((ctx or {}).get("chart_token"), dict) else None),
            "last_volume_usd": (ctx or {}).get("last_volume_usd"),
        }
        sys_inst = (
            "You are the NLU Understanding Layer for BME Advisor (Binance Master Event Telegram bot).\n"
            "Users write in Bengali script, English, Banglish (Bengali in Latin letters), with typos, shorthand (5k, 1 lakh), or half-sentence follow-ups.\n"
            "Classify into ONE primary intent from INTENTS and extract structured entities. Return STRICT JSON ONLY:\n"
            '{"intent":"...","confidence":0.0,"second_intent":"","second_confidence":0.0,'
            '"entities":{"event_hint":null,"category":null,"event_type":null,"season_number":null,"token":null,"volume_usd":null,'
            '"budget_usd":null,"chart_interval":null,"target_price_usd":null,"alert_direction":null,"alert_action":null,'
            '"setting_target":null,"setting_value":null,"is_count_query":false,"uses_session_context":false},'
            '"ambiguous_candidates":[]}\n'
            f"ALLOWED INTENTS: {sorted(_ADVISOR_INTENTS)}\n"
            "RULES:\n"
            "1. Never mistake a leading numbered list prefix like '2. 1,000 volume' for volume=2; extract volume=1000.\n"
            "2. Distinguish READ ('my_alerts') vs ACTION ('delete_all_alerts', 'delete_alert', 'toggle_alert', 'edit_alert', 'toggle_alpha_claim_alert'): any delete/remove/turn off/on/edit verb on own alerts/settings MUST classify as the action intent, NOT 'my_alerts'.\n"
            "3. Category extraction: Internal/Spot -> category='internal', Alpha -> category='alpha' (event_type='alpha_points' or 'alpha_trading' if stated), Web3 -> category='web3' (event_type='defi'|'booster'|'pre_tge' if stated). Keep categories strictly separate.\n"
            "4. For ellipsis/pronoun follow-ups ('আর কতদিন বাকি?', 'ওটার chart?', 'koto pabo', 'dam koto ekhon', 'tahole 10k korle?'), set uses_session_context=true and resolve against SESSION_CONTEXT.\n"
            "5. For typos ('tournment','volum','riward','charrt','BMB') understand what the user actually means.\n"
            "6. Wallet address/deposit/payment wallet requests for ANY role (even owner) MUST use intent='wallet_refusal'.\n"
            "7. Clearly unrelated off-topic questions (weather, cricket, recipes, coding) -> intent='outside_scope'.\n"
            "8. If clearly bot-related but unclear -> intent='ambiguous'."
        )
        user_prompt = (
            f"USER_QUERY_RAW: {raw_text}\n"
            f"USER_QUERY_NORMALIZED: {norm_text}\n"
            f"USER_LANG: {lang} | ROLE: {role}\n"
            f"SESSION_CONTEXT: {json.dumps(ctx_compact, ensure_ascii=False)}\n"
            f"ACTIVE_EVENTS: {json.dumps(events_idx, ensure_ascii=False)}"
        )
        t_b0 = time.monotonic()
        res, fail_reason = await self._call_gemini_json(
            feature="advisor_understand",
            system_instruction=sys_inst,
            user_prompt=user_prompt,
            max_output_tokens=360,
            timeout_s=UNDERSTAND_TIMEOUT_SECONDS,
        )
        if timings is not None:
            timings["gemini_ms"] = float(timings.get("gemini_ms", 0.0)) + max(0.0, (time.monotonic() - t_b0) * 1000.0)
        if res is None:
            logger.info("advisor_stage_b_fallback reason=%s", fail_reason or "unknown")
            fb = self._fallback_deterministic_understand(norm_text=norm_text, raw_text=raw_text, ctx=ctx, snap=snap)
            return fb, f"fallback:{fail_reason}"

        raw_intent = str(res.get("intent") or "").strip()
        if raw_intent not in _ADVISOR_INTENTS:
            logger.info("advisor_stage_b_fallback reason=invalid_intent:%s", raw_intent[:40])
            fb = self._fallback_deterministic_understand(norm_text=norm_text, raw_text=raw_text, ctx=ctx, snap=snap)
            return fb, "fallback:invalid_intent"

        try:
            conf = max(0.0, min(1.0, float(res.get("confidence", 0.8))))
        except (TypeError, ValueError):
            conf = 0.8
        sec_intent = str(res.get("second_intent") or "").strip()
        if sec_intent not in _ADVISOR_INTENTS:
            sec_intent = ""
        try:
            sec_conf = max(0.0, min(1.0, float(res.get("second_confidence", 0.0))))
        except (TypeError, ValueError):
            sec_conf = 0.0

        raw_ent = res.get("entities") if isinstance(res.get("entities"), dict) else {}
        ent: dict[str, Any] = {
            "event_hint": str(raw_ent.get("event_hint") or "").strip() or None,
            "category": str(raw_ent.get("category") or "").strip().lower() or None,
            "event_type": str(raw_ent.get("event_type") or "").strip() or None,
            "season_number": None,
            "token": str(raw_ent.get("token") or "").strip().upper() or None,
            "volume_usd": None,
            "budget_usd": None,
            "chart_interval": None,
            "target_price_usd": None,
            "alert_direction": str(raw_ent.get("alert_direction") or "").strip().lower() or None,
            "alert_action": str(raw_ent.get("alert_action") or "").strip().lower() or None,
            "setting_target": str(raw_ent.get("setting_target") or "").strip() or None,
            "setting_value": str(raw_ent.get("setting_value") or "").strip() or None,
            "is_count_query": bool(raw_ent.get("is_count_query")),
            "uses_session_context": bool(raw_ent.get("uses_session_context")),
        }
        if raw_ent.get("season_number") is not None:
            try:
                ent["season_number"] = int(raw_ent["season_number"])
            except (TypeError, ValueError):
                pass
        # Validate volume strictly (protect against numbered-list "$2" bug)
        safe_vol = _extract_volume_usd(raw_text)
        if safe_vol is not None:
            ent["volume_usd"] = str(safe_vol)
        elif raw_ent.get("volume_usd") is not None:
            try:
                dv = Decimal(str(raw_ent["volume_usd"]).replace(",", "").replace("$", "").strip())
                if dv.is_finite() and dv > 0:
                    ent["volume_usd"] = str(dv)
            except (InvalidOperation, ValueError):
                pass
        if raw_ent.get("budget_usd") is not None:
            try:
                dbud = Decimal(str(raw_ent["budget_usd"]).replace(",", "").replace("$", "").strip())
                if dbud.is_finite() and dbud > 0:
                    ent["budget_usd"] = str(dbud)
            except (InvalidOperation, ValueError):
                pass
        if raw_ent.get("target_price_usd") is not None:
            try:
                dp = Decimal(str(raw_ent["target_price_usd"]).replace(",", "").replace("$", "").strip())
                if dp.is_finite() and dp > 0:
                    ent["target_price_usd"] = str(dp)
            except (InvalidOperation, ValueError):
                pass
        ci = str(raw_ent.get("chart_interval") or "").strip().lower()
        if ci in ("15m", "1h", "4h", "1d"):
            ent["chart_interval"] = ci

        return {
            "intent": raw_intent,
            "confidence": conf,
            "second_intent": sec_intent,
            "second_confidence": sec_conf,
            "entities": ent,
            "ambiguous_candidates": list(res.get("ambiguous_candidates") or []) if isinstance(res.get("ambiguous_candidates"), list) else [],
        }, "gemini"

    async def _build_helpful_clarification(
        self,
        *,
        user_id: int,
        surface: str,
        norm_text: str,
        lang: str,
        quota: dict[str, Any],
        snap: AdvisorSnapshot,
        candidate_intents: list[str] | None,
        now_utc: datetime | None,
    ) -> AdvisorResponse:
        """Build 3-4 actionable clarification options when intent or bare follow-up context is ambiguous (0 quota)."""
        top_ev = rank_events(snap, mode="most_profitable", limit=2)
        ev_tok = top_ev[0].prize_token if top_ev and top_ev[0].prize_token else "BNB"
        intent_opt_map = {
            "event_list_status": (
                "চলমান ইভেন্টগুলোর তালিকা দেখাও" if lang == "bn" else "Show running events",
                "এখন কোন Spot Tournament চলছে?" if lang == "bn" else "Which Spot Tournament is running now?",
            ),
            "reward_simulation": (
                f"$1,000 ভলিউমে {ev_tok} রিওয়ার্ড হিসাব" if lang == "bn" else f"Estimate reward for $1,000 volume",
                "1,000 volume-এ কত reward পাবো?" if lang == "bn" else "How much reward for $1,000 volume?",
            ),
            "token_chart": (
                f"{ev_tok} 1h চার্ট দেখাও" if lang == "bn" else f"Show {ev_tok} 1h chart",
                f"{ev_tok} 1h chart দেখাও" if lang == "bn" else f"Show {ev_tok} 1h chart",
            ),
            "my_alerts": (
                "আমার Alert গুলো দেখাও" if lang == "bn" else "Show my alerts",
                "আমার alert গুলো দেখাও" if lang == "bn" else "Show my alerts",
            ),
            "subscription_status": (
                "আমার Subscription স্ট্যাটাস" if lang == "bn" else "Check my subscription status",
                "আমার subscription কবে শেষ হবে?" if lang == "bn" else "When does my subscription end?",
            ),
            "join_guide": (
                "ইভেন্টে জয়েন করার নিয়ম" if lang == "bn" else "How to join & rules",
                "কীভাবে জয়েন করবো?" if lang == "bn" else "How do I join this event?",
            ),
            "claim_deadline": (
                "ইভেন্ট শেষ হতে আর কতদিন বাকি" if lang == "bn" else "Check remaining countdown & deadline",
                "ইভেন্ট শেষ হতে আর কতদিন বাকি?" if lang == "bn" else "How much time is left before ending?",
            ),
        }
        picked_keys: list[str] = []
        for ci in (candidate_intents or []):
            if ci in intent_opt_map and ci not in picked_keys:
                picked_keys.append(ci)
        for d_k in ("event_list_status", "reward_simulation", "token_chart", "my_alerts"):
            if d_k not in picked_keys and len(picked_keys) < 4:
                picked_keys.append(d_k)

        opts: list[dict[str, Any]] = []
        for idx, k in enumerate(picked_keys[:4]):
            lbl, p_txt = intent_opt_map[k]
            opts.append({
                "label": lbl,
                "primary": idx == 0,
                "action_type": "re_ask",
                "prompt": p_txt,
            })
        prompt = (
            "আপনি কোনটা জানতে চাচ্ছেন? নিচের একটি অপশনে ট্যাপ করুন:"
            if lang == "bn"
            else "Which of these did you mean? Tap an option below:"
        )
        return await self._build_clarification(
            user_id=user_id,
            surface=surface,
            intent="advisor_clarify",
            prompt_text=prompt,
            options=opts,
            lang=lang,
            quota=quota,
            now_utc=now_utc,
        )

    async def _route_and_execute(
        self,
        *,
        user_id: int,
        raw_text: str,
        norm_text: str | None = None,
        lang: str,
        role: str,
        surface: str,
        session_id: str | None,
        quota: dict[str, Any],
        ctx: dict[str, Any] | None,
        now_utc: datetime | None,
        skip_charge: bool,
        skip_gemini: bool = False,
        timings: dict[str, float] | None = None,
        db_only_ground: bool = False,
    ) -> AdvisorResponse:
        norm_q = norm_text or _expand_human_multipliers(raw_text)
        low = norm_q.lower()

        # 1. Link analyzer (SSRF-safe)
        url_match = re.search(r"https?://[^\s]+", raw_text)
        if url_match:
            return await self._handle_link_analysis(
                user_id=user_id, url=url_match.group(0), lang=lang, quota=quota,
                skip_charge=skip_charge, now_utc=now_utc,
            )

        # 1b. Zero-Gemini Action Fast-Path (actions & own-task management NEVER wait on Gemini or price APIs)
        det_pre = self._fallback_deterministic_understand(norm_text=norm_q, raw_text=raw_text, ctx=ctx, snap=None)
        det_intent = str(det_pre.get("intent") or "")
        det_conf = float(det_pre.get("confidence") or 0.0)
        use_action_fastpath = det_intent in _ZERO_GEMINI_ACTION_INTENTS and det_conf >= 0.90

        # 2. Ground active DB/snapshot BEFORE Stage B (skipped for fast alert/setting actions)
        snap = AdvisorSnapshot(
            built_at=now_utc or datetime.now(timezone.utc),
            snapshot_hash="skipped",
            events=[],
            by_id={},
            hidden_category_keys=set(),
        )
        if not use_action_fastpath or det_intent in _EVENT_GROUNDING_INTENTS:
            tg0 = time.monotonic()
            eff_md = None if db_only_ground else self.market_data
            eff_ps = None if db_only_ground else self.price_service
            try:
                snap = await asyncio.wait_for(
                    build_advisor_snapshot(
                        db=self.db,
                        market_data=eff_md,
                        price_service=eff_ps,
                        now_utc=now_utc,
                    ),
                    timeout=GROUND_TIMEOUT_SECONDS,
                )
            except (asyncio.TimeoutError, TimeoutError):
                logger.warning("Advisor grounding hit %.1fs budget — retrying DB-only snapshot", GROUND_TIMEOUT_SECONDS)
                snap = await asyncio.wait_for(
                    build_advisor_snapshot(db=self.db, market_data=None, price_service=None, now_utc=now_utc),
                    timeout=1.5,
                )
            if timings is not None:
                timings["ground_ms"] = max(0.0, (time.monotonic() - tg0) * 1000.0)
            if snap.degraded:
                raise RuntimeError(f"AdvisorSnapshot build failed: {snap.error_reason or 'db_error'}")

        # 3. Stage B: Understand human phrasing (skipped when clear deterministic action matched)
        if use_action_fastpath:
            u_res, u_origin = det_pre, "deterministic_action"
        else:
            u_res, u_origin = await self._stage_b_understand(
                norm_text=norm_q,
                raw_text=raw_text,
                lang=lang,
                role=role,
                ctx=ctx,
                snap=snap,
                skip_gemini=skip_gemini,
                timings=timings,
            )
        intent = str(u_res["intent"])
        conf = float(u_res.get("confidence", 0.0))
        sec_intent = str(u_res.get("second_intent") or "")
        sec_conf = float(u_res.get("second_confidence", 0.0))
        entities = dict(u_res.get("entities") or {})
        logger.info("advisor_understand origin=%s intent=%s conf=%.2f sec=%s", u_origin, intent, conf, sec_intent or "-")

        if intent == "wallet_refusal":
            return self._refusal_response("wallet", lang, quota)

        if intent == "outside_scope":
            if self._looks_bot_related(norm_q, ctx, snap):
                return await self._build_helpful_clarification(
                    user_id=user_id, surface=surface, norm_text=norm_q, lang=lang, quota=quota,
                    snap=snap, candidate_intents=[sec_intent] if sec_intent else None, now_utc=now_utc,
                )
            return self._refusal_response("scope", lang, quota)

        if (
            intent == "ambiguous"
            or conf < UNDERSTAND_CONFIDENCE_MIN
            or (
                sec_intent
                and sec_intent in _ADVISOR_INTENTS
                and sec_intent != intent
                and (conf - sec_conf) < UNDERSTAND_CONFIDENCE_GAP
                and conf < 0.85
            )
        ):
            cand_list = [intent, sec_intent] if intent != "ambiguous" else [sec_intent]
            return await self._build_helpful_clarification(
                user_id=user_id, surface=surface, norm_text=norm_q, lang=lang, quota=quota,
                snap=snap, candidate_intents=cand_list, now_utc=now_utc,
            )

        # Admin / Owner routes (code ALWAYS verifies role from DB, never text claims!)
        if intent in ("owner_manage_admin", "admin_stats", "admin_set_limit", "admin_toggle_advisor", "admin_pin_trending"):
            admin_resp = await self._maybe_handle_admin_or_owner(
                user_id=user_id, raw_text=norm_q, low=low, lang=lang, role=role,
                surface=surface, quota=quota, now_utc=now_utc, skip_charge=skip_charge,
                intent_hint=intent, entities=entities,
            )
            if admin_resp is not None:
                return admin_resp

        # Chart & chart-follow-up routes
        if intent == "chart_followup":
            if ctx and ctx.get("topic") == "chart":
                return await self._answer_chart_followup(
                    user_id=user_id, ctx=ctx, lang=lang, quota=quota,
                    skip_charge=skip_charge, now_utc=now_utc,
                )
            return await self._build_helpful_clarification(
                user_id=user_id, surface=surface, norm_text=norm_q, lang=lang, quota=quota,
                snap=snap, candidate_intents=["token_chart", "token_price"], now_utc=now_utc,
            )

        if intent == "token_chart":
            tok_override = None
            raw_chart_q = norm_q
            if entities.get("token"):
                iv = entities.get("chart_interval") or extract_chart_query_and_interval(norm_q)[1]
                raw_chart_q = f"{entities['token']} {iv} chart"
            elif entities.get("uses_session_context"):
                if ctx and (ctx.get("chart_token") or ctx.get("token")):
                    ct = ctx.get("chart_token")
                    tok_sym = ct.get("symbol") if isinstance(ct, dict) else ctx.get("token")
                    iv = entities.get("chart_interval") or extract_chart_query_and_interval(norm_q)[1]
                    if tok_sym:
                        raw_chart_q = f"{tok_sym} {iv} chart"
                else:
                    return await self._build_helpful_clarification(
                        user_id=user_id, surface=surface, norm_text=norm_q, lang=lang, quota=quota,
                        snap=snap, candidate_intents=["token_chart", "token_price"], now_utc=now_utc,
                    )
            return await self._answer_chart_query(
                user_id=user_id, raw_text=raw_chart_q, lang=lang, surface=surface,
                quota=quota, now_utc=now_utc, skip_charge=skip_charge,
                token_override=tok_override, ctx=ctx, skip_gemini=skip_gemini, timings=timings,
            )

        # User mutations / settings (EVERY change creates pending confirmation first!)
        if intent in (
            "watch_event", "join_my_event", "set_price_alert",
            "delete_alert", "delete_all_alerts", "toggle_alert", "edit_alert",
            "toggle_alpha_claim_alert", "toggle_daily_brief",
            "toggle_beginner_mode", "toggle_notifications", "change_language",
            "save_profile", "clear_profile",
        ):
            mut_resp = await self._maybe_handle_user_mutation(
                user_id=user_id, raw_text=norm_q, low=low, lang=lang,
                surface=surface, quota=quota, now_utc=now_utc, ctx=ctx,
                intent_hint=intent, entities=entities,
            )
            if mut_resp is not None:
                return mut_resp

        # Read-only personal info (strictly scoped to user_id)
        if intent == "my_alerts":
            return await self._answer_list_alerts(
                user_id=user_id, lang=lang, quota=quota, skip_charge=skip_charge,
                now_utc=now_utc, skip_gemini=skip_gemini, timings=timings,
            )
        if intent == "my_watches":
            return await self._answer_list_watches(user_id=user_id, lang=lang, quota=quota, skip_charge=skip_charge, now_utc=now_utc)
        if intent == "my_events":
            return await self._answer_list_my_events(user_id=user_id, lang=lang, quota=quota, skip_charge=skip_charge, now_utc=now_utc)
        if intent in ("subscription_status", "profile_status"):
            return await self._answer_subscription_or_profile(
                user_id=user_id, intent=intent, lang=lang, quota=quota, skip_charge=skip_charge,
                now_utc=now_utc, skip_gemini=skip_gemini, timings=timings,
            )
        if intent == "bot_capabilities":
            return await self._answer_capabilities(user_id=user_id, lang=lang, quota=quota, skip_charge=skip_charge, now_utc=now_utc)

        if intent == "token_price":
            tok_q = entities.get("token")
            if not tok_q and entities.get("uses_session_context"):
                if ctx and (ctx.get("token") or ctx.get("chart_token")):
                    ct = ctx.get("chart_token")
                    tok_q = ct.get("symbol") if isinstance(ct, dict) else ctx.get("token")
                else:
                    return await self._build_helpful_clarification(
                        user_id=user_id, surface=surface, norm_text=norm_q, lang=lang, quota=quota,
                        snap=snap, candidate_intents=["token_price", "token_chart"], now_utc=now_utc,
                    )
            return await self._answer_price_quote(
                user_id=user_id, raw_text=tok_q or norm_q, lang=lang, surface=surface,
                quota=quota, skip_charge=skip_charge, now_utc=now_utc,
                ctx=ctx, skip_gemini=skip_gemini, timings=timings,
            )

        if intent == "event_compare":
            return await self._answer_compare(
                user_id=user_id, snap=snap, raw_text=norm_q, lang=lang,
                quota=quota, skip_charge=skip_charge, now_utc=now_utc,
                skip_gemini=skip_gemini, timings=timings,
            )

        if intent == "personal_plan":
            return await self._answer_personal_plan(
                user_id=user_id, snap=snap, raw_text=norm_q, lang=lang,
                quota=quota, skip_charge=skip_charge, now_utc=now_utc,
                entities=entities, skip_gemini=skip_gemini, timings=timings,
            )

        # Event-targeted intents (check entity ambiguity + bare follow-up context!)
        if intent in ("reward_simulation", "leaderboard_cutoff", "event_detail", "event_right_time", "event_explain_change", "join_guide", "claim_deadline"):
            ev, ambig = self._pick_target_event_with_ambiguity(snap, norm_q, entities=entities, ctx=ctx)
            if ambig:
                return await self._clarify_ambiguous_event(
                    user_id=user_id, surface=surface, candidates=ambig,
                    raw_text=norm_q, intent=intent, lang=lang, quota=quota, now_utc=now_utc,
                )
            if entities.get("uses_session_context") and not (ctx and ctx.get("event_id")) and ev is not None and intent in ("claim_deadline",):
                # Bare follow-up with zero prior context -> clarify rather than guessing!
                cands_all = rank_events(snap, mode="most_profitable", limit=3)
                if len(cands_all) > 1:
                    return await self._clarify_ambiguous_event(
                        user_id=user_id, surface=surface, candidates=cands_all,
                        raw_text=norm_q, intent=intent, lang=lang, quota=quota, now_utc=now_utc,
                    )
            if ev is not None:
                if intent == "reward_simulation":
                    vol_num = _extract_volume_usd(raw_text)
                    if vol_num is None and entities.get("volume_usd"):
                        try:
                            vol_num = Decimal(str(entities["volume_usd"]))
                        except (InvalidOperation, ValueError):
                            vol_num = None
                    if vol_num is None and entities.get("uses_session_context") and (ctx or {}).get("last_volume_usd"):
                        try:
                            vol_num = Decimal(str(ctx["last_volume_usd"]))
                        except (InvalidOperation, ValueError):
                            vol_num = None
                    eff_vol = vol_num or Decimal("1000")
                    rem = await self._charge_and_record_trending(
                        user_id=user_id, quota=quota,
                        q_type="simulate_1000_vol" if eff_vol == Decimal("1000") else None,
                        lang=lang, skip_charge=skip_charge, now_utc=now_utc,
                    )
                    return await self._answer_simulate_profit(
                        user_id=user_id, ev=ev, volume_usd=eff_vol,
                        lang=lang, remaining=rem, daily_limit=quota["daily_limit"],
                        consumed=not skip_charge, now_utc=now_utc,
                        raw_text=raw_text, skip_gemini=skip_gemini, timings=timings,
                    )
                if intent == "leaderboard_cutoff":
                    return await self._answer_leaderboard_cutoff(
                        user_id=user_id, ev=ev, lang=lang, quota=quota, skip_charge=skip_charge,
                        now_utc=now_utc, raw_text=raw_text, skip_gemini=skip_gemini, timings=timings,
                    )
                if intent == "join_guide":
                    return await self._answer_join_guide(
                        user_id=user_id, ev=ev, lang=lang, quota=quota, skip_charge=skip_charge,
                        now_utc=now_utc, raw_text=raw_text, skip_gemini=skip_gemini, timings=timings,
                    )
                if intent == "claim_deadline":
                    return await self._answer_countdown_or_deadline(
                        user_id=user_id, ev=ev, lang=lang, quota=quota, skip_charge=skip_charge,
                        now_utc=now_utc, raw_text=raw_text, skip_gemini=skip_gemini, timings=timings,
                    )
                if intent == "event_right_time":
                    rem = await self._charge_and_record_trending(user_id=user_id, quota=quota, q_type=None, lang=lang, skip_charge=skip_charge, now_utc=now_utc)
                    adv = advise_right_time(ev, lang=lang)
                    await self._save_context(user_id, {"topic": "event", "event_id": ev.event_id, "token": ev.prize_token, "last_intent": intent}, now_utc=now_utc)
                    return self._build_event_card_response(
                        ev=ev, lang=lang,
                        subtitle=adv["decision_bn"] if lang == "bn" else adv["decision_en"],
                        body_lines=[adv["reason_bn"] if lang == "bn" else adv["reason_en"]],
                        remaining=rem, daily_limit=quota["daily_limit"], consumed=not skip_charge,
                    )
                if intent == "event_explain_change":
                    rem = await self._charge_and_record_trending(user_id=user_id, quota=quota, q_type=None, lang=lang, skip_charge=skip_charge, now_utc=now_utc)
                    ex = explain_event_change(ev, lang=lang)
                    await self._save_context(user_id, {"topic": "event", "event_id": ev.event_id, "token": ev.prize_token, "last_intent": intent}, now_utc=now_utc)
                    return self._build_event_card_response(
                        ev=ev, lang=lang, subtitle=ev.title_for(lang),
                        body_lines=[ex["summary_bn"] if lang == "bn" else ex["summary_en"]],
                        remaining=rem, daily_limit=quota["daily_limit"], consumed=not skip_charge,
                    )

        # General event discovery / risk / detail fallback
        return await self._answer_event_discovery(
            user_id=user_id, snap=snap, raw_text=raw_text, low=low, lang=lang,
            quota=quota, ctx=ctx, skip_charge=skip_charge, now_utc=now_utc,
            skip_gemini=skip_gemini, timings=timings, entities=entities, intent=intent,
        )

    def _pick_target_event(
        self, snap: AdvisorSnapshot, raw_text: str, ctx: dict[str, Any] | None
    ) -> AdvisorEventFact | None:
        ev, _ = self._pick_target_event_with_ambiguity(snap, raw_text, ctx=ctx)
        return ev

    def _pick_target_event_with_ambiguity(
        self,
        snap: AdvisorSnapshot,
        raw_text: str,
        *,
        entities: dict[str, Any] | None = None,
        ctx: dict[str, Any] | None = None,
    ) -> tuple[AdvisorEventFact | None, list[AdvisorEventFact]]:
        low = raw_text.lower()
        ent = entities or {}
        # 1. Explicit season number match
        s_num = ent.get("season_number")
        if s_num is None:
            sm = re.search(r"(?:season|সিজন|সেশন)\s*(\d+)|\bs(\d+)\b", low)
            if sm:
                s_num = sm.group(1) or sm.group(2)
        if s_num is not None:
            s_str = str(s_num)
            for ev in snap.events:
                if f"season {s_str}" in ev.title_en.lower() or f"s{s_str}" in ev.short_title_en.lower() or f"সিজন {s_str}" in ev.title_bn.translate(_BN_TO_ASCII):
                    return ev, []

        # 2. Match token/keyword across active events (detect ambiguity if multiple distinct events match equally)
        hint_low = f"{low} {str(ent.get('event_hint') or '').lower()}".strip()
        tok_hint = str(ent.get("token") or "").strip().lower()
        etype_hint = str(ent.get("event_type") or "").strip().lower()
        if not etype_hint and re.search(r"(?i)\b(?:spot|tourn[a-z]*|tornament)\b|স্পট|টুর্নামেন্ট", hint_low):
            etype_hint = "spot_tournament"
        has_defi_kw = bool(re.search(r"(?i)\b(?:defi|vault|nfxcf|rwa|earn|stake)\b|ডিফাই|ভল্ট", hint_low))
        _quote_tokens = {"usdt", "usdc", "busd", "usd"}
        scored_matches: list[AdvisorEventFact] = []
        for ev in snap.events:
            tok = ev.prize_token.lower()
            matched = False
            if tok and len(tok) >= 2 and (tok not in _quote_tokens or has_defi_kw or tok == tok_hint):
                if tok == tok_hint or re.search(rf"\b{re.escape(tok)}\b", hint_low):
                    matched = True
            if not matched:
                for word in re.findall(r"[a-z0-9]{3,}", f"{ev.short_title_en} {ev.title_en}".lower()):
                    if word in hint_low and word not in ("spot", "trading", "tournament", "binance", "event", "alpha", "events", "season"):
                        matched = True
                        break
            if matched:
                if etype_hint and ev.event_type == etype_hint:
                    return ev, []
                scored_matches.append(ev)

        if len(scored_matches) == 1:
            return scored_matches[0], []
        if len(scored_matches) > 1:
            return None, scored_matches[:3]

        # 2b. If user asked specifically about a spot tournament (and multiple spot events exist), check type ambiguity
        if etype_hint == "spot_tournament" and re.search(r"(?i)\b(?:spot|tourn[a-z]*|tornament)\b|স্পট|টুর্নামেন্ট", hint_low):
            spot_evs = [e for e in snap.events if e.event_type == "spot_tournament"]
            if len(spot_evs) == 1:
                return spot_evs[0], []
            if len(spot_evs) > 1 and not ctx:
                return None, spot_evs[:3]

        # 3. Context fallback if session event exists
        if ctx and ctx.get("event_id") and str(ctx["event_id"]) in snap.by_id:
            return snap.by_id[str(ctx["event_id"])], []

        # 4. Event-type filter or best-ranked default (trading volume questions prefer Spot/Alpha over DeFi vaults)
        pool_cands = list(snap.events)
        if etype_hint:
            typed = [e for e in pool_cands if e.event_type == etype_hint]
            if typed:
                pool_cands = typed
        elif not has_defi_kw and re.search(r"(?i)\b(?:volume|volum|valume|vol|trade|spot)\b|ভলিউম|ট্রেড", hint_low):
            trade_evs = [e for e in pool_cands if e.event_type in ("spot_tournament", "alpha_trading")]
            if trade_evs:
                pool_cands = trade_evs
        tmp_snap = AdvisorSnapshot(
            built_at=snap.built_at,
            snapshot_hash=snap.snapshot_hash,
            events=pool_cands,
            by_id={e.event_id: e for e in pool_cands},
            hidden_category_keys=snap.hidden_category_keys,
        )
        ranked = rank_events(tmp_snap, mode="most_profitable", limit=1)
        return (ranked[0] if ranked else None), []

    async def _clarify_ambiguous_event(
        self,
        *,
        user_id: int,
        surface: str,
        candidates: list[AdvisorEventFact],
        raw_text: str,
        intent: str,
        lang: str,
        quota: dict[str, Any],
        now_utc: datetime | None,
    ) -> AdvisorResponse:
        opts: list[dict[str, Any]] = []
        for idx, ev in enumerate(candidates[:3]):
            lbl = ev.title_for(lang)
            if intent == "reward_simulation":
                vol = _extract_volume_usd(raw_text) or Decimal("1000")
                p_txt = f"{ev.short_title_en} reward for ${format_decimal(vol)}"
            elif intent == "claim_deadline":
                p_txt = f"{ev.short_title_en} end time deadline"
            elif intent == "join_guide":
                p_txt = f"How to join {ev.short_title_en}"
            else:
                p_txt = f"{ev.short_title_en} details"
            opts.append({
                "label": lbl,
                "primary": idx == 0,
                "action_type": "re_ask",
                "prompt": p_txt,
            })
        prompt = (
            "কোন ইভেন্টের কথা বলছেন? নিচে থেকে বেছে নিন:"
            if lang == "bn"
            else "Which event did you mean? Choose one below:"
        )
        return await self._build_clarification(
            user_id=user_id,
            surface=surface,
            intent=f"clarify_{intent}",
            prompt_text=prompt,
            options=opts,
            lang=lang,
            quota=quota,
            now_utc=now_utc,
        )

    @staticmethod
    def _collect_pack_allowed_numbers(pack: dict[str, Any], raw_text: str = "") -> set[str]:
        """Collect all verbatim numeric tokens from grounded DATA_PACK plus clean normalized forms."""
        blob = json.dumps(pack, ensure_ascii=False, default=str) + " " + (raw_text or "")
        blob = blob.translate(_BN_TO_ASCII)
        allowed: set[str] = set()
        for num in re.findall(r"\d+(?:[.,]\d+)?", blob):
            allowed.add(num)
            allowed.add(num.replace(",", ""))
        # Also allow common pack figures & stated time/constants (1000 volume basis, 24h, 0.2%, etc.)
        allowed.update({"0", "1", "2", "3", "10", "100", "1000", "1,000", "2000", "2,000", "24", "15", "6"})
        return allowed

    @staticmethod
    def _validate_explained_text(
        text: str,
        *,
        pack: dict[str, Any],
        raw_text: str = "",
    ) -> tuple[bool, str, list[str]]:
        """Stage E: Verify every number in Gemini explanation matches DATA_PACK, USDT is present when required, no raw dumps."""
        txt = (text or "").strip()
        if not txt:
            return False, "empty_output", []
        if _FORBIDDEN_PROMISE_RE.search(txt):
            return False, "forbidden_promise", ["promise"]
        if _WALLET_SENSITIVE_RE.search(txt):
            return False, "wallet_leak", ["wallet"]
        # Bug 3 guard: reject ANY raw DB snake_case identifier or known internal field key in explained prose
        txt_no_url = re.sub(r"https?://\S+", "", txt)
        bad_fields: list[str] = []
        for candidate_snake in _RAW_FIELD_NAMES_RE.findall(txt_no_url):
            if candidate_snake not in bad_fields:
                bad_fields.append(candidate_snake)
        for deny_tok in _RAW_FIELD_DENYLIST:
            if re.search(rf"\b{re.escape(deny_tok)}\b", txt_no_url) and deny_tok not in bad_fields:
                bad_fields.append(deny_tok)
        if bad_fields:
            return False, f"raw_field_leak:{','.join(bad_fields[:4])}", bad_fields[:4]

        allowed = AdvisorEngine._collect_pack_allowed_numbers(pack, raw_text=raw_text)
        allowed_decs: list[Decimal] = []
        for a in allowed:
            try:
                allowed_decs.append(Decimal(a.replace(",", "")))
            except (InvalidOperation, ValueError):
                continue

        # Normalize Bengali numerals inside generated text before checking
        norm_txt = _expand_human_multipliers(txt)
        offending: list[str] = []
        for raw_num in re.findall(r"\d+(?:[.,]\d+)?", norm_txt):
            clean = raw_num.replace(",", "")
            if raw_num in allowed or clean in allowed:
                continue
            try:
                val = Decimal(clean)
            except (InvalidOperation, ValueError):
                offending.append(raw_num)
                continue
            # Check display rounding match (within 1.5% / 0.15 for decimals) ONLY against non-tiny pack decimals
            matched = False
            for ad in allowed_decs:
                if ad == val:
                    matched = True
                    break
                if abs(ad - val) <= max(Decimal("0.05"), abs(ad) * Decimal("0.005")):
                    matched = True
                    break
            if not matched:
                offending.append(raw_num)

        if offending:
            return False, f"unverified_numbers:{','.join(offending[:5])}", offending[:5]

        # Enforce mandatory USDT companion value beside token reward when pack specifies it
        if pack.get("require_usdt") and not pack.get("price_unavailable"):
            if "$" not in txt and "usdt" not in txt.lower():
                return False, "missing_usdt_value", ["USDT value missing"]

        return True, "", []

    async def _stage_d_explain_with_validation(
        self,
        *,
        intent: str,
        pack: dict[str, Any],
        fallback_text: str,
        raw_text: str,
        lang: str,
        beginner: bool = False,
        skip_gemini: bool = False,
        timings: dict[str, float] | None = None,
    ) -> tuple[str, str]:
        """Stage D+E: Ask Gemini to explain DATA_PACK naturally; validate numbers/USDT, retry once, else fallback."""
        if skip_gemini or self.gemini is None or not hasattr(self.gemini, "generate_advisor_json"):
            return fallback_text, "deterministic"

        pack_prompt = {k: v for k, v in pack.items() if k not in ("allowed_extra_nums",)}
        lang_rule = (
            "Write in clear, natural Bengali (script) with English technical terms (Spot, ALLO, volume, USDT, reward) and ASCII digits 0-9."
            if lang == "bn"
            else "Write in clear, natural, friendly English with ASCII digits 0-9."
        )
        base_sys = (
            "You are BME Advisor (Binance Events Bot). Explain what DATA_PACK means directly for THIS user's question.\n"
            f"INTENT: {intent}\n"
            "STRICT RULES:\n"
            "1. Answer what the user specifically asked FIRST (headline), then add 1-2 short supporting facts.\n"
            "2. Use ONLY verbatim numbers, dates, tokens, and full event titles from DATA_PACK — NEVER invent, estimate, truncate, or alter any number or event title.\n"
            "3. When DATA_PACK has a token reward + USDT value, ALWAYS include BOTH together.\n"
            "4. If DATA_PACK marks price unavailable or alpha cutoff unpublished, state that honesty note plainly.\n"
            "5. NEVER output snake_case identifiers or internal keys (like reward_basis, prize_pool, min_volume_usd, event_id); use natural human words only (e.g. 'প্রতি 1,000 volume-এ reward' / 'reward per 1,000 volume', 'মোট prize pool' / 'prize pool'). Never use profit-guarantee words, keep under 420 characters.\n"
            f"6. {lang_rule}\n"
            + ("7. Use simple beginner-friendly words.\n" if beginner else "")
            + 'Return STRICT JSON ONLY: {"explanation": "..."}'
        )
        user_prompt = f"USER_QUESTION: {raw_text}\nDATA_PACK: {json.dumps(pack_prompt, ensure_ascii=False, default=str)}"

        sys_inst = base_sys
        last_fail = "unknown"
        for attempt in range(2):
            t_d0 = time.monotonic()
            stage_t = EXPLAIN_TIMEOUT_SECONDS if attempt == 0 else VALIDATE_RETRY_TIMEOUT_SECONDS
            res, g_err = await self._call_gemini_json(
                feature="advisor_answer",
                system_instruction=sys_inst,
                user_prompt=user_prompt,
                max_output_tokens=450,
                timeout_s=stage_t,
            )
            if timings is not None:
                timings["gemini_ms"] = float(timings.get("gemini_ms", 0.0)) + max(0.0, (time.monotonic() - t_d0) * 1000.0)
            if res is None:
                last_fail = g_err or "empty_response"
                break
            exp_txt = str(res.get("explanation") or res.get("answer") or "").strip()
            exp_txt = exp_txt.translate(_BN_TO_ASCII)
            ok_v, v_reason, bad_vals = self._validate_explained_text(exp_txt, pack=pack, raw_text=raw_text)
            if ok_v:
                self._last_success_at = datetime.now(timezone.utc)
                return exp_txt, ("gemini" if attempt == 0 else "gemini_retry_ok")
            last_fail = v_reason
            logger.warning(
                "advisor_validation_rejected intent=%s attempt=%d reason=%s offending=%s",
                intent,
                attempt + 1,
                v_reason,
                bad_vals,
            )
            sys_inst = (
                base_sys
                + f"\nCORRECTION REQUIRED: Previous draft failed ({v_reason}; offending={bad_vals}). "
                "Copy numbers and USDT equivalents verbatim from DATA_PACK ONLY."
            )

        logger.info("advisor_explain_fallback intent=%s reason=%s", intent, last_fail)
        if last_fail == "timeout":
            t_note = (
                "\n(ℹ️ বিস্তারিত AI ব্যাখ্যা এই মুহূর্তে তৈরি করা যায়নি — সরাসরি যাচাইকৃত তথ্য দেওয়া হলো।)"
                if lang == "bn"
                else "\n(ℹ️ Detailed explanation could not be prepared right now — showing verified data directly.)"
            )
            if "তৈরি করা যায়নি" not in fallback_text and "could not be prepared" not in fallback_text:
                fallback_text = fallback_text + t_note
        return fallback_text, f"fallback:{last_fail}"

    async def _answer_chart_query(
        self,
        *,
        user_id: int,
        raw_text: str,
        lang: str,
        surface: str,
        quota: dict[str, Any],
        now_utc: datetime | None,
        skip_charge: bool,
        token_override: dict[str, Any] | None = None,
        interval_override: str | None = None,
        ctx: dict[str, Any] | None = None,
        skip_gemini: bool = False,
        timings: dict[str, float] | None = None,
    ) -> AdvisorResponse:
        sess_tok = (ctx or {}).get("chart_token") if isinstance(ctx, dict) else None
        res = await resolve_advisor_chart_and_quote(
            self.market_data,
            raw_query=raw_text if token_override is None else f"{token_override.get('symbol', '')} {interval_override or '1h'}",
            session_token=token_override or sess_tok,
            lang=lang,
        )
        st = res.get("status")
        if st in ("clarify_missing", "clarify_ambiguous"):
            cands = res.get("candidates") or []
            interval = str(res.get("interval") or "1h")
            opts = []
            for idx, tk in enumerate(cands[:3]):
                sym = str(tk.get("symbol") or "").upper()
                nm = str(tk.get("name") or sym)
                opts.append({
                    "label": f"{sym} · {nm} ({interval})",
                    "primary": idx == 0,
                    "action_type": "chart_symbol",
                    "symbol": sym,
                    "interval": interval,
                    "token_dict": {
                        "id": tk.get("id") or tk.get("registry_id"),
                        "symbol": sym,
                        "name": nm,
                        "alpha_id": tk.get("alpha_id"),
                        "spot_base": tk.get("spot_base"),
                        "coingecko_id": tk.get("coingecko_id"),
                        "contract_address": tk.get("contract_address"),
                        "chain_id": tk.get("chain_id"),
                        "is_alpha_listed": tk.get("is_alpha_listed"),
                        "is_spot_listed": tk.get("is_spot_listed"),
                    },
                })
            prompt = (
                "কোন টোকেনের চার্ট দেখতে চান?"
                if st == "clarify_missing" and lang == "bn"
                else ("Which token chart do you want?" if st == "clarify_missing" else (
                    f"'{res.get('query')}' নামে একাধিক টোকেন পাওয়া গেছে — কোনটি?"
                    if lang == "bn"
                    else f"Multiple tokens matched '{res.get('query')}' — which one?"
                ))
            )
            return await self._build_clarification(
                user_id=user_id, surface=surface, intent="chart",
                prompt_text=prompt, options=opts, lang=lang, quota=quota, now_utc=now_utc,
            )

        if st != "ok":
            txt = (
                f"দুঃখিত, '{res.get('query') or raw_text}'-এর লাইভ চার্ট বা দাম পাওয়া যায়নি।"
                if lang == "bn"
                else f"Sorry, could not find live chart or price data for '{res.get('query') or raw_text}'."
            )
            return AdvisorResponse(
                ok=False, kind="error", language=lang, title="Chart Unavailable",
                body_text=txt, html_text=escape(txt),
                remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
            )

        q_type = "price_chart_bnb" if str(res.get("symbol")).upper() == "BNB" and res.get("interval") == "1h" else None
        rem = await self._charge_and_record_trending(
            user_id=user_id, quota=quota, q_type=q_type, lang=lang,
            skip_charge=skip_charge, now_utc=now_utc,
        )
        tok = res["token"]
        sym = res["symbol"]
        interval = res["interval"]
        await self._save_context(
            user_id,
            {"topic": "chart", "token": sym, "chart_token": tok, "kline_stats": res.get("kline_stats") or {}, "last_intent": "token_chart"},
            now_utc=now_utc,
        )

        price_dec = res.get("price") if res.get("price") is not None else res.get("price_usd")
        price_unavail = price_dec is None or bool(res.get("price_unavailable"))
        price_txt = format_token_price(price_dec) if price_dec is not None else format_price_unavailable_line(lang)
        chg = res.get("change_24h")
        chg_txt = f"{chg:+.2f}%" if chg is not None else "N/A"
        listing_lines = res.get("listing_lines") or []
        venue_disp = str(res.get("venue") or res.get("venue_display") or "Binance")
        time_lbl = _short_dhaka_time_label(now_utc or datetime.now(timezone.utc), lang)

        caption_bn = (
            f"📊 <b>{escape(sym)} · {escape(interval)} Chart</b>\n"
            f"দাম: <b>{escape(price_txt)}</b> (24h: {escape(chg_txt)})\n"
            + ("\n".join(escape(l) for l in listing_lines) + "\n" if listing_lines else "")
            + "\n💾 <i>সেভ করতে নিচের Save বাটনে চাপুন বা ছবিতে ট্যাপ করে Save দিন।</i>"
        )
        caption_en = (
            f"📊 <b>{escape(sym)} · {escape(interval)} Chart</b>\n"
            f"Price: <b>{escape(price_txt)}</b> (24h: {escape(chg_txt)})\n"
            + ("\n".join(escape(l) for l in listing_lines) + "\n" if listing_lines else "")
            + "\n💾 <i>Tap Save PNG below or long-press the chart image to save.</i>"
        )

        fallback_body = (
            f"{sym} ({interval}) চার্ট: বর্তমান দাম {price_txt} (24h: {chg_txt})।"
            + (f" {listing_lines[0]}।" if listing_lines else "")
            + " সেভ করতে Save বাটনে চাপুন।"
            if lang == "bn"
            else f"{sym} ({interval}) chart: live price is {price_txt} (24h: {chg_txt})."
            + (f" {listing_lines[0]}." if listing_lines else "")
            + " Tap Save PNG to keep the image."
        )
        chart_pack = {
            "symbol": sym,
            "interval": interval,
            "price": price_txt,
            "price_unavailable": price_unavail,
            "change_24h": chg_txt,
            "listing": listing_lines[0] if listing_lines else "",
            "source": venue_disp,
            "time": time_lbl,
            "require_usdt": False,
        }
        explained_cap, _ = await self._stage_d_explain_with_validation(
            intent="token_chart",
            pack=chart_pack,
            fallback_text=fallback_body,
            raw_text=raw_text,
            lang=lang,
            skip_gemini=skip_gemini,
            timings=timings,
        )
        caption_final = f"📊 <b>{escape(sym)} · {escape(interval)} Chart</b>\n{escape(explained_cap)}"

        rows = [
            {"label": "Price" if lang == "en" else "দাম", "value": price_txt},
            {"label": "24h Change", "value": chg_txt},
            {"label": "Interval", "value": interval},
        ]
        kstats = res.get("kline_stats") or {}
        if kstats.get("high") and kstats.get("low"):
            rows.append({"label": "Range (High / Low)", "value": f"${kstats['high']} / ${kstats['low']}"})

        return AdvisorResponse(
            ok=True,
            kind="chart",
            language=lang,
            title=f"{sym} · {interval} Chart",
            subtitle=listing_lines[0] if listing_lines else venue_disp,
            badge="LIVE",
            body_text=explained_cap,
            html_text=caption_final,
            rows=rows,
            footnote=(f"{time_lbl}-এর হিসাব · Source: {venue_disp}" if lang == "bn" else f"Updated {time_lbl} · Source: {venue_disp}"),
            chart={
                "png_bytes": res.get("png_bytes"),
                "symbol": sym,
                "name": res.get("name"),
                "interval": interval,
                "caption_bn": caption_bn if skip_gemini else caption_final,
                "caption_en": caption_en if skip_gemini else caption_final,
                "price_text": price_txt,
                "change_24h": chg_txt,
                "listing_lines": listing_lines,
                "save_filename": f"bme-chart-{sym.lower()}-{interval}.png",
                "token_id": tok.get("id") or tok.get("registry_id") or sym,
            },
            remaining=rem,
            daily_limit=quota["daily_limit"],
            consumed_quota=not skip_charge,
            follow_up_chips=["এটা কেন নামছে?" if lang == "bn" else "Why is it moving?", f"{sym} alert set"],
        )

    async def _answer_chart_followup(
        self,
        *,
        user_id: int,
        ctx: dict[str, Any],
        lang: str,
        quota: dict[str, Any],
        skip_charge: bool,
        now_utc: datetime | None,
    ) -> AdvisorResponse:
        tok = ctx.get("chart_token") or {}
        sym = str(tok.get("symbol") or "Token").upper()
        stats = ctx.get("kline_stats") or {}
        rem = await self._charge_and_record_trending(
            user_id=user_id, quota=quota, q_type=None, lang=lang,
            skip_charge=skip_charge, now_utc=now_utc,
        )
        chg = stats.get("change_pct") or "N/A"
        hi = stats.get("high") or "N/A"
        lo = stats.get("low") or "N/A"
        if lang == "bn":
            body = (
                f"{sym}-এর সাম্প্রতিক চার্টের তথ্য অনুযায়ী পরিবর্তন {chg} (High ${hi} / Low ${lo})।\n"
                "সঠিক নিউজ বা ব্যক্তিগত ভবিষ্যদ্বাণী ছাড়াই শুধু চার্টের রেঞ্জ ও ভলিউম দেখাচ্ছে।"
            )
        else:
            body = (
                f"Based on {sym}'s recent kline range, movement is {chg} (High ${hi} / Low ${lo}).\n"
                "I only state observed chart range & volume — no unverified news speculation."
            )
        return AdvisorResponse(
            ok=True, kind="answer", language=lang, title=f"{sym} Chart Summary",
            subtitle="Kline observations" if lang == "en" else "চার্টের পর্যবেক্ষণ",
            badge="LIVE", body_text=body, html_text=escape(body),
            rows=[
                {"label": "Change", "value": str(chg)},
                {"label": "High / Low", "value": f"${hi} / ${lo}"},
            ],
            footnote=f"Source: Binance · {rem}/{quota['daily_limit']}",
            remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
        )

    async def _answer_price_quote(
        self,
        *,
        user_id: int,
        raw_text: str,
        lang: str,
        surface: str = "bot",
        quota: dict[str, Any],
        skip_charge: bool,
        now_utc: datetime | None,
        ctx: dict[str, Any] | None = None,
        skip_gemini: bool = False,
        timings: dict[str, float] | None = None,
    ) -> AdvisorResponse:
        if self.market_data is None:
            txt = format_price_unavailable_line(lang)
            return AdvisorResponse(
                ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt),
                remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
            )
        from bot.services.advisor_analytics import extract_chart_query_and_interval
        q, _ = extract_chart_query_and_interval(raw_text)
        q = re.sub(r"(?i)\b(?:price|rate|worth|dam|koto|ekhon|oitar|etar)\b|দাম|কত|এখন|ওটার", "", q or "").strip()
        if not q and ctx and (ctx.get("token") or ctx.get("chart_token")):
            ct = ctx.get("chart_token")
            q = str(ct.get("symbol") if isinstance(ct, dict) else ctx.get("token") or "").strip()
        if not q:
            q = "BNB"
        sr = await self.market_data.search_tokens_unified(q, feature="tools_price", limit=4)
        # Disambiguate ambiguous token or typo suggestions (e.g. "BMB" -> BNB) via clarification buttons (0 quota)
        if not sr.matches and getattr(sr, "suggestions", None):
            opts = []
            for idx, sg in enumerate(sr.suggestions[:3]):
                s_sym = str(sg.get("symbol") or "").upper()
                s_nm = str(sg.get("name") or s_sym)
                opts.append({
                    "label": f"{s_sym} · {s_nm}",
                    "primary": idx == 0,
                    "action_type": "re_ask",
                    "prompt": f"What is {s_sym} price?",
                })
            prompt = (
                f"'{q}' খুঁজে পাওয়া যায়নি — আপনি কি নিচের কোনো টোকেনের দাম জানতে চাচ্ছেন?"
                if lang == "bn"
                else f"Could not find exact '{q}' — did you mean one of these tokens?"
            )
            return await self._build_clarification(
                user_id=user_id, surface=surface, intent="price_typo_clarify",
                prompt_text=prompt, options=opts, lang=lang, quota=quota, now_utc=now_utc,
            )
        if getattr(sr, "kind", "") == "disambiguate" and len(sr.matches) > 1:
            opts = [
                {
                    "label": f"{str(m.get('symbol') or '').upper()} · {str(m.get('name') or '')}",
                    "primary": idx == 0,
                    "action_type": "re_ask",
                    "prompt": f"What is {str(m.get('symbol') or '').upper()} price?",
                }
                for idx, m in enumerate(sr.matches[:3])
            ]
            prompt = f"'{q}' নামে একাধিক টোকেন আছে — কোনটি?" if lang == "bn" else f"Multiple tokens match '{q}' — which one?"
            return await self._build_clarification(
                user_id=user_id, surface=surface, intent="price_ambig_clarify",
                prompt_text=prompt, options=opts, lang=lang, quota=quota, now_utc=now_utc,
            )

        tok = sr.matches[0] if sr.matches else None
        if not tok:
            txt = f"'{q}'-এর দাম পাওয়া যায়নি।" if lang == "bn" else f"Price not found for '{q}'."
            return AdvisorResponse(
                ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt),
                remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
            )
        quote = await self.market_data.get_universal_quote(tok)
        p = quote.get("price") if quote else None
        price_unavail = p is None
        p_txt = format_token_price(p) if p is not None else format_price_unavailable_line(lang)
        chg = quote.get("percent_change_24h") if quote else None
        chg_txt = f"{Decimal(str(chg)):+.2f}%" if chg is not None else "N/A"
        sym = str(tok.get("symbol") or q).upper()
        reg_snap = getattr(self.market_data, "_registry_snapshot", None)
        from bot.services.registry import format_listing_lines, resolve_token_listing_states

        a_state, s_state = resolve_token_listing_states(tok, reg_snap)
        listing_lines = format_listing_lines(a_state, s_state, lang)
        list_tail = f" {' '.join(listing_lines)}" if listing_lines else ""
        await self._save_context(user_id, {"topic": "price", "token": sym, "chart_token": tok, "last_intent": "token_price"}, now_utc=now_utc)
        rem = await self._charge_and_record_trending(
            user_id=user_id, quota=quota, q_type=None, lang=lang,
            skip_charge=skip_charge, now_utc=now_utc,
        )
        fb_body = (
            (f"{sym}-এর বর্তমান দাম {p_txt} (গত 24 ঘণ্টায় পরিবর্তন {chg_txt})।{list_tail}" if not price_unavail else f"{sym}: {p_txt}। এখন লাইভ প্রাইস ফিড পাওয়া যায়নি।{list_tail}")
            if lang == "bn"
            else (f"{sym} is currently trading at {p_txt} (24h change: {chg_txt}).{list_tail}" if not price_unavail else f"{sym}: {p_txt} right now.{list_tail}")
        )
        pack = {
            "symbol": sym,
            "name": str(tok.get("name") or sym),
            "price": p_txt,
            "price_unavailable": price_unavail,
            "change_24h": chg_txt,
            "listing": " · ".join(listing_lines),
            "require_usdt": not price_unavail,
        }
        explained, _ = await self._stage_d_explain_with_validation(
            intent="token_price", pack=pack, fallback_text=fb_body, raw_text=raw_text,
            lang=lang, skip_gemini=skip_gemini, timings=timings,
        )
        tok_rows = [
            {"label": "Price", "value": p_txt},
            {"label": "24h", "value": chg_txt},
        ]
        if listing_lines:
            tok_rows.append({"label": "Binance Listing" if lang == "en" else "Binance লিস্টিং", "value": " · ".join(listing_lines)})
        return AdvisorResponse(
            ok=True, kind="answer", language=lang, title=f"{sym} Price",
            subtitle=listing_lines[0] if listing_lines else str(tok.get("name") or sym), badge="LIVE",
            body_text=explained,
            html_text=f"<b>{escape(sym)}</b>\n{escape(explained)}",
            rows=tok_rows,
            footnote="Source: Binance",
            remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
            follow_up_chips=[f"{sym} 1h chart", f"{sym} alert set"],
        )

    async def _answer_list_alerts(
        self, *, user_id: int, lang: str, quota: dict[str, Any], skip_charge: bool, now_utc: datetime | None,
        skip_gemini: bool = False, timings: dict[str, float] | None = None,
    ) -> AdvisorResponse:
        pa = await self.db.list_price_alerts(user_id=user_id, enabled_only=False)
        wa = await self.db.list_whale_alerts(user_id=user_id, enabled_only=False)
        sa = await self.db.list_spike_alerts(user_id=user_id, enabled_only=False)
        rem = await self._charge_and_record_trending(
            user_id=user_id, quota=quota, q_type="list_my_alerts", lang=lang,
            skip_charge=skip_charge, now_utc=now_utc,
        )
        rows: list[dict[str, str]] = []
        for a in pa[:5]:
            rows.append({
                "label": f"Price · {a.get('symbol')}",
                "value": f"{a.get('direction')} ${format_decimal(a.get('target_price'))} ({'ON' if a.get('enabled') else 'OFF'})",
            })
        for a in wa[:3]:
            rows.append({
                "label": f"Whale · {a.get('symbol')}",
                "value": f">= ${format_decimal(a.get('min_amount_usdt'))} ({a.get('side')})",
            })
        for a in sa[:3]:
            rows.append({
                "label": f"Spike · {a.get('symbol')}",
                "value": f"{a.get('direction')} {format_decimal(a.get('min_percent'))}% / {a.get('window_minutes')}m",
            })
        total_cnt = len(pa) + len(wa) + len(sa)
        if not rows:
            fb_body = "আপনার কোনো active alert সেট করা নেই। যেমন লিখতে পারেন: \"BNB price alert set করো $950-এর উপরে\"।" if lang == "bn" else "You have no active alerts yet. Try: \"Set BNB price alert above $950\"."
        else:
            fb_body = f"আপনার মোট {total_cnt}টি alert আছে — নিচে টোকেন ও শর্তগুলো দেখানো হলো।" if lang == "bn" else f"You have {total_cnt} configured alert(s) shown below."
        pack = {"total_alerts": total_cnt, "alerts_preview": rows[:5], "require_usdt": False}
        body, _ = await self._stage_d_explain_with_validation(
            intent="my_alerts", pack=pack, fallback_text=fb_body, raw_text="Show my alerts",
            lang=lang, skip_gemini=skip_gemini, timings=timings,
        )
        return AdvisorResponse(
            ok=True, kind="answer", language=lang,
            title="আমার Alerts" if lang == "bn" else "My Alerts",
            badge="LIVE", body_text=body, html_text=escape(body),
            rows=rows,
            footnote=f"BME Alerts · {rem}/{quota['daily_limit']}",
            remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
        )

    async def _answer_subscription_or_profile(
        self,
        *,
        user_id: int,
        intent: str,
        lang: str,
        quota: dict[str, Any],
        skip_charge: bool,
        now_utc: datetime | None,
        skip_gemini: bool = False,
        timings: dict[str, float] | None = None,
    ) -> AdvisorResponse:
        sub_row = await self.db.get_subscription(user_id) if hasattr(self.db, "get_subscription") else None
        prof = await self.db.get_advisor_profile(user_id) or {}
        rem = await self._charge_and_record_trending(
            user_id=user_id, quota=quota, q_type=None, lang=lang, skip_charge=skip_charge, now_utc=now_utc,
        )
        is_prem = bool(quota.get("is_premium"))
        exp_dt = (sub_row or {}).get("expires_at")
        plan_nm = str((sub_row or {}).get("plan") or ("Premium" if is_prem else "Free"))
        unlim = bool((sub_row or {}).get("unlimited"))
        exp_s = (
            ("আনলিমিটেড (মেয়াদ শেষ নেই)" if lang == "bn" else "Unlimited (no expiry)")
            if unlim
            else (format_utc_dhaka(exp_dt, lang) if exp_dt else ("সক্রিয় নয়" if lang == "bn" else "No active expiry"))
        )
        if lang == "bn":
            fb = (
                f"আপনার প্ল্যান: {plan_nm} ({'সক্রিয়' if is_prem else 'ফ্রি'})। মেয়াদ: {exp_s}। "
                f"আজ Advisor প্রশ্ন বাকি আছে {rem}/{quota['daily_limit']}টি।"
            )
        else:
            fb = (
                f"Your plan: {plan_nm} ({'Active' if is_prem else 'Free'}). Expiry: {exp_s}. "
                f"Advisor quota today: {rem}/{quota['daily_limit']} remaining."
            )
        rows = [
            {"label": "Plan", "value": plan_nm},
            {"label": "Status" if lang == "en" else "অবস্থা", "value": ("Active" if is_prem else "Free") if lang == "en" else ("সক্রিয়" if is_prem else "ফ্রি")},
            {"label": "Expires" if lang == "en" else "মেয়াদ", "value": exp_s},
            {"label": "Advisor Today", "value": f"{rem}/{quota['daily_limit']}"},
        ]
        if prof.get("budget_usdt"):
            rows.append({"label": "Saved Budget", "value": f"${format_decimal(prof['budget_usdt'])}"})
        pack = {"plan": plan_nm, "is_premium": is_prem, "expires": exp_s, "remaining": rem, "daily_limit": quota["daily_limit"], "require_usdt": False}
        explained, _ = await self._stage_d_explain_with_validation(
            intent=intent, pack=pack, fallback_text=fb, raw_text="subscription status",
            lang=lang, skip_gemini=skip_gemini, timings=timings,
        )
        return AdvisorResponse(
            ok=True, kind="answer", language=lang,
            title="Subscription & Profile" if lang == "en" else "সাবস্ক্রিপশন ও প্রোফাইল",
            badge="LIVE", body_text=explained, html_text=escape(explained),
            rows=rows, footnote=f"BME Account · {rem}/{quota['daily_limit']}",
            remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
        )

    async def _answer_capabilities(
        self, *, user_id: int, lang: str, quota: dict[str, Any], skip_charge: bool, now_utc: datetime | None
    ) -> AdvisorResponse:
        rem = await self._charge_and_record_trending(user_id=user_id, quota=quota, q_type=None, lang=lang, skip_charge=skip_charge, now_utc=now_utc)
        if lang == "bn":
            txt = (
                "হ্যালো! আমি BME Advisor। চলমান Spot, DeFi, Alpha ও Booster ইভেন্ট, আপনার ভলিউম অনুযায়ী রিওয়ার্ড ও USDT মান হিসাব, "
                "লাইভ টোকেন দাম ও চার্ট, এবং আপনার Alert/Subscription নিয়ে সহজ বাংলা, ইংরেজি বা বাংলিশ যেকোনো প্রশ্নে সাহায্য করতে পারি।"
            )
        else:
            txt = (
                "Hi! I am BME Advisor. Ask me in Bengali, English, or Banglish about active Spot, DeFi, Alpha & Booster events, "
                "volume reward estimates with USDT values, live token prices & charts, or your alerts & subscription."
            )
        return AdvisorResponse(
            ok=True, kind="answer", language=lang, title="BME Advisor", badge="ONLINE",
            body_text=txt, html_text=escape(txt), remaining=rem, daily_limit=quota["daily_limit"],
            consumed_quota=not skip_charge,
        )

    async def _answer_list_watches(
        self, *, user_id: int, lang: str, quota: dict[str, Any], skip_charge: bool, now_utc: datetime | None
    ) -> AdvisorResponse:
        watches = await self.db.list_advisor_watches(user_id)
        snap = await build_advisor_snapshot(db=self.db, market_data=self.market_data, price_service=self.price_service, now_utc=now_utc)
        rem = await self._charge_and_record_trending(user_id=user_id, quota=quota, q_type=None, lang=lang, skip_charge=skip_charge, now_utc=now_utc)
        rows = []
        for w in watches:
            eid = str(w.get("event_id") or "")
            ev = snap.by_id.get(eid)
            title = ev.title_for(lang) if ev else eid[:8]
            val = (ev.time_left_bn if lang == "bn" else ev.time_left_en) if ev else "Ended / Unavailable"
            rows.append({"label": title, "value": val})
        body = (f"Watch list ({len(watches)}/{MAX_WATCHES_PER_USER})" if lang == "en" else f"Watch লিস্ট ({len(watches)}/{MAX_WATCHES_PER_USER})")
        return AdvisorResponse(
            ok=True, kind="answer", language=lang, title="Watch List",
            body_text=body, html_text=escape(body), rows=rows,
            remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
        )

    async def _answer_list_my_events(
        self, *, user_id: int, lang: str, quota: dict[str, Any], skip_charge: bool, now_utc: datetime | None
    ) -> AdvisorResponse:
        items = await self.db.list_advisor_my_events(user_id)
        snap = await build_advisor_snapshot(db=self.db, market_data=self.market_data, price_service=self.price_service, now_utc=now_utc)
        rem = await self._charge_and_record_trending(user_id=user_id, quota=quota, q_type=None, lang=lang, skip_charge=skip_charge, now_utc=now_utc)
        rows = []
        for it in items:
            eid = str(it.get("event_id") or "")
            ev = snap.by_id.get(eid)
            title = ev.title_for(lang) if ev else eid[:8]
            cd = format_utc_dhaka(ev.claim_deadline, lang) if (ev and ev.claim_deadline) else ("প্রকাশ করা হয়নি" if lang == "bn" else "Not published")
            rows.append({"label": title, "value": cd})
        body = (f"My Events ({len(items)}) — claim 24h & 2h আগে রিমাইন্ডার পাবেন।" if lang == "bn" else f"My Events ({len(items)}) — claim reminders sent 24h & 2h before deadline.")
        return AdvisorResponse(
            ok=True, kind="answer", language=lang, title="My Events",
            body_text=body, html_text=escape(body), rows=rows,
            remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
        )

    def _build_event_card_response(
        self,
        *,
        ev: AdvisorEventFact,
        lang: str,
        subtitle: str,
        body_lines: list[str],
        remaining: int,
        daily_limit: int,
        consumed: bool,
        extra_rows: list[dict[str, str]] | None = None,
    ) -> AdvisorResponse:
        rows = [
            {"label": "Prize pool", "value": f"{ev.prize_pool_text} (~${format_decimal(ev.prize_pool_usd)})" if ev.prize_pool_usd else ev.prize_pool_text},
            {"label": "Reward / Basis", "value": ev.reward_basis_text(lang)},
        ]
        if ev.cap_token is not None:
            rows.append({"label": "সর্বোচ্চ (cap)" if lang == "bn" else "Max Cap", "value": f"~${format_decimal(ev.cap_usdt)}" if ev.cap_usdt else f"{format_decimal(ev.cap_token)} {ev.prize_token}"})
        if ev.rank_1001_volume is not None and (ev.ranked_count_lower_bound or 0) > 1000:
            rows.append({"label": "Rank 1,001 volume" if lang == "en" else "Rank 1,001-এর volume", "value": format_whole_usd(ev.rank_1001_volume)})
        if extra_rows:
            rows.extend(extra_rows)
        rows.append({"label": "শেষ হবে" if lang == "bn" else "Ends", "value": format_utc_dhaka(ev.end_at, lang) if ev.end_at else ("প্রকাশ করা হয়নি" if lang == "bn" else "Not published")})
        rows.append({"label": "ঝুঁকি" if lang == "bn" else "Risk", "value": ev.risk_bn if lang == "bn" else ev.risk_en})
        time_lbl = _short_dhaka_time_label(ev.data_captured_at, lang)
        foot = f"{time_lbl}-এর হিসাব · Source: Binance" if lang == "bn" else f"{time_lbl} · Source: Binance"
        body = "\n".join(body_lines)
        return AdvisorResponse(
            ok=True,
            kind="answer",
            language=lang,
            title=ev.title_for(lang),
            subtitle=subtitle,
            badge="LIVE" if ev.status == "running" else ev.status.upper(),
            body_text=body,
            html_text=f"<b>{escape(ev.title_for(lang))}</b>\n{escape(body)}",
            rows=rows,
            footnote=foot,
            remaining=remaining,
            daily_limit=daily_limit,
            consumed_quota=consumed,
            follow_up_chips=["1,000 volume-এ কত?" if lang == "bn" else "Simulate $1,000", "Watch event"],
        )

    async def _answer_simulate_profit(
        self,
        *,
        user_id: int,
        ev: AdvisorEventFact,
        volume_usd: Decimal,
        lang: str,
        remaining: int,
        daily_limit: int,
        consumed: bool,
        now_utc: datetime | None,
        raw_text: str = "",
        skip_gemini: bool = False,
        timings: dict[str, float] | None = None,
    ) -> AdvisorResponse:
        sim = simulate_profit(ev, volume_usd=volume_usd, lang=lang)
        await self._save_context(
            user_id,
            {"topic": "event", "event_id": ev.event_id, "token": ev.prize_token, "last_volume_usd": str(volume_usd), "last_intent": "reward_simulation"},
            now_utc=now_utc,
        )
        tok = ev.prize_token

        def _fmt_sc(t_val: Decimal | None, u_val: Decimal | None) -> str:
            if t_val is None:
                return "প্রকাশ করা হয়নি" if lang == "bn" else "Not published"
            s = f"{format_decimal(t_val)} {tok}"
            if u_val is not None:
                s += f" (~${format_decimal(u_val)})"
            elif sim.get("tok_unavailable"):
                s += f" ({format_price_unavailable_line(lang)})"
            return s

        rows: list[dict[str, str]] = [
            {"label": "আনুমানিক (Expected)" if lang == "bn" else "Expected", "value": _fmt_sc(sim.get("expected_tok"), sim.get("expected_usd"))},
            {"label": "সেরা কেস (Best)" if lang == "bn" else "Best Case", "value": _fmt_sc(sim.get("best_tok"), sim.get("best_usd"))},
            {"label": "কম হলে (Worst)" if lang == "bn" else "Worst Case", "value": _fmt_sc(sim.get("worst_tok"), sim.get("worst_usd"))},
        ]
        if sim.get("cap_tok") is not None:
            rows.append({"label": "সর্বোচ্চ (cap)" if lang == "bn" else "Cap", "value": _fmt_sc(sim.get("cap_tok"), sim.get("cap_usd"))})
        if sim.get("est_cost_usd") is not None:
            rows.append({"label": "ফি/গ্যাস খরচ" if lang == "bn" else "Est. Fee/Gas", "value": f"~${format_decimal(sim['est_cost_usd'])}"})
        if sim.get("net_usd") is not None:
            rows.append({"label": "নিট ফলাফল (Net)" if lang == "bn" else "Est. Net", "value": f"~${format_decimal(sim['net_usd'])}"})

        exp_tok_s = _fmt_sc(sim.get("expected_tok"), sim.get("expected_usd"))
        vol_s = format_decimal(volume_usd)
        notes: list[str] = []
        if sim.get("is_net_negative"):
            notes.append("⚠️ খরচ অনুমিত রিওয়ার্ডের চেয়ে বেশি হতে পারে (Net negative)।" if lang == "bn" else "⚠️ Estimated fees/gas exceed expected reward (Net negative).")
        cost_n = sim.get("cost_note_bn") if lang == "bn" else sim.get("cost_note_en")
        if cost_n:
            notes.append(cost_n)
        if sim.get("is_alpha_cutoff_unknown"):
            notes.append("Binance Top-2,000 cutoff প্রকাশ করে না — এটা গ্যারান্টি নয়।" if lang == "bn" else "Binance does not publish the Top 2,000 cutoff — estimate only.")
        else:
            notes.append("লিডারবোর্ডের মোট ভলিউম বদলালে আপনার শেয়ার কমবেশি হতে পারে।" if lang == "bn" else "Your final share shifts as total eligible leaderboard volume changes.")

        ev_name = ev.short_title_bn if lang == "bn" else ev.short_title_en
        ranked_lb_note = (f" এখন পর্যন্ত অন্তত {ev.ranked_count_lower_bound:,} জন ranked আছে।" if ev.ranked_count_lower_bound else "") if lang == "bn" else (f" Currently at least {ev.ranked_count_lower_bound:,} users are ranked." if ev.ranked_count_lower_bound else "")
        if lang == "bn":
            fb_body = f"{ev_name}-এ ${vol_s} ভলিউম করলে আনুমানিক প্রায় {exp_tok_s} রিওয়ার্ড আসতে পারে।{ranked_lb_note}\n" + " ".join(notes)
        else:
            fb_body = f"At ${vol_s} volume in {ev_name}, your estimated reward is about {exp_tok_s}.{ranked_lb_note}\n" + " ".join(notes)

        pack = {
            "event_title": ev.title_for(lang),
            "volume_usd": vol_s,
            "expected_reward": exp_tok_s,
            "best_case": _fmt_sc(sim.get("best_tok"), sim.get("best_usd")),
            "worst_case": _fmt_sc(sim.get("worst_tok"), sim.get("worst_usd")),
            "cap": _fmt_sc(sim.get("cap_tok"), sim.get("cap_usd")) if sim.get("cap_tok") is not None else "Not capped/unspecified",
            "est_cost_usd": f"~${format_decimal(sim['est_cost_usd'])}" if sim.get("est_cost_usd") is not None else None,
            "net_usd": f"~${format_decimal(sim['net_usd'])}" if sim.get("net_usd") is not None else None,
            "ranked_participants": (f"at least {ev.ranked_count_lower_bound}" if ev.ranked_count_lower_bound else "Not published"),
            "alpha_cutoff_not_published": bool(sim.get("is_alpha_cutoff_unknown")),
            "price_unavailable": bool(sim.get("tok_unavailable")),
            "require_usdt": bool(sim.get("expected_tok") is not None and sim.get("expected_usd") is not None),
        }
        explained, _ = await self._stage_d_explain_with_validation(
            intent="reward_simulation",
            pack=pack,
            fallback_text=fb_body,
            raw_text=raw_text or f"${vol_s} volume reward",
            lang=lang,
            skip_gemini=skip_gemini,
            timings=timings,
        )
        time_lbl = _short_dhaka_time_label(ev.data_captured_at, lang)
        return AdvisorResponse(
            ok=True,
            kind="answer",
            language=lang,
            title=f"{ev_name} · ${vol_s}",
            subtitle=(ev.sector_label_bn if lang == "bn" else ev.sector_label_en),
            badge="LIVE" if ev.status == "running" else ev.status.upper(),
            body_text=explained,
            html_text=escape(explained),
            rows=rows,
            footnote=f"{time_lbl}-এর হিসাব · Source: Binance" if lang == "bn" else f"{time_lbl} · Source: Binance",
            remaining=remaining,
            daily_limit=daily_limit,
            consumed_quota=consumed,
        )

    async def _answer_leaderboard_cutoff(
        self,
        *,
        user_id: int,
        ev: AdvisorEventFact,
        lang: str,
        quota: dict[str, Any],
        skip_charge: bool,
        now_utc: datetime | None,
        raw_text: str = "",
        skip_gemini: bool = False,
        timings: dict[str, float] | None = None,
    ) -> AdvisorResponse:
        await self._save_context(user_id, {"topic": "event", "event_id": ev.event_id, "token": ev.prize_token, "last_intent": "leaderboard_cutoff"}, now_utc=now_utc)
        rem = await self._charge_and_record_trending(user_id=user_id, quota=quota, q_type=None, lang=lang, skip_charge=skip_charge, now_utc=now_utc)
        ranked_s = f"কমপক্ষে {ev.ranked_count_lower_bound:,} জন" if (ev.ranked_count_lower_bound and lang == "bn") else (f"at least {ev.ranked_count_lower_bound:,}" if ev.ranked_count_lower_bound else ("প্রকাশ করা হয়নি" if lang == "bn" else "Not published"))
        r1001_s = (
            f"${int(ev.rank_1001_volume.quantize(Decimal('1'))):,}"
            if (ev.rank_1001_volume is not None and ev.rank_1001_volume > 0)
            else None
        )
        if ev.event_type == "alpha_trading":
            fb = (
                f"{ev.title_for(lang)}: Binance Top-2,000 cutoff বা লাইভ লিডারবোর্ড প্রকাশ করে না, তাই নিশ্চিত কাটঅফ ভলিউম বলা সম্ভব নয়।"
                if lang == "bn"
                else f"{ev.title_for(lang)}: Binance does NOT publish the Top-2,000 cutoff volume or live leaderboard, so a safe cutoff cannot be claimed."
            )
        else:
            min_s = f"${format_decimal(ev.min_entry_usd)}" if ev.min_entry_usd else ("প্রকাশিত নয়" if lang == "bn" else "Not published")
            cutoff_part_bn = f" বর্তমান Rank 1,001-এর volume (proportional cutoff): {r1001_s}।" if r1001_s else ""
            cutoff_part_en = f" Current Rank 1,001 cutoff volume: {r1001_s}." if r1001_s else ""
            fb = (
                f"{ev.title_for(lang)}: Binance মোট অংশগ্রহণকারী প্রকাশ করে না, তবে এখন পর্যন্ত {ranked_s} ranked আছে।{cutoff_part_bn} সর্বনিম্ন যোগ্য ভলিউম {min_s} এবং প্রতি 1,000 ভলিউমে {ev.reward_basis_text(lang)}।"
                if lang == "bn"
                else f"{ev.title_for(lang)}: Binance does not publish total joined users, and at least {ev.ranked_count_lower_bound or 0:,} are ranked so far.{cutoff_part_en} Minimum volume is {min_s} with {ev.reward_basis_text(lang)}."
            )
        pack = {
            "event title": ev.title_for(lang),
            "ranked users": ranked_s,
            "Rank 1,001 cutoff volume": r1001_s or "Not published",
            "total_joined_not_published": True,
            "alpha_cutoff_not_published": ev.event_type == "alpha_trading",
            "minimum volume": f"${format_decimal(ev.min_entry_usd)}" if ev.min_entry_usd else "Not published",
            "reward rate": ev.reward_basis_text(lang),
            "require_usdt": bool(ev.per_1000_usdt is not None),
            "price_unavailable": bool(ev.token_price_unavailable),
        }
        explained, _ = await self._stage_d_explain_with_validation(
            intent="leaderboard_cutoff", pack=pack, fallback_text=fb, raw_text=raw_text or "cutoff",
            lang=lang, skip_gemini=skip_gemini, timings=timings,
        )
        c_rows = ([{"label": "Rank 1,001-এর volume" if lang == "bn" else "Rank 1,001 volume", "value": r1001_s}] if r1001_s else None)
        return self._build_event_card_response(
            ev=ev, lang=lang, subtitle=ev.reward_basis_text(lang),
            body_lines=[explained], remaining=rem, daily_limit=quota["daily_limit"], consumed=not skip_charge,
            extra_rows=c_rows,
        )

    async def _answer_join_guide(
        self,
        *,
        user_id: int,
        ev: AdvisorEventFact,
        lang: str,
        quota: dict[str, Any],
        skip_charge: bool,
        now_utc: datetime | None,
        raw_text: str = "",
        skip_gemini: bool = False,
        timings: dict[str, float] | None = None,
    ) -> AdvisorResponse:
        await self._save_context(user_id, {"topic": "event", "event_id": ev.event_id, "token": ev.prize_token, "last_intent": "join_guide"}, now_utc=now_utc)
        rem = await self._charge_and_record_trending(user_id=user_id, quota=quota, q_type=None, lang=lang, skip_charge=skip_charge, now_utc=now_utc)
        det = ev.detail_bn if lang == "bn" else ev.detail_en
        how_raw = str((det or {}).get("how_to_join") or (ev.detail_en or {}).get("how_to_join") or "")
        pairs_s = ", ".join(ev.pairs) if ev.pairs else ""
        if lang == "bn":
            fb = f"{ev.title_for(lang)}-এ অংশ নিতে অফিসিয়াল পেজে আগে Join Now চাপুন" + (f", তারপর যোগ্য পেয়ারে ({pairs_s}) ট্রেড করুন।" if pairs_s else "।") + (f" {how_raw[:180]}" if how_raw else "")
        else:
            fb = f"To join {ev.title_for(lang)}, click Join Now on the official Binance event page first" + (f", then trade eligible pairs ({pairs_s})." if pairs_s else ".") + (f" {how_raw[:180]}" if how_raw else "")
        pack = {
            "event_title": ev.title_for(lang),
            "how_to_join": how_raw[:300] or fb,
            "pairs": pairs_s or "See official link",
            "min_entry": f"${format_decimal(ev.min_entry_usd)}" if ev.min_entry_usd else "Not published",
            "alpha_points_req": ev.alpha_points_required,
            "require_usdt": False,
        }
        explained, _ = await self._stage_d_explain_with_validation(
            intent="join_guide", pack=pack, fallback_text=fb, raw_text=raw_text or "how to join",
            lang=lang, skip_gemini=skip_gemini, timings=timings,
        )
        return self._build_event_card_response(
            ev=ev, lang=lang, subtitle=ev.sector_label_bn if lang == "bn" else ev.sector_label_en,
            body_lines=[explained], remaining=rem, daily_limit=quota["daily_limit"], consumed=not skip_charge,
        )

    async def _answer_countdown_or_deadline(
        self,
        *,
        user_id: int,
        ev: AdvisorEventFact,
        lang: str,
        quota: dict[str, Any],
        skip_charge: bool,
        now_utc: datetime | None,
        raw_text: str = "",
        skip_gemini: bool = False,
        timings: dict[str, float] | None = None,
    ) -> AdvisorResponse:
        await self._save_context(user_id, {"topic": "event", "event_id": ev.event_id, "token": ev.prize_token, "last_intent": "claim_deadline"}, now_utc=now_utc)
        rem = await self._charge_and_record_trending(user_id=user_id, quota=quota, q_type=None, lang=lang, skip_charge=skip_charge, now_utc=now_utc)
        end_s = format_utc_dhaka(ev.end_at, lang) if ev.end_at else ("প্রকাশ করা হয়নি" if lang == "bn" else "Not published")
        tl_s = ev.time_left_bn if lang == "bn" else ev.time_left_en
        cd_s = format_utc_dhaka(ev.claim_deadline, lang) if ev.claim_deadline else None
        if lang == "bn":
            fb = f"{ev.title_for(lang)} শেষ হতে আর {tl_s} বাকি আছে ({end_s})।" + (f" ক্লেইম ডেডলাইন: {cd_s}।" if cd_s else "")
        else:
            fb = f"{ev.title_for(lang)} has {tl_s} remaining (ends {end_s})." + (f" Claim deadline: {cd_s}." if cd_s else "")
        pack = {
            "event_title": ev.title_for(lang),
            "time_left": tl_s,
            "ends_dhaka_utc": end_s,
            "claim_deadline": cd_s or "Not published",
            "require_usdt": False,
        }
        explained, _ = await self._stage_d_explain_with_validation(
            intent="claim_deadline", pack=pack, fallback_text=fb, raw_text=raw_text or "time left",
            lang=lang, skip_gemini=skip_gemini, timings=timings,
        )
        return self._build_event_card_response(
            ev=ev, lang=lang, subtitle=f"{tl_s} · {end_s}",
            body_lines=[explained], remaining=rem, daily_limit=quota["daily_limit"], consumed=not skip_charge,
        )

    async def _answer_compare(
        self,
        *,
        user_id: int,
        snap: AdvisorSnapshot,
        raw_text: str,
        lang: str,
        quota: dict[str, Any],
        skip_charge: bool,
        now_utc: datetime | None,
        skip_gemini: bool = False,
        timings: dict[str, float] | None = None,
    ) -> AdvisorResponse:
        ranked = rank_events(snap, mode="best", limit=4)
        if len(ranked) < 2:
            txt = "তুলনা করার জন্য অন্তত দুটো active event নেই।" if lang == "bn" else "Need at least two active events to compare."
            return AdvisorResponse(
                ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt),
                remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
            )
        ev_a, ev_b = ranked[0], ranked[1]
        cmp_res = compare_events(ev_a, ev_b, lang=lang)
        rem = await self._charge_and_record_trending(
            user_id=user_id, quota=quota, q_type="compare_top_events", lang=lang,
            skip_charge=skip_charge, now_utc=now_utc,
        )
        rows = [
            {"label": "1) " + cmp_res["a_name"], "value": f"{cmp_res['a_reward']} | {cmp_res['a_risk']}"},
            {"label": "2) " + cmp_res["b_name"], "value": f"{cmp_res['b_reward']} | {cmp_res['b_risk']}"},
        ]
        summary = cmp_res["verdict_bn"] if lang == "bn" else cmp_res["verdict_en"]
        pack = {"comparison": cmp_res, "require_usdt": "$" in f"{cmp_res['a_reward']} {cmp_res['b_reward']}"}
        explained, _ = await self._stage_d_explain_with_validation(
            intent="event_compare", pack=pack, fallback_text=summary, raw_text=raw_text,
            lang=lang, skip_gemini=skip_gemini, timings=timings,
        )
        return AdvisorResponse(
            ok=True, kind="answer", language=lang,
            title="Event তুলনা" if lang == "bn" else "Event Comparison",
            subtitle="Live Snapshot", badge="LIVE",
            body_text=explained, html_text=escape(explained),
            rows=rows, footnote="Source: Binance",
            remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
        )

    async def _answer_personal_plan(
        self,
        *,
        user_id: int,
        snap: AdvisorSnapshot,
        raw_text: str,
        lang: str,
        quota: dict[str, Any],
        skip_charge: bool,
        now_utc: datetime | None,
        entities: dict[str, Any] | None = None,
        skip_gemini: bool = False,
        timings: dict[str, float] | None = None,
    ) -> AdvisorResponse:
        prof = await self.db.get_advisor_profile(user_id) or {}
        budget = None
        if entities and entities.get("budget_usd"):
            try:
                budget = Decimal(str(entities["budget_usd"]))
            except (InvalidOperation, ValueError):
                budget = None
        if budget is None:
            bm = re.search(r"\$?\s*([\d,]+(?:\.\d+)?)", raw_text)
            if bm:
                try:
                    budget = Decimal(bm.group(1).replace(",", ""))
                except InvalidOperation:
                    budget = None
        if budget is None and prof.get("budget_usdt") is not None:
            budget = Decimal(str(prof["budget_usdt"]))
        alpha_pts = prof.get("alpha_points")
        stale_note = ""
        stated_at = prof.get("alpha_points_stated_at")
        if alpha_pts is not None and stated_at is not None:
            ref_dt = now_utc or datetime.now(timezone.utc)
            if stated_at.tzinfo is None:
                stated_at = stated_at.replace(tzinfo=timezone.utc)
            if (ref_dt - stated_at) > timedelta(days=30):
                alpha_pts = None
                stale_note = (
                    "\n⚠️ সংরক্ষিত Alpha Points ৩০ দিনের বেশি পুরোনো হওয়ায় হিসাব থেকে বাদ দেওয়া হয়েছে।"
                    if lang == "bn"
                    else "\n⚠️ Saved Alpha Points are older than 30 days and were excluded."
                )
        eff_prof = {**prof, "budget_usdt": budget, "alpha_points": alpha_pts}
        watches = await self.db.list_advisor_watches(user_id)
        my_events = await self.db.list_advisor_my_events(user_id)
        plan = build_personal_plan(
            snap, profile=eff_prof, watches=watches, my_events=my_events, lang=lang, now_utc=now_utc,
        )
        rem = await self._charge_and_record_trending(
            user_id=user_id, quota=quota, q_type="daily_brief_today", lang=lang,
            skip_charge=skip_charge, now_utc=now_utc,
        )
        steps = plan["steps_bn"] if lang == "bn" else plan["steps_en"]
        watch_out = plan["watch_out_bn"] if lang == "bn" else plan["watch_out_en"]
        rows = [{"label": f"Step {idx}", "value": st} for idx, st in enumerate(steps, 1)]
        full_sum = watch_out + stale_note
        pack = {"budget_usdt": str(budget) if budget else None, "steps": steps, "watch_out": watch_out, "stale_alpha_note": stale_note.strip(), "require_usdt": False}
        explained, _ = await self._stage_d_explain_with_validation(
            intent="personal_plan", pack=pack, fallback_text=full_sum, raw_text=raw_text,
            lang=lang, skip_gemini=skip_gemini, timings=timings,
        )
        if stale_note and ("৩০ দিনের বেশি" not in explained and "older than 30 days" not in explained):
            explained = explained + stale_note
        return AdvisorResponse(
            ok=True, kind="answer", language=lang,
            title="Personal Plan" if lang == "en" else "ব্যক্তিগত প্ল্যান",
            subtitle=f"Budget: ${format_decimal(budget)}" if budget else "All Active Events",
            badge="LIVE", body_text=explained, html_text=escape(explained),
            rows=rows, footnote="Source: Binance · Estimated, not guaranteed",
            remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
        )

    async def _answer_event_discovery(
        self,
        *,
        user_id: int,
        snap: AdvisorSnapshot,
        raw_text: str,
        low: str,
        lang: str,
        quota: dict[str, Any],
        ctx: dict[str, Any] | None,
        skip_charge: bool,
        now_utc: datetime | None,
        skip_gemini: bool = False,
        timings: dict[str, float] | None = None,
        entities: dict[str, Any] | None = None,
        intent: str = "event_list_status",
    ) -> AdvisorResponse:
        mode = "best"
        q_type: str | None = None
        ent = entities or {}
        cat_ent = str(ent.get("category") or "").strip().lower()
        etype_ent = str(ent.get("event_type") or "").strip().lower()
        is_count_query = bool(ent.get("is_count_query")) or bool(
            re.search(r"(?i)(?:কতগুলো|কয়টা|কয়টা|how\s*many|count|koyta)", low)
        )

        # Normalize explicit category / subcategory filter from text + Stage B entity
        req_cat = cat_ent or ""
        req_sub = etype_ent or ""
        if not req_cat and not req_sub:
            if re.search(r"(?i)\b(?:spot|tourn[a-z]*|tornament|internal)\b|স্পট|টুর্নামেন্ট|ইন্টারনাল", low):
                req_cat, req_sub = "internal", "spot_tournament"
            elif re.search(r"(?i)\b(?:alpha)\b|আলফা", low):
                req_cat = "alpha"
                if re.search(r"(?i)trading|comp|top\s*2000", low):
                    req_sub = "alpha_trading"
                elif re.search(r"(?i)points?|airdrop|box|পয়েন্ট|পয়েন্ট", low):
                    req_sub = "alpha_points"
            elif re.search(r"(?i)\b(?:defi|vault|nfxcf|rwa)\b|ডিফাই|ভল্ট", low):
                req_cat, req_sub = "web3", "defi"
            elif re.search(r"(?i)\b(?:booster)\b|বুস্টার", low):
                req_cat, req_sub = "web3", "booster"
            elif re.search(r"(?i)\b(?:pre[- ]?tge)\b|প্রি[- ]?টিজিই", low):
                req_cat, req_sub = "web3", "pre_tge"
            elif re.search(r"(?i)\b(?:web3|ওয়েব3|ওয়েব3)\b|ওয়েব৩|ওয়েব৩", low):
                req_cat = "web3"

        if req_cat == "internal" or req_sub == "spot_tournament":
            q_type = "best_event_now"
        elif req_cat == "alpha" or req_sub in ("alpha_points", "alpha_trading"):
            q_type = "alpha_threshold_now"
        elif intent == "event_risk" or "risk" in low or "safe" in low or "ঝুঁকি" in raw_text or "রিস্ক" in raw_text:
            mode = "low_risk"
            q_type = "defi_low_risk_now"
        elif "ending" in low or "soon" in low or "শেষ" in raw_text:
            mode = "ending_soon"

        # Bug 2 STRICT Category Filtering — NEVER fall back to another category when requested category has 0 running!
        filtered = list(snap.events)
        s_num = ent.get("season_number")
        if s_num is None:
            sm_d = re.search(r"(?:season|সিজন|সেশন)\s*(\d+)|\bs(\d+)\b", low)
            if sm_d:
                s_num = sm_d.group(1) or sm_d.group(2)
        if s_num is not None:
            s_str = str(s_num)
            s_only = [
                e for e in filtered
                if f"season {s_str}" in e.title_en.lower() or f"s{s_str}" in e.short_title_en.lower() or f"সিজন {s_str}" in e.title_bn.translate(_BN_TO_ASCII)
            ]
            if s_only:
                filtered = s_only

        _cat_names = {
            "internal": ("Binance Internal (Spot)", "Binance Internal (Spot)"),
            "alpha": ("Binance Alpha", "Binance Alpha"),
            "web3": ("Binance Web3", "Binance Web3"),
        }
        _sub_names = {
            "spot_tournament": ("Spot Trading Tournament", "Spot Trading Tournament"),
            "alpha_points": ("Alpha Points Events", "Alpha Points Events"),
            "alpha_trading": ("Alpha Trading Competition", "Alpha Trading Competition"),
            "defi": ("Web3 DeFi Event", "Web3 DeFi Event"),
            "booster": ("Web3 Booster Campaign", "Web3 Booster Campaign"),
            "pre_tge": ("Web3 Pre-TGE", "Web3 Pre-TGE"),
        }
        scope_label = None
        if req_sub in _sub_names:
            filtered = [e for e in filtered if e.event_type == req_sub]
            scope_label = _sub_names[req_sub][1 if lang == "bn" else 0]
        elif req_cat == "alpha":
            filtered = [e for e in filtered if e.event_type in ("alpha_points", "alpha_trading") or e.category_key == "alpha"]
            scope_label = _cat_names["alpha"][1 if lang == "bn" else 0]
        elif req_cat == "web3":
            filtered = [e for e in filtered if e.event_type in ("defi", "booster", "pre_tge") or e.category_key == "web3"]
            scope_label = _cat_names["web3"][1 if lang == "bn" else 0]
        elif req_cat == "internal":
            filtered = [e for e in filtered if e.event_type == "spot_tournament" or e.category_key == "internal"]
            scope_label = _cat_names["internal"][1 if lang == "bn" else 0]

        rem = await self._charge_and_record_trending(
            user_id=user_id, quota=quota, q_type=q_type, lang=lang,
            skip_charge=skip_charge, now_utc=now_utc,
        )
        if not filtered:
            if scope_label:
                txt = (
                    f"এই মুহূর্তে {scope_label} ক্যাটাগরিতে কোনো চলমান ইভেন্ট নেই (0টি)।"
                    if lang == "bn"
                    else f"There are currently 0 running events in {scope_label}."
                )
            else:
                txt = "এই মুহূর্তে কোনো চলমান ইভেন্ট পাওয়া যায়নি।" if lang == "bn" else "No running or upcoming events found right now."
            return AdvisorResponse(
                ok=True, kind="answer", language=lang,
                title=scope_label or "BME Advisor",
                badge="LIVE", body_text=txt, html_text=f"<b>{escape(scope_label or 'BME Advisor')}</b>\n{escape(txt)}",
                footnote="Source: Binance", remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
            )

        tmp_snap = AdvisorSnapshot(
            built_at=snap.built_at,
            snapshot_hash=snap.snapshot_hash,
            events=filtered,
            by_id={e.event_id: e for e in filtered},
            hidden_category_keys=snap.hidden_category_keys,
        )
        ranked = rank_events(tmp_snap, mode=mode, limit=len(filtered) if (is_count_query or req_cat in ("alpha", "web3")) else 3)
        top = ranked[0]
        await self._save_context(user_id, {"topic": "event", "event_id": top.event_id, "token": top.prize_token, "last_intent": intent}, now_utc=now_utc)

        # Bug 2 + Bug 4: Category count / multi-event list (Alpha, Web3, or "কতগুলো ইভেন্ট") lists count & ALL events with FULL titles
        if scope_label and (is_count_query or (req_cat in ("alpha", "web3") and not req_sub) or len(ranked) > 1 and is_count_query):
            cat_rows = [
                {
                    "label": e.title_for(lang),
                    "value": f"{e.reward_basis_text(lang)} · {format_utc_dhaka(e.end_at, lang) if e.end_at else ('প্রকাশ করা হয়নি' if lang == 'bn' else 'Not published')}",
                }
                for e in ranked
            ]
            names_line = "\n".join(f"• {e.title_for(lang)} ({e.reward_basis_text(lang)})" for e in ranked)
            if lang == "bn":
                fb_cat = f"এখন {scope_label} ক্যাটাগরিতে মোট {len(ranked)}টি চলমান ইভেন্ট আছে:\n{names_line}"
            else:
                fb_cat = f"There are currently {len(ranked)} running event(s) in {scope_label}:\n{names_line}"
            pack_cat = {
                "category": scope_label,
                "running count": len(ranked),
                "events": [ev.to_prompt_dict(lang) for ev in ranked],
                "require_usdt": False,
            }
            explained_cat, _ = await self._stage_d_explain_with_validation(
                intent="event_list_status", pack=pack_cat, fallback_text=fb_cat,
                raw_text=raw_text, lang=lang, skip_gemini=skip_gemini, timings=timings,
            )
            return AdvisorResponse(
                ok=True, kind="answer", language=lang,
                title=f"{scope_label} ({len(ranked)})",
                subtitle=scope_label, badge="LIVE",
                body_text=explained_cat, html_text=f"<b>{escape(scope_label)} ({len(ranked)})</b>\n{escape(explained_cat)}",
                rows=cat_rows, footnote="Source: Binance",
                remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
            )

        extra_rows = []
        if top.rank_1001_volume is not None and top.rank_1001_volume > 0:
            r1001_s = f"${int(top.rank_1001_volume.quantize(Decimal('1'))):,}"
            extra_rows.append({"label": "Rank 1,001-এর volume" if lang == "bn" else "Rank 1,001 volume", "value": r1001_s})
        if len(ranked) > 1:
            for alt in ranked[1:]:
                extra_rows.append({"label": "অন্য অপশন" if lang == "bn" else "Also active", "value": alt.title_for(lang)})

        end_dhaka = format_utc_dhaka(top.end_at, lang) if top.end_at else ("প্রকাশ করা হয়নি" if lang == "bn" else "Not published")
        ranked_s = f"অন্তত {top.ranked_count_lower_bound:,} জন ranked" if (top.ranked_count_lower_bound and lang == "bn") else (f"at least {top.ranked_count_lower_bound:,} ranked" if top.ranked_count_lower_bound else "")
        if lang == "bn":
            fb_explain = (
                f"এখন {top.title_for(lang)} চলছে (মোট পুল {top.prize_pool_text})। "
                f"শেষ হবে {end_dhaka}। "
                + (f"{ranked_s}, " if ranked_s else "")
                + f"প্রতি 1,000 volume-এ reward: {top.reward_basis_text(lang)} — {top.why_bn}।"
            )
        else:
            fb_explain = (
                f"{top.title_for(lang)} is live now with {top.prize_pool_text}. "
                f"It ends {end_dhaka}. "
                + (f"There are {ranked_s}, " if ranked_s else "")
                + f"reward rate is {top.reward_basis_text(lang)} — {top.why_en}."
            )

        prof = await self.db.get_advisor_profile(user_id) or {}
        pack = {
            "events": [ev.to_prompt_dict(lang) for ev in ranked[:3]],
            "primary event": top.to_prompt_dict(lang),
            "prize pool USD": format_decimal(top.prize_pool_usd) if top.prize_pool_usd is not None else None,
            "ends": end_dhaka,
            "price_unavailable": bool(top.token_price_unavailable),
            "alpha_cutoff_not_published": top.event_type == "alpha_trading",
            "require_usdt": bool(top.per_1000_usdt is not None or top.per_person_usdt is not None),
        }
        explained, _ = await self._stage_d_explain_with_validation(
            intent=intent,
            pack=pack,
            fallback_text=fb_explain,
            raw_text=raw_text,
            lang=lang,
            beginner=bool(prof.get("beginner_mode")),
            skip_gemini=skip_gemini,
            timings=timings,
        )
        # Bug 5: NEVER display Alpha/Spot token listing lines on Event Cards
        return self._build_event_card_response(
            ev=top, lang=lang,
            subtitle=(top.sector_label_bn if lang == "bn" else top.sector_label_en),
            body_lines=[explained], remaining=rem, daily_limit=quota["daily_limit"], consumed=not skip_charge,
            extra_rows=extra_rows,
        )

    async def _maybe_gemini_prose(
        self,
        *,
        raw_text: str,
        events: list[AdvisorEventFact],
        lang: str,
        beginner: bool = False,
    ) -> str | None:
        if self.gemini is None or not hasattr(self.gemini, "generate_advisor_json"):
            return None
        facts_payload = [ev.to_prompt_dict(lang) for ev in events[:3]]
        allowed_ids = {str(ev.event_id) for ev in events}
        allowed_nums = set(re.findall(r"\d+(?:[.,]\d+)?", json.dumps(facts_payload, ensure_ascii=False)))
        allowed_nums.update(re.findall(r"\d+(?:[.,]\d+)?", raw_text))
        sys_inst = (
            "You are BME Advisor inside Binance Events Bot. "
            "RULES: Answer strictly using ONLY the JSON DATA provided. "
            "NEVER invent numbers, dates, tokens, thresholds, or profit guarantees. "
            "Return JSON ONLY: {\"selected_event_id\": \"...\", \"explanation\": \"...\"} "
            f"Write explanation in {'Bengali' if lang == 'bn' else 'English'}"
            + (" in simple beginner-friendly words." if beginner else " concisely in 1-2 sentences.")
        )
        user_prompt = f"USER_QUESTION: {raw_text}\nDATA: {json.dumps(facts_payload, ensure_ascii=False)}"
        for _attempt in range(2):
            try:
                res = await asyncio.wait_for(
                    self.gemini.generate_advisor_json(
                        feature="advisor_answer",
                        system_instruction=sys_inst,
                        user_prompt=user_prompt,
                        max_output_tokens=300,
                        bypass_cache=True,
                    ),
                    timeout=4.0,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Advisor Gemini call degraded safely: %s: %s", type(exc).__name__, exc)
                return None
            if not isinstance(res, dict):
                return None
            if self._validate_gemini_payload(res, allowed_ids=allowed_ids, allowed_nums=allowed_nums):
                self._last_success_at = datetime.now(timezone.utc)
                return str(res.get("explanation") or "").strip() or None
            sys_inst += " STRICT FIX: Only copy numbers verbatim from DATA."
        return None
        return None

    def _validate_gemini_payload(
        self, payload: dict[str, Any], *, allowed_ids: set[str], allowed_nums: set[str]
    ) -> bool:
        sel_id = str(payload.get("selected_event_id") or "").strip()
        if sel_id and sel_id not in allowed_ids:
            return False
        exp = str(payload.get("explanation") or "").strip()
        if not exp:
            return False
        if _FORBIDDEN_PROMISE_RE.search(exp):
            return False
        # Verify every multi-digit/decimal number appearing in Gemini text exists in DATA
        for num in re.findall(r"\d+(?:[.,]\d+)?", exp):
            norm = num.replace(",", "")
            if num not in allowed_nums and norm not in {a.replace(",", "") for a in allowed_nums}:
                return False
        return True

    async def _handle_link_analysis(
        self,
        *,
        user_id: int,
        url: str,
        lang: str,
        quota: dict[str, Any],
        skip_charge: bool,
        now_utc: datetime | None,
    ) -> AdvisorResponse:
        if not is_official_binance_url(url):
            txt = (
                "⚠️ এটি অফিসিয়াল binance.com বা web3.binance.com লিংক নয় — নিরাপত্তার কারণে খোলা হয়নি।"
                if lang == "bn"
                else "⚠️ Not an official binance.com or web3.binance.com URL — blocked for safety."
            )
            return AdvisorResponse(
                ok=False, kind="refusal", language=lang, title="Link Blocked",
                body_text=txt, html_text=escape(txt),
                remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
            )
        parsed = urlparse(url)
        ev_row = await self.db.get_event_by_official_url(url)
        rem = await self._charge_and_record_trending(
            user_id=user_id, quota=quota, q_type=None, lang=lang,
            skip_charge=skip_charge, now_utc=now_utc,
        )
        if not ev_row:
            txt = (
                f"✅ অফিসিয়াল Binance লিংক ({parsed.netloc}), তবে এই ইভেন্টটি এখনো বটের প্রকাশিত তালিকায় নেই।"
                if lang == "bn"
                else f"✅ Official Binance URL ({parsed.netloc}), but this event is not published in BME's database yet."
            )
            return AdvisorResponse(
                ok=True, kind="answer", language=lang, title="Official Link Check",
                body_text=txt, html_text=escape(txt),
                remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
            )
        snap = await build_advisor_snapshot(db=self.db, market_data=self.market_data, price_service=self.price_service, now_utc=now_utc)
        fact = snap.by_id.get(str(ev_row["id"]))
        if fact:
            return self._build_event_card_response(
                ev=fact, lang=lang, subtitle="Verified in BME DB",
                body_lines=[fact.why_bn if lang == "bn" else fact.why_en],
                remaining=rem, daily_limit=quota["daily_limit"], consumed=not skip_charge,
            )
        txt = f"Event found in DB ({ev_row.get('status')})."
        return AdvisorResponse(
            ok=True, kind="answer", language=lang, title="Official Link Check",
            body_text=txt, html_text=escape(txt),
            remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
        )

    async def _maybe_handle_user_mutation(
        self,
        *,
        user_id: int,
        raw_text: str,
        low: str,
        lang: str,
        surface: str,
        quota: dict[str, Any],
        now_utc: datetime | None,
        ctx: dict[str, Any] | None,
        intent_hint: str | None = None,
        entities: dict[str, Any] | None = None,
    ) -> AdvisorResponse | None:
        ent = entities or {}
        # 1. Watch / Unwatch event
        if intent_hint == "watch_event" or re.search(r"(?i)(?:watch\s+this|watch\s+event|unwatch|ওয়াচ\s*কর|ওয়াচ\s*বন্ধ)", low):
            snap = await build_advisor_snapshot(db=self.db, market_data=self.market_data, price_service=self.price_service, now_utc=now_utc)
            ev = self._pick_target_event(snap, raw_text, ctx)
            if not ev:
                txt = "কোনো ইভেন্ট খুঁজে পাওয়া যায়নি।" if lang == "bn" else "No matching event found to watch."
                return AdvisorResponse(ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"])
            is_unwatch = bool(re.search(r"(?i)unwatch|বন্ধ|সরাও|বাদ", low))
            intent = "user_unwatch_event" if is_unwatch else "user_watch_event"
            t_disp = ev.title_for(lang)
            summary = (
                f"'{t_disp}'-এর Watch {'বন্ধ' if is_unwatch else 'চালু'} করা হবে। নিশ্চিত?"
                if lang == "bn"
                else f"{'Remove watch from' if is_unwatch else 'Watch'} '{t_disp}'?"
            )
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent=intent, summary_text=summary,
                parameters={"event_id": ev.event_id, "reward_usdt": str(ev.per_1000_usdt or ev.per_person_usdt or "")},
                lang=lang, quota=quota, now_utc=now_utc,
            )

        # 2. My Events join / leave
        if intent_hint == "join_my_event" or re.search(r"(?i)(?:mark\s*joined|add\s*to\s*my\s*events|remove\s*from\s*my\s*events|join\s*করেছি|ক্লেইম\s*রিমাইন্ডার)", low):
            snap = await build_advisor_snapshot(db=self.db, market_data=self.market_data, price_service=self.price_service, now_utc=now_utc)
            ev = self._pick_target_event(snap, raw_text, ctx)
            if not ev:
                txt = "কোনো ইভেন্ট খুঁজে পাওয়া যায়নি।" if lang == "bn" else "No matching event found."
                return AdvisorResponse(ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"])
            is_rem = bool(re.search(r"(?i)remove|delete|সরাও|বাদ", low))
            intent = "user_remove_my_event" if is_rem else "user_add_my_event"
            t_disp = ev.title_for(lang)
            summary = (
                f"'{t_disp}'-কে My Events থেকে {'সরিয়ে নেওয়া' if is_rem else 'যোগ করা'} হবে। নিশ্চিত?"
                if lang == "bn"
                else f"{'Remove' if is_rem else 'Add'} '{t_disp}' {'from' if is_rem else 'to'} My Events (claim reminders)?"
            )
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent=intent, summary_text=summary,
                parameters={"event_id": ev.event_id}, lang=lang, quota=quota, now_utc=now_utc,
            )

        # 2b. Alert delete / toggle / edit & Alpha Claim Alert toggle
        if intent_hint == "toggle_alpha_claim_alert":
            sv = str(ent.get("setting_value") or "").lower()
            en_flag = (sv not in ("off", "false", "0")) if sv else (not bool(re.search(r"(?i)\b(?:off|stop|disable)\b|বন্ধ|অফ|bandho", low)))
            summary = (
                f"Alpha Claim Alert {'চালু' if en_flag else 'বন্ধ'} করা হবে। নিশ্চিত?"
                if lang == "bn"
                else f"Turn Alpha Claim Alert {'ON' if en_flag else 'OFF'}?"
            )
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent="user_toggle_alpha_claim_alert",
                summary_text=summary, parameters={"enabled": en_flag},
                lang=lang, quota=quota, now_utc=now_utc,
            )

        if intent_hint in ("delete_all_alerts", "delete_alert", "toggle_alert", "edit_alert"):
            alerts = await self.db.list_price_alerts(user_id=user_id)
            if not alerts:
                txt = (
                    "আপনার কোনো active বা saved price alert নেই — পরিবর্তন করার কিছু নেই।"
                    if lang == "bn"
                    else "You currently have no saved price alerts."
                )
                return AdvisorResponse(
                    ok=True, kind="answer", language=lang,
                    title="Price Alerts" if lang == "en" else "আপনার Alert লিস্ট",
                    body_text=txt, html_text=escape(txt),
                    remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
                )

            def _fmt_alert(a: dict[str, Any]) -> str:
                s = str(a.get("symbol") or a.get("token_id") or "?").upper()
                d = str(a.get("direction") or "above")
                p = format_decimal(a.get("target_price"))
                st = "ON" if a.get("enabled", True) else "OFF"
                return f"• Price Alert: {s} {d} ${p} ({st})"

            if intent_hint == "delete_all_alerts":
                items = [_fmt_alert(a) for a in alerts]
                list_preview = "\n".join(items[:10])
                extra_more = (f"\n... (+{len(items) - 10} more)" if len(items) > 10 else "")
                summary = (
                    f"আপনার {len(alerts)}টি alert delete করা হবে:\n{list_preview}{extra_more}\nনিশ্চিত?"
                    if lang == "bn"
                    else f"Delete all {len(alerts)} alert(s)?\n{list_preview}{extra_more}"
                )
                return await self._build_confirmation(
                    user_id=user_id, surface=surface, intent="user_delete_all_alerts",
                    summary_text=summary,
                    parameters={"alert_ids": [str(a["id"]) for a in alerts], "count": len(alerts), "summary_items": items},
                    lang=lang, quota=quota, now_utc=now_utc,
                )

            sym = str(ent.get("token") or "").upper() or None
            if not sym:
                for a in alerts:
                    s_cand = str(a.get("symbol") or "").upper()
                    if s_cand and re.search(rf"\b{re.escape(s_cand)}\b", raw_text, re.IGNORECASE):
                        sym = s_cand
                        break
            matched = [a for a in alerts if str(a.get("symbol") or a.get("token_id") or "").upper() == sym] if sym else alerts

            if intent_hint == "delete_alert":
                if len(matched) == 1:
                    target_a = matched[0]
                    lbl = _fmt_alert(target_a).lstrip("• ")
                    summary = (
                        f"এই alert-টি delete করা হবে: {lbl}। নিশ্চিত?"
                        if lang == "bn"
                        else f"Delete this alert: {lbl}?"
                    )
                    return await self._build_confirmation(
                        user_id=user_id, surface=surface, intent="user_delete_alert",
                        summary_text=summary, parameters={"alert_id": str(target_a["id"]), "label": lbl},
                        lang=lang, quota=quota, now_utc=now_utc,
                    )
                if not matched:
                    txt = (f"{sym}-এর কোনো alert খুঁজে পাওয়া যায়নি।" if lang == "bn" else f"No {sym} alert found.") if sym else ("কোনো মিল পাওয়া যায়নি।" if lang == "bn" else "No matching alert found.")
                    return AdvisorResponse(ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False)
                opts = [
                    {
                        "label": _fmt_alert(a).lstrip("• "),
                        "primary": idx == 0,
                        "action_type": "re_ask",
                        "prompt": f"Delete {str(a.get('symbol') or '').upper()} alert ${format_decimal(a.get('target_price'))}",
                    }
                    for idx, a in enumerate(matched[:4])
                ]
                prompt = "কোন alert-টি delete করবেন?" if lang == "bn" else "Which alert would you like to delete?"
                return await self._build_clarification(
                    user_id=user_id, surface=surface, intent="alert_delete_clarify",
                    prompt_text=prompt, options=opts, lang=lang, quota=quota, now_utc=now_utc,
                )

            if intent_hint == "toggle_alert":
                sv = str(ent.get("setting_value") or "").lower()
                en_flag = (sv not in ("off", "false", "0")) if sv else (not bool(re.search(r"(?i)\b(?:off|pause|stop|disable)\b|বন্ধ|অফ|bandho", low)))
                targets = matched if sym and matched else alerts
                lbl_list = ", ".join(_fmt_alert(a).lstrip("• ") for a in targets[:4])
                summary = (
                    f"{len(targets)}টি alert {'চালু (ON)' if en_flag else 'বন্ধ (OFF)'} করা হবে ({lbl_list})। নিশ্চিত?"
                    if lang == "bn"
                    else f"Turn {len(targets)} alert(s) {'ON' if en_flag else 'OFF'} ({lbl_list})?"
                )
                return await self._build_confirmation(
                    user_id=user_id, surface=surface, intent="user_toggle_alert",
                    summary_text=summary,
                    parameters={"alert_ids": [str(a["id"]) for a in targets], "enabled": en_flag},
                    lang=lang, quota=quota, now_utc=now_utc,
                )

            if intent_hint == "edit_alert":
                new_price: Decimal | None = None
                if ent.get("target_price_usd"):
                    try:
                        new_price = Decimal(str(ent["target_price_usd"]))
                    except (InvalidOperation, ValueError):
                        new_price = None
                if new_price is None:
                    pm = re.findall(r"\$?\s*([\d,]+(?:\.\d+)?)", raw_text)
                    if pm:
                        try:
                            new_price = Decimal(pm[-1].replace(",", ""))
                        except InvalidOperation:
                            new_price = None
                if new_price is None or new_price <= 0:
                    txt = "নতুন target price লিখুন (যেমন: BNB alert $980 করো)।" if lang == "bn" else "Please specify the new target price (e.g. 'Change BNB alert to $980')."
                    return AdvisorResponse(ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False)
                if len(matched) == 1:
                    target_a = matched[0]
                    s_disp = str(target_a.get("symbol") or sym or "").upper()
                    old_p = format_decimal(target_a.get("target_price"))
                    summary = (
                        f"{s_disp} alert ${old_p} থেকে ${format_decimal(new_price)}-এ আপডেট করা হবে। নিশ্চিত?"
                        if lang == "bn"
                        else f"Update {s_disp} alert target from ${old_p} to ${format_decimal(new_price)}?"
                    )
                    return await self._build_confirmation(
                        user_id=user_id, surface=surface, intent="user_edit_alert",
                        summary_text=summary,
                        parameters={"alert_id": str(target_a["id"]), "symbol": s_disp, "target_price": str(new_price), "before": old_p},
                        lang=lang, quota=quota, now_utc=now_utc,
                    )
                txt = (f"আপনার একাধিক alert রয়েছে — অনুগ্রহ করে কোন token-এর alert পরিবর্তন করবেন তা লিখুন।" if lang == "bn" else "Multiple alerts matched — please specify which token alert to edit.")
                return AdvisorResponse(ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False)

        # 3. Price alert creation / clarification ("BNB alert লাগবে" vs "BNB price alert $950-এর উপরে")
        if intent_hint == "set_price_alert" or re.search(r"(?i)(?:alert|এলার্ট|অ্যালার্ট)", low):
            sym = str(ent.get("token") or "").upper() or None
            if not sym:
                tok_m = re.search(r"\b([A-Za-z]{2,10})\b", raw_text)
                _alert_stop = {"ALERT", "PRICE", "SET", "WHALE", "SPIKE", "OFF", "KORO", "TURN", "ON", "AMAR", "KI", "KORA", "ACHE", "DEKHAO", "MY", "LAGBE", "BHAI", "EKTA", "ER", "TE"}
                sym = tok_m.group(1).upper() if tok_m and tok_m.group(1).upper() not in _alert_stop else None
            price_val: Decimal | None = None
            if ent.get("target_price_usd"):
                try:
                    price_val = Decimal(str(ent["target_price_usd"]))
                except (InvalidOperation, ValueError):
                    price_val = None
            if price_val is None:
                price_m = re.search(r"(?:\$|above|below|উপরে|নিচে)\s*([\d,]+(?:\.\d+)?)", raw_text)
                if price_m:
                    try:
                        price_val = Decimal(price_m.group(1).replace(",", ""))
                    except InvalidOperation:
                        price_val = None
            if not sym:
                sym = "BNB"
            if sym and price_val is None:
                # Section 14/15.17 exact clarification pattern!
                opts = [
                    {
                        "label": f"{sym}-এর price alert set করবো" if lang == "bn" else f"Set price alert for {sym}",
                        "primary": True,
                        "action_type": "re_ask",
                        "prompt": f"Set {sym} price alert above $1000" if lang == "en" else f"{sym} price alert set করো $1000-এর উপরে",
                    },
                    {
                        "label": f"{sym}-এর দাম জানতে চাই" if lang == "bn" else f"Check {sym} price",
                        "primary": False,
                        "action_type": "re_ask",
                        "prompt": f"What is {sym} price?" if lang == "en" else f"{sym} দাম কত?",
                    },
                ]
                prompt = "আপনি কি এটা চাচ্ছেন?" if lang == "bn" else "Did you mean one of these?"
                return await self._build_clarification(
                    user_id=user_id, surface=surface, intent="alert_clarify",
                    prompt_text=prompt, options=opts, lang=lang, quota=quota, now_utc=now_utc,
                )
            if sym and price_val is not None:
                direction = "below" if re.search(r"(?i)below|under|নিচে|কম", low) else "above"
                dir_bn = "নিচে" if direction == "below" else "উপরে"
                summary = (
                    f"{sym} price alert set করা হবে। দাম ${format_decimal(price_val)}-এর {dir_bn} গেলে notification যাবে। Sure?"
                    if lang == "bn"
                    else f"Set {sym} price alert when price goes {direction} ${format_decimal(price_val)}. Confirm?"
                )
                return await self._build_confirmation(
                    user_id=user_id, surface=surface, intent="user_set_price_alert",
                    summary_text=summary,
                    parameters={"symbol": sym, "direction": direction, "target_price": str(price_val)},
                    lang=lang, quota=quota, now_utc=now_utc,
                )

        # 4. Daily Brief opt-in/out & Beginner mode & Language switch
        if intent_hint == "toggle_daily_brief" or re.search(r"(?i)(?:daily\s*brief.*(?:on|off|enable|disable)|ডেইলি\s*ব্রিফ\s*(?:চালু|বন্ধ))", low):
            en_flag = (str(ent.get("setting_value") or "").lower() not in ("off", "false", "0")) if intent_hint == "toggle_daily_brief" and ent.get("setting_value") else (not bool(re.search(r"(?i)\boff\b|disable|বন্ধ", low)))
            summary = (
                f"Daily Brief (সকাল ৯টা) {'চালু' if en_flag else 'বন্ধ'} করা হবে। নিশ্চিত?"
                if lang == "bn"
                else f"Turn Daily Brief {'ON' if en_flag else 'OFF'}?"
            )
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent="user_toggle_daily_brief",
                summary_text=summary, parameters={"enabled": en_flag},
                lang=lang, quota=quota, now_utc=now_utc,
            )

        if intent_hint == "toggle_beginner_mode" or re.search(r"(?i)(?:beginner\s*mode.*(?:on|off)|বিগিনার\s*মোড\s*(?:চালু|বন্ধ))", low):
            en_flag = (str(ent.get("setting_value") or "").lower() not in ("off", "false", "0")) if intent_hint == "toggle_beginner_mode" and ent.get("setting_value") else (not bool(re.search(r"(?i)\boff\b|disable|বন্ধ", low)))
            summary = f"Beginner mode -> {'ON' if en_flag else 'OFF'}?"
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent="user_toggle_beginner",
                summary_text=summary, parameters={"enabled": en_flag},
                lang=lang, quota=quota, now_utc=now_utc,
            )

        if intent_hint == "change_language" or re.search(r"(?i)(?:change\s*language|switch\s*to\s*(?:bengali|bangla|english)|ভাষা\s*বদলা|ইংরেজি\s*করো|বাংলা\s*করো)", low):
            sv = str(ent.get("setting_value") or "").lower()
            target_l = "en" if ("en" in sv or re.search(r"(?i)english|ইংরেজি", low)) else "bn"
            summary = f"ভাষা পরিবর্তন করে {target_l.upper()} করা হবে। নিশ্চিত?" if lang == "bn" else f"Switch language to {target_l.upper()}?"
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent="user_change_language",
                summary_text=summary, parameters={"language": target_l},
                lang=lang, quota=quota, now_utc=now_utc,
            )

        # 5. Category notifications toggle
        if intent_hint == "toggle_notifications" or re.search(r"(?i)(?:notification|notif|নোটিফিকেশন).*(?:on|off|stop|start|চালু|বন্ধ|bandho|koro)", low):
            en_flag = (str(ent.get("setting_value") or "").lower() not in ("off", "false", "0")) if intent_hint == "toggle_notifications" and ent.get("setting_value") else (not bool(re.search(r"(?i)\boff\b|stop|disable|বন্ধ|bandho", low)))
            cat_key = "all"
            if "spot" in low or "internal" in low or "স্পট" in raw_text:
                cat_key = "binance_internal"
            elif "defi" in low or "web3" in low or "booster" in low or "ডিফাই" in raw_text:
                cat_key = "binance_web3"
            elif "alpha" in low or "আলফা" in raw_text:
                cat_key = "binance_alpha"
            summary = (
                f"Notification ({cat_key}) {'চালু' if en_flag else 'বন্ধ'} করা হবে। নিশ্চিত?"
                if lang == "bn"
                else f"Turn {cat_key} notifications {'ON' if en_flag else 'OFF'}?"
            )
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent="user_toggle_notifications",
                summary_text=summary, parameters={"category_key": cat_key, "enabled": en_flag},
                lang=lang, quota=quota, now_utc=now_utc,
            )

        # 6. Clear / save user profile (budget / alpha points)
        if intent_hint == "clear_profile" or re.search(r"(?i)(?:clear\s+(?:my\s+)?profile|delete\s+saved\s+(?:budget|points)|প্রোফাইল\s*মুছ)", low):
            summary = "আপনার সেভ করা budget ও Alpha Points মুছে ফেলা হবে। নিশ্চিত?" if lang == "bn" else "Clear your saved Advisor budget and Alpha Points?"
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent="user_clear_profile",
                summary_text=summary, parameters={}, lang=lang, quota=quota, now_utc=now_utc,
            )

        prof_m = re.search(r"(?i)(?:save|set)\s+(?:my\s+)?(?:budget\s+\$?([\d,]+)|alpha\s*points?\s+(\d+))", low)
        if prof_m:
            b_s, ap_s = prof_m.group(1), prof_m.group(2)
            params_p: dict[str, Any] = {}
            if b_s:
                params_p["budget_usdt"] = b_s.replace(",", "")
                summary = f"Save budget ${b_s} to your Advisor profile?"
            else:
                params_p["alpha_points"] = int(ap_s)
                summary = f"Save {ap_s} Alpha Points to your Advisor profile?"
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent="user_save_profile",
                summary_text=summary, parameters=params_p, lang=lang, quota=quota, now_utc=now_utc,
            )

        return None

    async def _maybe_handle_admin_or_owner(
        self,
        *,
        user_id: int,
        raw_text: str,
        low: str,
        lang: str,
        role: str,
        surface: str,
        quota: dict[str, Any],
        now_utc: datetime | None,
        skip_charge: bool,
        intent_hint: str | None = None,
        entities: dict[str, Any] | None = None,
    ) -> AdvisorResponse | None:
        # Owner-only actions
        owner_match = re.search(r"(?i)(?:appoint\s+admin|add\s+admin|remove\s+admin)", low)
        if owner_match:
            if role != "owner":
                txt = "শুধু Owner এই কাজটি করতে পারবেন।" if lang == "bn" else "Only the owner can do that."
                return AdvisorResponse(ok=False, kind="refusal", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"])
            uid_m = re.search(r"\b(\d{5,15})\b", raw_text)
            if not uid_m:
                txt = "টার্গেট ইউজারের numeric User ID দিন।" if lang == "bn" else "Please include the target numeric Telegram User ID."
                return AdvisorResponse(ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"])
            target_uid = int(uid_m.group(1))
            is_rm = "remove" in low
            intent = "owner_remove_admin" if is_rm else "owner_add_admin"
            summary = f"{'Remove' if is_rm else 'Appoint'} admin user {target_uid}?"
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent=intent, summary_text=summary,
                parameters={"target_user_id": target_uid}, lang=lang, quota=quota, now_utc=now_utc,
            )

        # Admin / Owner read-only stats
        if re.search(r"(?i)(?:advisor\s+stats|gemini\s+slots?|key\s+health|key\s+status)", low):
            if role not in ("admin", "owner"):
                txt = "শুধু Admin বা Owner এটি দেখতে পারবেন।" if lang == "bn" else "Only admins can view this."
                return AdvisorResponse(ok=False, kind="refusal", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"])
            st = await self.db.get_advisor_stats_for_date(dhaka_today(now_utc))
            gem = self.gemini.status_summary() if self.gemini and hasattr(self.gemini, "status_summary") else {}
            rows = [
                {"label": "Questions today", "value": str(st.get("total_questions", 0))},
                {"label": "Active watches", "value": str(st.get("active_watches", 0))},
                {"label": "Gemini keys", "value": str(gem.get("keys_configured", 0))},
                {"label": "Rotations today", "value": str(gem.get("rotations_today", 0))},
            ]
            return AdvisorResponse(
                ok=True, kind="answer", language=lang, title="Advisor & Gemini Stats",
                badge="LIVE", body_text="Admin system status summary.", html_text="Admin system status summary.",
                rows=rows, remaining=quota["remaining"], daily_limit=quota["daily_limit"],
            )

        # Admin limits change
        lim_m = re.search(r"(?i)(?:set|change)\s+(free|premium)\s+(?:(?:advisor|daily)\s+)?limit\s+(?:to\s+)?(\d+)", low)
        if lim_m:
            if role not in ("admin", "owner"):
                txt = "শুধু Admin বা Owner এটি করতে পারবেন।" if lang == "bn" else "Only admins can do that."
                return AdvisorResponse(ok=False, kind="refusal", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"])
            tier = lim_m.group(1).lower()
            val = max(0, min(1000, int(lim_m.group(2))))
            old_v = quota["free_daily_limit"] if tier == "free" else quota["premium_daily_limit"]
            summary = f"Change {tier} daily Advisor limit: {old_v} -> {val}?"
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent="admin_set_limit", summary_text=summary,
                parameters={"tier": tier, "value": val, "old_value": old_v}, lang=lang, quota=quota, now_utc=now_utc,
            )

        # Admin enable / disable advisor
        en_m = re.search(r"(?i)(enable|disable|pause|resume)\s+(?:bme\s+)?advisor", low)
        if en_m:
            if role not in ("admin", "owner"):
                txt = "শুধু Admin বা Owner এটি করতে পারবেন।" if lang == "bn" else "Only admins can do that."
                return AdvisorResponse(ok=False, kind="refusal", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"])
            new_flag = en_m.group(1).lower() in ("enable", "resume")
            summary = f"Set BME Advisor enabled: {quota['advisor_enabled']} -> {new_flag}?"
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent="admin_toggle_advisor", summary_text=summary,
                parameters={"enabled": new_flag}, lang=lang, quota=quota, now_utc=now_utc,
            )

        # Admin pin / hide trending question
        pin_m = re.search(r"(?i)\b(pin|unpin|hide|unhide)\s+(?:trending|recommended)\s+([a-z0-9_]+)", low)
        if pin_m:
            if role not in ("admin", "owner"):
                txt = "শুধু Admin বা Owner এটি করতে পারবেন।" if lang == "bn" else "Only admins can do that."
                return AdvisorResponse(ok=False, kind="refusal", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"])
            act_k = pin_m.group(1).lower()
            qt = pin_m.group(2).strip()
            summary = f"Set trending '{qt}' {act_k}?"
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent="admin_pin_trending", summary_text=summary,
                parameters={"question_type": qt, "mode": act_k}, lang=lang, quota=quota, now_utc=now_utc,
            )

        return None

    async def _execute_confirmed_action(
        self,
        *,
        user_id: int,
        role: str,
        intent: str,
        params: dict[str, Any],
        lang: str,
        surface: str,
        quota: dict[str, Any],
        now_utc: datetime | None,
    ) -> AdvisorResponse:
        # Strict wallet guard on execution as well
        if "wallet" in intent.lower():
            return self._refusal_response("wallet", lang, quota)

        if intent == "user_watch_event":
            eid = str(params["event_id"])
            existing = await self.db.list_advisor_watches(user_id)
            if len(existing) >= MAX_WATCHES_PER_USER and not any(str(w.get("event_id")) == eid for w in existing):
                txt = f"সর্বোচ্চ {MAX_WATCHES_PER_USER}টি event watch করা যায়।" if lang == "bn" else f"Maximum {MAX_WATCHES_PER_USER} watched events reached."
                return AdvisorResponse(ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"])
            rew = Decimal(params["reward_usdt"]) if params.get("reward_usdt") else None
            await self.db.add_advisor_watch(user_id, eid, created_reward_usdt=rew)
            msg = "✅ Event watch চালু হয়েছে।" if lang == "bn" else "✅ Event watch enabled."
        elif intent == "user_unwatch_event":
            await self.db.remove_advisor_watch(user_id, str(params["event_id"]))
            msg = "✅ Watch বন্ধ করা হয়েছে।" if lang == "bn" else "✅ Watch removed."
        elif intent == "user_add_my_event":
            await self.db.add_advisor_my_event(user_id, str(params["event_id"]))
            msg = "✅ My Events-এ যোগ হয়েছে (claim-এর আগে রিমাইন্ডার পাবেন)।" if lang == "bn" else "✅ Added to My Events for claim reminders."
        elif intent == "user_remove_my_event":
            await self.db.remove_advisor_my_event(user_id, str(params["event_id"]))
            msg = "✅ My Events থেকে সরানো হয়েছে।" if lang == "bn" else "✅ Removed from My Events."
        elif intent == "user_set_price_alert":
            sym = str(params["symbol"]).upper()
            direction = str(params["direction"])
            target = Decimal(str(params["target_price"]))
            tok_payload: dict[str, Any] = {"token_id": sym, "symbol": sym}
            if self.market_data is not None:
                try:
                    sr = await self.market_data.search_tokens_unified(sym, feature="alerts_price", limit=1)
                    if sr.matches:
                        m = sr.matches[0]
                        tok_payload.update({
                            "token_id": str(m.get("id") or m.get("registry_id") or sym),
                            "registry_id": m.get("registry_id") or m.get("id"),
                            "coingecko_id": m.get("coingecko_id"),
                            "contract_address": m.get("contract_address"),
                            "chain_id": m.get("chain_id"),
                            "alpha_id": m.get("alpha_id"),
                            "spot_base": m.get("spot_base"),
                        })
                except Exception:  # noqa: BLE001
                    pass
            await self.db.upsert_user_alert_settings(user_id, price_alert_enabled=True, initialized=True)
            await self.db.create_price_alert(
                user_id=user_id,
                direction=direction,
                target_price=target,
                **tok_payload,
            )
            if self.cache is not None and hasattr(self.cache, "invalidate_user_alerts"):
                self.cache.invalidate_user_alerts(user_id)
            msg = f"✅ {sym} price alert set (${format_decimal(target)}, {direction})."
        elif intent == "user_delete_all_alerts":
            ids = list(params.get("alert_ids") or [])
            deleted = 0
            for aid in ids:
                if await self.db.delete_price_alert(str(aid), user_id=user_id):
                    deleted += 1
            if self.cache is not None and hasattr(self.cache, "invalidate_user_alerts"):
                self.cache.invalidate_user_alerts(user_id)
            msg = (
                f"✅ আপনার {deleted}টি alert delete হয়েছে।"
                if lang == "bn"
                else f"✅ Deleted {deleted} alert(s)."
            )
        elif intent == "user_delete_alert":
            aid = str(params.get("alert_id") or "")
            ok_del = await self.db.delete_price_alert(aid, user_id=user_id) if aid else False
            if self.cache is not None and hasattr(self.cache, "invalidate_user_alerts"):
                self.cache.invalidate_user_alerts(user_id)
            msg = (
                f"✅ Alert delete হয়েছে।" if ok_del else "⚠️ Alert পাওয়া যায়নি।"
                if lang == "bn"
                else ("✅ Alert deleted." if ok_del else "⚠️ Alert not found.")
            )
        elif intent == "user_toggle_alert":
            ids = [str(x) for x in (params.get("alert_ids") or [])]
            en_v = bool(params.get("enabled"))
            updated = 0
            owned = {str(a["id"]) for a in await self.db.list_price_alerts(user_id=user_id)}
            for aid in ids:
                if aid in owned:
                    res_u = await self.db.update_price_alert(aid, enabled=en_v)
                    if res_u is not None:
                        updated += 1
            if self.cache is not None and hasattr(self.cache, "invalidate_user_alerts"):
                self.cache.invalidate_user_alerts(user_id)
            msg = (
                f"✅ {updated}টি alert {'চালু (ON)' if en_v else 'বন্ধ (OFF)'} করা হয়েছে।"
                if lang == "bn"
                else f"✅ Updated {updated} alert(s) to {'ON' if en_v else 'OFF'}."
            )
        elif intent == "user_edit_alert":
            aid = str(params.get("alert_id") or "")
            new_p = Decimal(str(params["target_price"]))
            owned_row = await self.db.get_price_alert(aid) if aid else None
            if owned_row and int(owned_row.get("user_id", -1)) == int(user_id):
                await self.db.update_price_alert(aid, target_price=new_p)
                if self.cache is not None and hasattr(self.cache, "invalidate_user_alerts"):
                    self.cache.invalidate_user_alerts(user_id)
                s_disp = str(params.get("symbol") or owned_row.get("symbol") or "").upper()
                msg = (
                    f"✅ {s_disp} alert নতুন target ${format_decimal(new_p)}-এ সেট হয়েছে।"
                    if lang == "bn"
                    else f"✅ Updated {s_disp} alert target to ${format_decimal(new_p)}."
                )
            else:
                msg = "⚠️ Alert পাওয়া যায়নি।" if lang == "bn" else "⚠️ Alert not found."
        elif intent == "user_toggle_alpha_claim_alert":
            en_v = bool(params.get("enabled"))
            await self.db.set_user_alpha_claim_subscription(user_id, en_v)
            if self.cache is not None and hasattr(self.cache, "invalidate_user"):
                self.cache.invalidate_user(user_id)
            msg = (
                f"✅ Alpha Claim Alert {'চালু (ON)' if en_v else 'বন্ধ (OFF)'} হয়েছে।"
                if lang == "bn"
                else f"✅ Alpha Claim Alert turned {'ON' if en_v else 'OFF'}."
            )
        elif intent == "user_toggle_daily_brief":
            await self.db.upsert_advisor_profile(user_id, daily_brief_opt_in=bool(params.get("enabled")))
            msg = "✅ Daily Brief সেটিংস আপডেট হয়েছে।" if lang == "bn" else "✅ Daily Brief setting updated."
        elif intent == "user_toggle_beginner":
            await self.db.upsert_advisor_profile(user_id, beginner_mode=bool(params.get("enabled")))
            msg = "✅ Beginner mode আপডেট হয়েছে।" if lang == "bn" else "✅ Beginner mode updated."
        elif intent == "user_save_profile":
            kw: dict[str, Any] = {}
            if "budget_usdt" in params:
                kw["budget_usdt"] = Decimal(str(params["budget_usdt"]))
            if "alpha_points" in params:
                kw["alpha_points"] = int(params["alpha_points"])
                kw["alpha_points_stated_at"] = now_utc or datetime.now(timezone.utc)
            await self.db.upsert_advisor_profile(user_id, **kw)
            msg = "✅ Advisor প্রোফাইল সেভ হয়েছে।" if lang == "bn" else "✅ Advisor profile saved."
        elif intent == "user_clear_profile":
            await self.db.delete_advisor_profile_figures(user_id)
            msg = "✅ সেভ করা budget ও Alpha Points মুছে ফেলা হয়েছে।" if lang == "bn" else "✅ Saved Advisor budget & Alpha Points cleared."
        elif intent == "user_change_language":
            new_l = "bn" if str(params.get("language")) == "bn" else "en"
            await self.db.set_user_language(user_id, new_l)
            lang = new_l
            msg = "✅ ভাষা বাংলায় সেট করা হয়েছে।" if lang == "bn" else "✅ Language updated to English."
        elif intent == "user_toggle_notifications":
            cat_k = str(params.get("category_key") or "all")
            en_v = bool(params.get("enabled"))
            if cat_k == "all":
                await self.db.set_user_notifications(user_id, en_v)
            else:
                await self.db.set_user_category_subscription(user_id, cat_k, en_v)
            msg = f"✅ Notifications ({cat_k}) -> {'ON' if en_v else 'OFF'}."
        elif intent == "admin_set_limit":
            if role not in ("admin", "owner"):
                return self._refusal_response("security", lang, quota)
            tier = params["tier"]
            val = int(params["value"])
            if tier == "free":
                await self.db.update_advisor_settings(free_daily_limit=val, updated_by=user_id)
            else:
                await self.db.update_advisor_settings(premium_daily_limit=val, updated_by=user_id)
            msg = f"✅ Updated {tier} daily limit to {val}."
        elif intent == "admin_toggle_advisor":
            if role not in ("admin", "owner"):
                return self._refusal_response("security", lang, quota)
            en_v = bool(params["enabled"])
            await self.db.update_advisor_settings(advisor_enabled=en_v, updated_by=user_id)
            msg = f"✅ Advisor enabled = {en_v}."
        elif intent == "admin_pin_trending":
            if role not in ("admin", "owner"):
                return self._refusal_response("security", lang, quota)
            qt = str(params["question_type"])
            mode = str(params["mode"])
            if mode in ("pin", "unpin"):
                await self.db.set_advisor_recommended_pin(qt, pinned=(mode == "pin"), updated_by=user_id)
            else:
                await self.db.set_advisor_recommended_pin(qt, hidden=(mode == "hide"), updated_by=user_id)
            msg = f"✅ Trending '{qt}' updated ({mode})."
        elif intent == "owner_add_admin":
            if role != "owner":
                return self._refusal_response("security", lang, quota)
            tid = int(params["target_user_id"])
            await self.db.add_admin(user_id, tid, None)
            msg = f"✅ Appointed admin {tid}."
        elif intent == "owner_remove_admin":
            if role != "owner":
                return self._refusal_response("security", lang, quota)
            tid = int(params["target_user_id"])
            await self.db.remove_admin(user_id, tid)
            msg = f"✅ Removed admin {tid}."
        else:
            msg = "✅ সম্পন্ন হয়েছে।" if lang == "bn" else "✅ Completed."

        await self.db.log_advisor_action(
            user_id,
            role,
            intent,
            target=str(params.get("event_id") or params.get("target_user_id") or params.get("symbol") or "") or None,
            parameters=params,
            before_value=str(params.get("before")) if params.get("before") is not None else None,
            after_value=json.dumps(params, default=str)[:500],
            surface=surface,
        )
        new_quota = await self.get_user_quota_state(user_id, role=role, now_utc=now_utc)
        return AdvisorResponse(
            ok=True, kind="answer", language=lang, title="Done" if lang == "en" else "সম্পন্ন",
            body_text=msg, html_text=escape(msg),
            remaining=new_quota["remaining"], daily_limit=new_quota["daily_limit"], consumed_quota=False,
        )

    # ------------------------------------------------------------------
    # Background schedulers (Watches, Claim Reminders, Daily Briefs)
    # ------------------------------------------------------------------
    async def process_watch_triggers(self, *, now_utc: datetime | None = None) -> dict[str, int]:
        if self.notifier is None or self.notifier.bot is None:
            return {"sent": 0, "skipped": 0}
        now_dt = now_utc or datetime.now(timezone.utc)
        watches = await self.db.list_all_active_advisor_watches()
        if not watches:
            return {"sent": 0, "skipped": 0}
        snap = await build_advisor_snapshot(db=self.db, market_data=self.market_data, price_service=self.price_service, now_utc=now_dt)
        today_s = dhaka_today(now_dt).isoformat()
        sent = 0
        skipped = 0
        for w in watches:
            uid = int(w["user_id"])
            eid = str(w["event_id"])
            ev = snap.by_id.get(eid)
            if not ev:
                skipped += 1
                continue
            user = await self.db.get_user(uid) or {}
            if user.get("is_blocked") or not user.get("notifications_on", True):
                skipped += 1
                continue
            lang = "bn" if str(user.get("language") or "en").lower().startswith("bn") else "en"
            t_sent = dict(w.get("trigger_state") or {})
            trig_key: str | None = None
            msg = ""

            cur_rew = ev.per_1000_usdt or ev.per_person_usdt
            last_rew = Decimal(str(w["last_alerted_reward_usdt"])) if w.get("last_alerted_reward_usdt") is not None else None
            if cur_rew and last_rew and last_rew > 0 and ((last_rew - cur_rew) / last_rew) >= Decimal("0.15"):
                if t_sent.get("reward_drop_15") != today_s:
                    trig_key = "reward_drop_15"
                    msg = (
                        f"🔔 <b>Watch Alert</b>: {escape(ev.title_for(lang))}-এর অনুমিত reward ১৫%+ কমেছে।"
                        if lang == "bn"
                        else f"🔔 <b>Watch Alert</b>: Estimated reward for {escape(ev.title_for(lang))} dropped 15%+."
                    )
            elif ev.hours_left is not None and 0 < ev.hours_left <= 2.0 and t_sent.get("final_2h") != today_s:
                trig_key = "final_2h"
                msg = (
                    f"⏰ <b>Watch Alert</b>: {escape(ev.title_for(lang))} শেষ হতে ২ ঘণ্টারও কম বাকি!"
                    if lang == "bn"
                    else f"⏰ <b>Watch Alert</b>: Less than 2 hours left for {escape(ev.title_for(lang))}!"
                )
            elif ev.status == "ended" and t_sent.get("ended") != today_s:
                trig_key = "ended"
                msg = (
                    f"🏁 <b>Watch Alert</b>: {escape(ev.title_for(lang))} শেষ হয়েছে।"
                    if lang == "bn"
                    else f"🏁 <b>Watch Alert</b>: {escape(ev.title_for(lang))} has ended."
                )

            if trig_key:
                try:
                    t_sent[trig_key] = today_s
                    await self.db.update_advisor_watch_trigger(
                        int(w["id"]),
                        trigger_state=t_sent,
                        last_alerted_reward_usdt=cur_rew,
                    )
                    await self.notifier.bot.send_message(chat_id=uid, text=msg, parse_mode="HTML")
                    sent += 1
                except Exception:  # noqa: BLE001
                    skipped += 1
        return {"sent": sent, "skipped": skipped}

    async def process_claim_reminders(self, *, now_utc: datetime | None = None) -> dict[str, int]:
        if self.notifier is None or self.notifier.bot is None:
            return {"sent": 0}
        now_dt = now_utc or datetime.now(timezone.utc)
        rows = await self.db.list_all_advisor_my_events()
        if not rows:
            return {"sent": 0}
        snap = await build_advisor_snapshot(db=self.db, market_data=self.market_data, price_service=self.price_service, now_utc=now_dt)
        sent = 0
        for it in rows:
            ev = snap.by_id.get(str(it["event_id"]))
            if not ev or not ev.claim_deadline:
                continue
            rem_h = (ev.claim_deadline - now_dt).total_seconds() / 3600.0
            if rem_h <= 0:
                continue
            sent_map = dict(it.get("claim_reminders_sent") or {})
            uid = int(it["user_id"])
            user = await self.db.get_user(uid) or {}
            if user.get("is_blocked") or not user.get("notifications_on", True):
                continue
            lang = "bn" if str(user.get("language") or "en").lower().startswith("bn") else "en"
            key = None
            if rem_h <= 2.0 and not sent_map.get("2h"):
                key = "2h"
            elif rem_h <= 24.0 and not sent_map.get("24h"):
                key = "24h"
            if key:
                msg = (
                    f"⏳ <b>Claim রিমাইন্ডার ({key})</b>: {escape(ev.title_for(lang))}-এর claim শেষ {escape(format_utc_dhaka(ev.claim_deadline, lang))}!"
                    if lang == "bn"
                    else f"⏳ <b>Claim Reminder ({key})</b>: Claim for {escape(ev.title_for(lang))} closes at {escape(format_utc_dhaka(ev.claim_deadline, lang))}!"
                )
                try:
                    sent_map[key] = True
                    await self.db.update_advisor_my_event_reminders(int(it["id"]), sent_map)
                    await self.notifier.bot.send_message(chat_id=uid, text=msg, parse_mode="HTML")
                    sent += 1
                except Exception:  # noqa: BLE001
                    pass
        return {"sent": sent}

    async def process_daily_briefs(self, *, now_utc: datetime | None = None) -> dict[str, int]:
        if self.notifier is None or self.notifier.bot is None:
            return {"sent": 0}
        now_dt = now_utc or datetime.now(timezone.utc)
        cfg = await self.db.get_advisor_settings()
        if not cfg.get("advisor_enabled", True):
            return {"sent": 0}
        if dhaka_hour(now_dt) != int(cfg.get("daily_brief_hour_dhaka", 9)):
            return {"sent": 0}
        cands = await self.db.list_daily_brief_candidates()
        if not cands:
            return {"sent": 0}
        snap = await build_advisor_snapshot(db=self.db, market_data=self.market_data, price_service=self.price_service, now_utc=now_dt)
        today_d = dhaka_today(now_dt)
        top = rank_events(snap, mode="best", limit=3)
        sent = 0
        for row in cands:
            uid = int(row["user_id"])
            if not await self.is_premium_user(uid):
                continue
            if not await self.db.mark_daily_brief_sent(uid, today_d):
                continue
            lang = "bn" if str(row.get("language") or "en").lower().startswith("bn") else "en"
            lines = [f"• {escape(e.title_for(lang))} — {escape(e.reward_basis_text(lang))}" for e in top]
            txt = (
                "☀️ <b>আজকের BME Daily Brief</b>\n" + ("\n".join(lines) if lines else "আজ কোনো active event নেই।")
                if lang == "bn"
                else "☀️ <b>Today's BME Daily Brief</b>\n" + ("\n".join(lines) if lines else "No active events today.")
            )
            try:
                await self.notifier.bot.send_message(chat_id=uid, text=txt, parse_mode="HTML")
                sent += 1
            except Exception:  # noqa: BLE001
                pass
        return {"sent": sent}
