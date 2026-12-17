"""Core BME Advisor Engine: Guard Chain, Intent Router, Clarify/Confirm Actions, Grounded Gemini Validator & Schedulers (v2.2.0)."""

from __future__ import annotations

import asyncio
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

from bot.formatting import format_decimal, format_price_unavailable_line, format_utc_dhaka
from bot.services.advisor_analytics import (
    AdvisorEventFact,
    AdvisorSnapshot,
    advise_right_time,
    build_advisor_snapshot,
    build_personal_plan,
    compare_events,
    explain_event_change,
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

_FORBIDDEN_PROMISE_RE = re.compile(
    r"(?i)(?:guaranteed\s*profit|100%\s*profit|100%\s*win|risk[- ]?free|cannot\s*lose|sure\s*profit|"
    r"নিশ্চিত\s*লাভ|গ্যারান্টি|১০০%\s*লাভ|লস\s*হবে\s*না|জিতবেনই)"
)

_WALLET_SENSITIVE_RE = re.compile(
    r"(?i)(?:\b(?:deposit|receive|receiving|pay|payment|usdt|trc20|bep20|erc20)\s+wallet\b|"
    r"\bwallet\s*(?:address|edit|change|set|update|view|show)\b|"
    r"ওয়ালেট\s*(?:অ্যাড্রেস|ঠিকানা|এডিট|পরিবর্তন|দেখাও|সেট)|"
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
    r"recipe|cook|biryani|poem|poetry|lyrics|song|movie|cinema|actor|actress|politics|"
    r"election|prime\s*minister|president|homework|essay|python\s*code|javascript|html\s*code|"
    r"java\s*code|sql\s*query|joke|funny\s*story|doctor|medicine|symptom|fever|headache)\b|"
    r"আবহাওয়া|আবহাওয়া|বৃষ্টি|ক্রিকেট|ফুটবল|খেলা|রান্না|রেসিপি|বিরিয়ানি|কবিতা|গান|সিনেমা|মুভি|"
    r"রাজনীতি|নির্বাচন|প্রোগ্রামিং|জোকস|কৌতুক|ডাক্তার|ওষুধ|জ্বর|মাথাব্যথা)"
)

_INSCOPE_RE = re.compile(
    r"(?i)(?:\b(?:binance|bme|spot|tournament|defi|alpha|booster|pre[- ]?tge|airdrop|event|events|"
    r"season|volume|vol|reward|prize|pool|cap|ratio|rank|leaderboard|claim|threshold|points?|"
    r"multiplier|early\s*bird|rising|token|coin|price|chart|candlestick|kline|graph|15m|1h|4h|1d|"
    r"alert|alerts|whale|spike|profit|risk|safe|compare|plan|watch|watching|my\s*event|brief|"
    r"daily\s*brief|link|url|admin|owner|limit|limits|trending|pin|hide|unhide|delete|feature|"
    r"category|categories|premium|free|gift|cancel|language|bangla|english|notif|notification|"
    r"notifications|budget|beginner|profile|status|stats|slots?|gemini|btc|eth|bnb|usdt|usdc|"
    r"sol|xrp|ada|doge|pepe|trx|ton|sui|avax|dot|link|allo|strn|nfxcf)\b|"
    r"স্পট|টুর্নামেন্ট|ডিফাই|আলফা|বুস্টার|ইভেন্ট|ভলিউম|রিওয়ার্ড|রিওয়ার্ড|প্রাইজ|পুল|ক্যাপ|"
    r"র‍্যাংক|লিডারবোর্ড|ক্লেইম|পয়েন্ট|পয়েন্ট|মাল্টিপ্লায়ার|দাম|চার্ট|এলার্ট|অ্যালার্ট|হোয়েল|"
    r"স্পাইক|প্রফিট|লাভ|ঝুঁকি|রিস্ক|তুলনা|প্ল্যান|ওয়াচ|ডেইলি\s*ব্রিফ|লিংক|অ্যাডমিন|লিমিট|"
    r"ট্রেন্ডিং|প্রিমিয়াম|প্রিমিয়াম|ফ্রি|ভাষা|বাংলা|ইংরেজি|নোটিফিকেশন|বাজেট|বিগিনার|প্রোফাইল|"
    r"হ্যালো|হাই|সালাম|hi|hello|hey|help|কী\s*পারো|কি\s*পারো|koto|kon|kemon|dekhao|lagbe|dao)"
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


def _extract_volume_usd(raw_text: str) -> Decimal | None:
    """Extract requested volume in USD without mistaking leading list numbers (e.g. '2. 1,000 volume') for $2."""
    cleaned_txt = re.sub(r"^\s*\d+[.)]\s+", "", (raw_text or "").strip())
    low = cleaned_txt.lower()
    # 1. Prefer explicit unit-tagged or $-prefixed amounts first
    explicit_patterns = (
        r"\$\s*([\d,]+(?:\.\d+)?)",
        r"([\d,]+(?:\.\d+)?)\s*(?:volume|vol|usdt|usd|ভলিউম|ডলার|টাকা)\b",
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
            if ("$" in cleaned_txt or "vol" in low or "ভলিউম" in low) and v >= Decimal("10"):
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
    """Return (lang, is_banglish). Preserves user DB language unless explicit script disagrees."""
    ul = "bn" if str(user_lang or "").lower().startswith("bn") else "en"
    txt = (raw_text or "").strip()
    has_bn_script = bool(re.search(r"[\u0980-\u09FF]", txt))
    is_banglish = bool(
        re.search(
            r"(?i)\b(?:koto|kon|kemon|dekhao|lagbe|hobe|korbo|koro|amar|ekhon|akta|ache|nai|pabo|chole|cholche|parbo|chaibo)\b",
            txt,
        )
    )
    if has_bn_script:
        return "bn", False
    if is_banglish:
        return "bn", True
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
                    "আমি শুধু Binance Events, টোকেনের দাম/চার্ট, alert এবং এই বটের সেটিংস নিয়ে সাহায্য করতে পারি। "
                    "বাইরের বিষয়ে উত্তর দিই না।\n\n"
                    "যেমন জিজ্ঞেস করতে পারেন: \"এখন কোন Spot Tournament চলছে?\", \"BNB 1h chart দেখাও\", বা \"$1,000 volume-এ কত পাবো?\""
                )
            else:
                txt = (
                    "I can only help with Binance Events, token prices/charts, alerts, and this bot's settings — "
                    "not off-topic questions.\n\n"
                    "Try asking: \"Which Spot Tournament is running?\", \"Show BNB 1h chart\", or \"How much for $1,000 volume?\""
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

            # Scope lock (0 charge)
            if _OUT_OF_SCOPE_RE.search(raw_txt) and not _INSCOPE_RE.search(raw_txt):
                outcome = "refusal_scope"
                return self._refusal_response("scope", lang, quota)
            if not eff_rec and not _INSCOPE_RE.search(raw_txt) and not is_official_binance_url(raw_txt) and "http" not in raw_txt.lower():
                if not (has_open_ctx and len(raw_txt) <= 80):
                    outcome = "refusal_scope"
                    return self._refusal_response("scope", lang, quota)

            # Daily limit check
            if not skip_charge and (quota["daily_limit"] <= 0 or quota["remaining"] <= 0):
                outcome = "limit_reached"
                return self._limit_reached_response(lang, quota)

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

                norm_key = (int(user_id), re.sub(r"\s+", " ", (clean_prompt or raw_txt).lower()))
                cached = self._repeat_cache.get(norm_key)
                if cached and (now_m - cached[0]) < REPEAT_CACHE_TTL_SECONDS:
                    resp = cached[1]
                    resp.consumed_quota = False
                    resp.remaining = quota["remaining"]
                    outcome = "repeat_cache"
                    return resp

                stage_timings: dict[str, float] = {}
                resp = await asyncio.wait_for(
                    self._route_and_execute(
                        user_id=int(user_id),
                        raw_text=clean_prompt or raw_txt,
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
                    timeout=12.0,
                )
                ground_ms = float(stage_timings.get("ground_ms", 0.0))
                gemini_ms = float(stage_timings.get("gemini_ms", 0.0))
                outcome = f"{resp.kind}:{'ok' if resp.ok else 'err'}"
                if resp.ok and resp.kind in ("answer", "chart"):
                    self._repeat_cache[norm_key] = (now_m, resp)
                if session_id and resp.ok:
                    await self._record_session_turn(int(user_id), session_id, clean_prompt or raw_txt, resp, now_utc=now_utc)
                return resp
        except Exception as exc:  # noqa: BLE001
            outcome = f"err:{type(exc).__name__}"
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
            if not ok:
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

    async def _route_and_execute(
        self,
        *,
        user_id: int,
        raw_text: str,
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
    ) -> AdvisorResponse:
        low = raw_text.lower()

        # 1. Link analyzer (SSRF-safe)
        url_match = re.search(r"https?://[^\s]+", raw_text)
        if url_match:
            return await self._handle_link_analysis(
                user_id=user_id, url=url_match.group(0), lang=lang, quota=quota,
                skip_charge=skip_charge, now_utc=now_utc,
            )

        # 2. Admin / Owner commands detection
        admin_resp = await self._maybe_handle_admin_or_owner(
            user_id=user_id, raw_text=raw_text, low=low, lang=lang, role=role,
            surface=surface, quota=quota, now_utc=now_utc, skip_charge=skip_charge,
        )
        if admin_resp is not None:
            return admin_resp

        # 3. Chart / price chart query (12.6, 15.21)
        if re.search(r"(?i)\b(?:chart|candlestick|kline|graph|15m|1h|4h|1d)\b|চার্ট", raw_text):
            return await self._answer_chart_query(
                user_id=user_id, raw_text=raw_text, lang=lang, surface=surface,
                quota=quota, now_utc=now_utc, skip_charge=skip_charge,
                ctx=ctx,
            )

        # 4. List my alerts / watches / my events (read-only)
        if re.search(r"(?i)(?:my\s+alerts?|show\s+alerts?|আমার\s*alert|অ্যালার্ট\s*দেখাও)", low):
            return await self._answer_list_alerts(user_id=user_id, lang=lang, quota=quota, skip_charge=skip_charge, now_utc=now_utc)
        if re.search(r"(?i)(?:my\s+watch|watch\s*list|আমার\s*watch|ওয়াচ\s*লিস্ট)", low):
            return await self._answer_list_watches(user_id=user_id, lang=lang, quota=quota, skip_charge=skip_charge, now_utc=now_utc)
        if re.search(r"(?i)(?:my\s+events?|আমার\s*join|আমার\s*ইভেন্ট)", low):
            return await self._answer_list_my_events(user_id=user_id, lang=lang, quota=quota, skip_charge=skip_charge, now_utc=now_utc)

        # 5. User settings / alert mutations (EVERY change uses Clarify + Confirm)
        mut_resp = await self._maybe_handle_user_mutation(
            user_id=user_id, raw_text=raw_text, low=low, lang=lang,
            surface=surface, quota=quota, now_utc=now_utc, ctx=ctx,
        )
        if mut_resp is not None:
            return mut_resp

        # 6. Event / profit / risk / compare / plan / price query using Snapshot
        tg0 = time.monotonic()
        snap = await build_advisor_snapshot(
            db=self.db,
            market_data=self.market_data,
            price_service=self.price_service,
            now_utc=now_utc,
        )
        if timings is not None:
            timings["ground_ms"] = max(0.0, (time.monotonic() - tg0) * 1000.0)

        # Follow-up short query against active chart context ("কেন নামছে?")
        if ctx and ctx.get("topic") == "chart" and re.search(r"(?i)(?:why|drop|down|dump|pump|up|কেন|নামছে|বাড়ছে|বাড়ছে)", low):
            return await self._answer_chart_followup(
                user_id=user_id, ctx=ctx, lang=lang, quota=quota,
                skip_charge=skip_charge, now_utc=now_utc,
            )

        # Compare two events
        if re.search(r"(?i)(?:compare|vs|তুলনা|কোনটা\s*ভালো\s*দুটোর)", low):
            return await self._answer_compare(
                user_id=user_id, snap=snap, raw_text=raw_text, lang=lang,
                quota=quota, skip_charge=skip_charge, now_utc=now_utc,
            )

        # Right-time advice ("এখন join করা ঠিক হবে?")
        if re.search(r"(?i)(?:right\s*time|good\s*time|late|join\s*now|এখন\s*join|সময়\s*ঠিক|দেরি)", low):
            ev = self._pick_target_event(snap, raw_text, ctx)
            if ev is not None:
                rem = await self._charge_and_record_trending(user_id=user_id, quota=quota, q_type=None, lang=lang, skip_charge=skip_charge, now_utc=now_utc)
                adv = advise_right_time(ev, lang=lang)
                await self._save_context(user_id, {"topic": "event", "event_id": ev.event_id}, now_utc=now_utc)
                return self._build_event_card_response(
                    ev=ev, lang=lang,
                    subtitle=adv["decision_bn"] if lang == "bn" else adv["decision_en"],
                    body_lines=[adv["reason_bn"] if lang == "bn" else adv["reason_en"]],
                    remaining=rem, daily_limit=quota["daily_limit"], consumed=not skip_charge,
                )

        # Explain event change ("পুরস্কার কমে গেল কেন?" / "কেন বদলাল?")
        if re.search(r"(?i)(?:why.*(?:drop|chang|less|cut)|কমে\s*গেল|বদল|কেন\s*কম)", low):
            ev = self._pick_target_event(snap, raw_text, ctx)
            if ev is not None:
                rem = await self._charge_and_record_trending(user_id=user_id, quota=quota, q_type=None, lang=lang, skip_charge=skip_charge, now_utc=now_utc)
                ex = explain_event_change(ev, lang=lang)
                await self._save_context(user_id, {"topic": "event", "event_id": ev.event_id}, now_utc=now_utc)
                return self._build_event_card_response(
                    ev=ev, lang=lang, subtitle=ev.title_for(lang),
                    body_lines=[ex["summary_bn"] if lang == "bn" else ex["summary_en"]],
                    remaining=rem, daily_limit=quota["daily_limit"], consumed=not skip_charge,
                )

        # Personal plan ("$200 budget-এ আজ কী করা উচিত?")
        if re.search(r"(?i)(?:plan|strategy|should\s*i\s*do|budget|প্ল্যান|বাজেট|কী\s*করা\s*উচিত|কি\s*করা\s*উচিত)", low):
            return await self._answer_personal_plan(
                user_id=user_id, snap=snap, raw_text=raw_text, lang=lang,
                quota=quota, skip_charge=skip_charge, now_utc=now_utc,
            )

        # Profit simulator ("1,000 volume-এ কত reward পাবো?" or "Season 17-তে কত পাবো?")
        if re.search(r"(?i)(?:volume|reward|earn|profit|কত\s*পাবো|কত\s*পাব|লাভ\s*কত|কত\s*রিওয়ার্ড|simulate)", low):
            ev = self._pick_target_event(snap, raw_text, ctx)
            vol_num = _extract_volume_usd(raw_text)
            if ev is not None:
                rem = await self._charge_and_record_trending(
                    user_id=user_id, quota=quota,
                    q_type="simulate_1000_vol" if (vol_num == Decimal("1000") or "1,000" in raw_text or "1000" in raw_text) else None,
                    lang=lang, skip_charge=skip_charge, now_utc=now_utc,
                )
                return await self._answer_simulate_profit(
                    user_id=user_id, ev=ev, volume_usd=vol_num or Decimal("1000"),
                    lang=lang, remaining=rem, daily_limit=quota["daily_limit"],
                    consumed=not skip_charge, now_utc=now_utc,
                )

        # Price-only question for a token ("BNB দাম কত?")
        if re.search(r"(?i)(?:price|worth|rate|দাম\s*কত|দাম|কত\s*চলেছে)", low):
            return await self._answer_price_quote(
                user_id=user_id, raw_text=raw_text, lang=lang, quota=quota,
                skip_charge=skip_charge, now_utc=now_utc,
            )

        # General event discovery / ranking / Alpha Points / Risk / Spot list
        return await self._answer_event_discovery(
            user_id=user_id, snap=snap, raw_text=raw_text, low=low, lang=lang,
            quota=quota, ctx=ctx, skip_charge=skip_charge, now_utc=now_utc,
            skip_gemini=skip_gemini, timings=timings,
        )

    def _pick_target_event(
        self, snap: AdvisorSnapshot, raw_text: str, ctx: dict[str, Any] | None
    ) -> AdvisorEventFact | None:
        low = raw_text.lower()
        # Season number match
        sm = re.search(r"season\s*(\d+)|\bs(\d+)\b", low)
        if sm:
            s_num = sm.group(1) or sm.group(2)
            for ev in snap.events:
                if f"season {s_num}" in ev.title_en.lower() or f"s{s_num}" in ev.short_title_en.lower():
                    return ev
        # Title/token overlap
        for ev in snap.events:
            tok = ev.prize_token.lower()
            if tok and len(tok) >= 2 and re.search(rf"\b{re.escape(tok)}\b", low):
                return ev
            for word in re.findall(r"[a-z0-9]{3,}", ev.short_title_en.lower()):
                if word in low and word not in ("spot", "trading", "tournament", "binance", "event", "alpha"):
                    return ev
        if ctx and ctx.get("event_id") and str(ctx["event_id"]) in snap.by_id:
            return snap.by_id[str(ctx["event_id"])]
        ranked = rank_events(snap, mode="best", limit=1)
        return ranked[0] if ranked else None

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
        await self._save_context(
            user_id,
            {"topic": "chart", "chart_token": tok, "kline_stats": res.get("kline_stats") or {}},
            now_utc=now_utc,
        )

        sym = res["symbol"]
        interval = res["interval"]
        price_dec = res.get("price_usd")
        price_txt = format_token_price(price_dec) if price_dec is not None else format_price_unavailable_line(lang)
        chg = res.get("change_24h")
        chg_txt = f"{chg:+.2f}%" if chg is not None else "N/A"
        listing_lines = res.get("listing_lines") or []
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
            subtitle=listing_lines[0] if listing_lines else str(res.get("venue_display") or "Binance"),
            badge="LIVE",
            body_text=caption_bn if lang == "bn" else caption_en,
            html_text=caption_bn if lang == "bn" else caption_en,
            rows=rows,
            footnote=(f"{time_lbl}-এর হিসাব · Source: {res.get('venue_display', 'Binance')}" if lang == "bn" else f"Updated {time_lbl} · Source: {res.get('venue_display', 'Binance')}"),
            chart={
                "png_bytes": res.get("png_bytes"),
                "symbol": sym,
                "name": res.get("name"),
                "interval": interval,
                "caption_bn": caption_bn,
                "caption_en": caption_en,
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
        quota: dict[str, Any],
        skip_charge: bool,
        now_utc: datetime | None,
    ) -> AdvisorResponse:
        if self.market_data is None:
            txt = format_price_unavailable_line(lang)
            return AdvisorResponse(
                ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt),
                remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
            )
        # Reuse chart query extractor to isolate symbol hint cleanly
        from bot.services.advisor_analytics import extract_chart_query_and_interval
        q, _ = extract_chart_query_and_interval(raw_text)
        q = re.sub(r"(?i)\b(?:price|rate|worth)\b|দাম|কত", "", q or "").strip() or "BNB"
        sr = await self.market_data.search_tokens_unified(q, feature="tools_price", limit=3)
        tok = sr.matches[0] if sr.matches else (sr.suggestions[0] if sr.suggestions else None)
        if not tok:
            txt = f"'{q}'-এর দাম পাওয়া যায়নি।" if lang == "bn" else f"Price not found for '{q}'."
            return AdvisorResponse(
                ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt),
                remaining=quota["remaining"], daily_limit=quota["daily_limit"], consumed_quota=False,
            )
        quote = await self.market_data.get_universal_quote(tok)
        p = quote.get("price") if quote else None
        p_txt = format_token_price(p) if p is not None else format_price_unavailable_line(lang)
        chg = quote.get("percent_change_24h") if quote else None
        chg_txt = f"{Decimal(str(chg)):+.2f}%" if chg is not None else "N/A"
        sym = str(tok.get("symbol") or q).upper()
        rem = await self._charge_and_record_trending(
            user_id=user_id, quota=quota, q_type=None, lang=lang,
            skip_charge=skip_charge, now_utc=now_utc,
        )
        return AdvisorResponse(
            ok=True, kind="answer", language=lang, title=f"{sym} Price",
            subtitle=str(tok.get("name") or sym), badge="LIVE",
            body_text=f"{sym}: {p_txt} (24h: {chg_txt})",
            html_text=f"<b>{escape(sym)}</b>: {escape(p_txt)} (24h: {escape(chg_txt)})",
            rows=[
                {"label": "Price", "value": p_txt},
                {"label": "24h", "value": chg_txt},
            ],
            footnote=f"Source: Binance",
            remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
            follow_up_chips=[f"{sym} 1h chart", f"{sym} alert set"],
        )

    async def _answer_list_alerts(
        self, *, user_id: int, lang: str, quota: dict[str, Any], skip_charge: bool, now_utc: datetime | None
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
        if not rows:
            body = "আপনার কোনো active alert নেই। যেমন লিখতে পারেন: \"BNB price alert set করো $950-এর উপরে\"।" if lang == "bn" else "You have no active alerts yet. Try: \"Set BNB price alert above $950\"."
        else:
            body = f"মোট {len(pa) + len(wa) + len(sa)}টি alert পাওয়া গেছে।" if lang == "bn" else f"Found {len(pa) + len(wa) + len(sa)} alert(s)."
        return AdvisorResponse(
            ok=True, kind="answer", language=lang,
            title="আমার Alerts" if lang == "bn" else "My Alerts",
            badge="LIVE", body_text=body, html_text=escape(body),
            rows=rows,
            footnote=f"BME Alerts · {rem}/{quota['daily_limit']}",
            remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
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
            title = ev.short_title_bn if (ev and lang == "bn") else (ev.short_title_en if ev else eid[:8])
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
            title = ev.short_title_bn if (ev and lang == "bn") else (ev.short_title_en if ev else eid[:8])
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
    ) -> AdvisorResponse:
        sim = simulate_profit(ev, volume_usd=volume_usd, lang=lang)
        await self._save_context(user_id, {"topic": "event", "event_id": ev.event_id}, now_utc=now_utc)
        tok = ev.prize_token

        def _fmt_sc(t_val: Decimal | None, u_val: Decimal | None) -> str:
            if t_val is None:
                return "প্রকাশ করা হয়নি" if lang == "bn" else "Not published"
            s = f"{format_decimal(t_val)} {tok}"
            if u_val is not None:
                s += f" (~${format_decimal(u_val)})"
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

        lines: list[str] = []
        if sim.get("is_net_negative"):
            lines.append("⚠️ খরচ অনুমিত রিওয়ার্ডের চেয়ে বেশি হতে পারে (Net negative)।" if lang == "bn" else "⚠️ Estimated fees/gas exceed expected reward (Net negative).")
        cost_n = sim.get("cost_note_bn") if lang == "bn" else sim.get("cost_note_en")
        if cost_n:
            lines.append(cost_n)
        if sim.get("is_alpha_cutoff_unknown"):
            lines.append("Binance Top-2,000 cutoff প্রকাশ করে না — এটা গ্যারান্টি নয়।" if lang == "bn" else "Binance does not publish the Top 2,000 cutoff — estimate only.")
        body = "\n".join(x for x in lines if x)
        time_lbl = _short_dhaka_time_label(ev.data_captured_at, lang)
        return AdvisorResponse(
            ok=True,
            kind="answer",
            language=lang,
            title=f"{ev.short_title_bn if lang == 'bn' else ev.short_title_en} · ${format_decimal(volume_usd)}",
            subtitle=(ev.listing_lines_bn[0] if (lang == "bn" and ev.listing_lines_bn) else (ev.listing_lines_en[0] if ev.listing_lines_en else ev.prize_token)),
            badge="LIVE" if ev.status == "running" else ev.status.upper(),
            body_text=body,
            html_text=escape(body),
            rows=rows,
            footnote=f"{time_lbl}-এর হিসাব · Source: Binance" if lang == "bn" else f"{time_lbl} · Source: Binance",
            remaining=remaining,
            daily_limit=daily_limit,
            consumed_quota=consumed,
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
        return AdvisorResponse(
            ok=True, kind="answer", language=lang,
            title="Event তুলনা" if lang == "bn" else "Event Comparison",
            subtitle="Live Snapshot", badge="LIVE",
            body_text=summary, html_text=escape(summary),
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
    ) -> AdvisorResponse:
        prof = await self.db.get_advisor_profile(user_id) or {}
        bm = re.search(r"\$?\s*([\d,]+(?:\.\d+)?)", raw_text)
        budget = None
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
        return AdvisorResponse(
            ok=True, kind="answer", language=lang,
            title="Personal Plan" if lang == "en" else "ব্যক্তিগত প্ল্যান",
            subtitle=f"Budget: ${format_decimal(budget)}" if budget else "All Active Events",
            badge="LIVE", body_text=full_sum, html_text=escape(full_sum),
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
    ) -> AdvisorResponse:
        mode = "best"
        q_type: str | None = None
        if "spot" in low or "tournament" in low or "স্পট" in raw_text or "টুর্নামেন্ট" in raw_text:
            q_type = "best_event_now"
        if "alpha" in low or "আলফা" in raw_text:
            q_type = "alpha_threshold_now"
        elif "risk" in low or "safe" in low or "ঝুঁকি" in raw_text or "রিস্ক" in raw_text:
            mode = "low_risk"
            q_type = "defi_low_risk_now"
        elif "ending" in low or "soon" in low or "শেষ" in raw_text:
            mode = "ending_soon"

        # Filter if sector explicitly mentioned
        filtered = list(snap.events)
        if "spot" in low or "স্পট" in raw_text:
            spot_only = [e for e in filtered if e.event_type == "spot_tournament"]
            if spot_only:
                filtered = spot_only
        elif "alpha" in low or "আলফা" in raw_text:
            alpha_only = [e for e in filtered if e.event_type in ("alpha_points", "alpha_trading")]
            if alpha_only:
                filtered = alpha_only
        elif "defi" in low or "ডিফাই" in raw_text:
            defi_only = [e for e in filtered if e.event_type == "defi"]
            if defi_only:
                filtered = defi_only
        elif "booster" in low or "বুস্টার" in raw_text:
            b_only = [e for e in filtered if e.event_type in ("booster", "pre_tge")]
            if b_only:
                filtered = b_only

        tmp_snap = AdvisorSnapshot(
            built_at=snap.built_at,
            snapshot_hash=snap.snapshot_hash,
            events=filtered,
            by_id={e.event_id: e for e in filtered},
            hidden_category_keys=snap.hidden_category_keys,
        )
        ranked = rank_events(tmp_snap, mode=mode, limit=3)
        rem = await self._charge_and_record_trending(
            user_id=user_id, quota=quota, q_type=q_type, lang=lang,
            skip_charge=skip_charge, now_utc=now_utc,
        )
        if not ranked:
            txt = "এই মুহূর্তে কোনো চলমান ইভেন্ট পাওয়া যায়নি।" if lang == "bn" else "No running or upcoming events found right now."
            return AdvisorResponse(
                ok=True, kind="answer", language=lang, title="BME Advisor",
                body_text=txt, html_text=escape(txt),
                remaining=rem, daily_limit=quota["daily_limit"], consumed_quota=not skip_charge,
            )

        top = ranked[0]
        await self._save_context(user_id, {"topic": "event", "event_id": top.event_id}, now_utc=now_utc)
        extra_rows = []
        if len(ranked) > 1:
            for alt in ranked[1:]:
                extra_rows.append({"label": "অন্য অপশন" if lang == "bn" else "Also active", "value": alt.short_title_bn if lang == "bn" else alt.short_title_en})

        why_text = top.why_bn if lang == "bn" else top.why_en
        gemini_note: str | None = None
        if not skip_gemini:
            t_g0 = time.monotonic()
            prof = await self.db.get_advisor_profile(user_id) or {}
            gemini_note = await self._maybe_gemini_prose(
                raw_text=raw_text, events=ranked, lang=lang, beginner=bool(prof.get("beginner_mode")),
            )
            if timings is not None:
                timings["gemini_ms"] = max(0.0, (time.monotonic() - t_g0) * 1000.0)
        lines = [gemini_note or why_text]
        return self._build_event_card_response(
            ev=top, lang=lang,
            subtitle=(top.listing_lines_bn[0] if (lang == "bn" and top.listing_lines_bn) else (top.listing_lines_en[0] if top.listing_lines_en else "")),
            body_lines=lines, remaining=rem, daily_limit=quota["daily_limit"], consumed=not skip_charge,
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
    ) -> AdvisorResponse | None:
        # 1. Watch / Unwatch event
        if re.search(r"(?i)(?:watch\s+this|watch\s+event|unwatch|ওয়াচ\s*কর|ওয়াচ\s*বন্ধ)", low):
            snap = await build_advisor_snapshot(db=self.db, market_data=self.market_data, price_service=self.price_service, now_utc=now_utc)
            ev = self._pick_target_event(snap, raw_text, ctx)
            if not ev:
                txt = "কোনো ইভেন্ট খুঁজে পাওয়া যায়নি।" if lang == "bn" else "No matching event found to watch."
                return AdvisorResponse(ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"])
            is_unwatch = bool(re.search(r"(?i)unwatch|বন্ধ|সরাও|বাদ", low))
            intent = "user_unwatch_event" if is_unwatch else "user_watch_event"
            t_disp = ev.short_title_bn if lang == "bn" else ev.short_title_en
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
        if re.search(r"(?i)(?:mark\s*joined|add\s*to\s*my\s*events|remove\s*from\s*my\s*events|join\s*করেছি|ক্লেইম\s*রিমাইন্ডার)", low):
            snap = await build_advisor_snapshot(db=self.db, market_data=self.market_data, price_service=self.price_service, now_utc=now_utc)
            ev = self._pick_target_event(snap, raw_text, ctx)
            if not ev:
                txt = "কোনো ইভেন্ট খুঁজে পাওয়া যায়নি।" if lang == "bn" else "No matching event found."
                return AdvisorResponse(ok=False, kind="error", language=lang, body_text=txt, html_text=escape(txt), remaining=quota["remaining"], daily_limit=quota["daily_limit"])
            is_rem = bool(re.search(r"(?i)remove|delete|সরাও|বাদ", low))
            intent = "user_remove_my_event" if is_rem else "user_add_my_event"
            t_disp = ev.short_title_bn if lang == "bn" else ev.short_title_en
            summary = (
                f"'{t_disp}'-কে My Events থেকে {'সরিয়ে নেওয়া' if is_rem else 'যোগ করা'} হবে। নিশ্চিত?"
                if lang == "bn"
                else f"{'Remove' if is_rem else 'Add'} '{t_disp}' {'from' if is_rem else 'to'} My Events (claim reminders)?"
            )
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent=intent, summary_text=summary,
                parameters={"event_id": ev.event_id}, lang=lang, quota=quota, now_utc=now_utc,
            )

        # 3. Price alert creation / clarification ("BNB alert লাগবে" vs "BNB price alert $950-এর উপরে")
        if re.search(r"(?i)(?:alert|এলার্ট|অ্যালার্ট)", low):
            tok_m = re.search(r"\b([A-Za-z]{2,10})\b", raw_text)
            sym = tok_m.group(1).upper() if tok_m and tok_m.group(1).upper() not in ("ALERT", "PRICE", "SET", "WHALE", "SPIKE") else None
            price_m = re.search(r"(?:\$|above|below|উপরে|নিচে)?\s*([\d,]+(?:\.\d+)?)", raw_text)
            price_val: Decimal | None = None
            if price_m:
                try:
                    price_val = Decimal(price_m.group(1).replace(",", ""))
                except InvalidOperation:
                    price_val = None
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
        if re.search(r"(?i)(?:daily\s*brief.*(?:on|off|enable|disable)|ডেইলি\s*ব্রিফ\s*(?:চালু|বন্ধ))", low):
            en_flag = not bool(re.search(r"(?i)\boff\b|disable|বন্ধ", low))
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

        if re.search(r"(?i)(?:beginner\s*mode.*(?:on|off)|বিগিনার\s*মোড\s*(?:চালু|বন্ধ))", low):
            en_flag = not bool(re.search(r"(?i)\boff\b|disable|বন্ধ", low))
            summary = f"Beginner mode -> {'ON' if en_flag else 'OFF'}?"
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent="user_toggle_beginner",
                summary_text=summary, parameters={"enabled": en_flag},
                lang=lang, quota=quota, now_utc=now_utc,
            )

        if re.search(r"(?i)(?:change\s*language|switch\s*to\s*(?:bengali|bangla|english)|ভাষা\s*বদলা|ইংরেজি\s*করো|বাংলা\s*করো)", low):
            target_l = "en" if re.search(r"(?i)english|ইংরেজি", low) else "bn"
            summary = f"ভাষা পরিবর্তন করে {target_l.upper()} করা হবে। নিশ্চিত?" if lang == "bn" else f"Switch language to {target_l.upper()}?"
            return await self._build_confirmation(
                user_id=user_id, surface=surface, intent="user_change_language",
                summary_text=summary, parameters={"language": target_l},
                lang=lang, quota=quota, now_utc=now_utc,
            )

        # 5. Category notifications toggle
        if re.search(r"(?i)(?:notification|notif|নোটিফিকেশন).*(?:on|off|stop|start|চালু|বন্ধ)", low):
            en_flag = not bool(re.search(r"(?i)\boff\b|stop|disable|বন্ধ", low))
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
        if re.search(r"(?i)(?:clear\s+(?:my\s+)?profile|delete\s+saved\s+(?:budget|points)|প্রোফাইল\s*মুছ)", low):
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
        lim_m = re.search(r"(?i)(?:set|change)\s+(free|premium)\s+(?:daily\s+)?limit\s+(?:to\s+)?(\d+)", low)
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
                    await self.notifier.bot.send_message(chat_id=uid, text=msg, parse_mode="HTML")
                    t_sent[trig_key] = today_s
                    await self.db.update_advisor_watch_trigger(
                        int(w["id"]),
                        trigger_state=t_sent,
                        last_alerted_reward_usdt=cur_rew,
                    )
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
                    await self.notifier.bot.send_message(chat_id=uid, text=msg, parse_mode="HTML")
                    sent_map[key] = True
                    await self.db.update_advisor_my_event_reminders(int(it["id"]), sent_map)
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
            lines = [f"• {escape(e.short_title_bn if lang == 'bn' else e.short_title_en)} — {escape(e.reward_basis_text(lang))}" for e in top]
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
