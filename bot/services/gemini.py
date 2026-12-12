"""Guarded optional Gemini API advisor for parsing drafts, BN drafts, and admin error explanations.

Non-negotiable guardrails:
- OFF by default (only active when GEMINI_API_KEY is set in environment).
- NEVER fetches web pages, NEVER evades blocks/WAF, NEVER computes leaderboard numbers/math.
- Secret + PII redaction BEFORE sending any text to Gemini; API key sent in header (never URL).
- Low temperature (0.1), structured JSON output, strict Pydantic schema validation.
- Timeout + retry cap (max 1) + bounded TTL cache; failure NEVER blocks checker or publishing.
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
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field, ValidationError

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
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_TG_USER_ID_RE = re.compile(r"\b(?:user_id|chat_id|telegram_id)\s*[=:]\s*\d{5,15}\b", re.IGNORECASE)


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
class GeminiErrorExplanation:
    summary_bn: str
    likely_cause_bn: str
    suggested_check_bn: str
    label_en: str = AI_LABEL_EN
    label_bn: str = AI_LABEL_BN


def _normalize_number_token(num_str: str) -> str:
    cleaned = num_str.replace(",", "").strip()
    if "." in cleaned:
        cleaned = cleaned.rstrip("0").rstrip(".")
    return cleaned or "0"


def _extract_normalized_numbers(text: str) -> set[str]:
    return {_normalize_number_token(m.group(0)) for m in _NUMBER_RE.finditer(text or "")}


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


class GeminiAdvisor:
    """Optional guarded Gemini API helper (OFF unless GEMINI_API_KEY is configured)."""

    def __init__(
        self,
        api_key: str = "",
        *,
        model: str = "gemini-2.5-flash",
        redactor: ErrorSecretRedactor | None = None,
        db: Any | None = None,
        timeout: float = 15.0,
        max_retries: int = 1,
        cache_ttl: float = 1800.0,
        max_cache_entries: int = 256,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self._model = (model or "gemini-2.5-flash").strip()
        self._redactor = redactor or ErrorSecretRedactor(
            [self._api_key] if self._api_key else ()
        )
        self._db = db
        self._timeout = timeout
        self._max_retries = max(0, min(max_retries, 1))
        self._cache_ttl = cache_ttl
        self._max_cache_entries = max_cache_entries
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
        )

    @property
    def enabled(self) -> bool:
        return bool(self._api_key)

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

    async def _call_json(
        self, task_name: str, system_instruction: str, user_prompt: str
    ) -> dict[str, Any] | None:
        if not self.enabled:
            return None

        safe_prompt = self.sanitize_for_gemini(user_prompt)[:6000]
        cache_key = hashlib.sha256(
            f"{task_name}|{self._model}|{safe_prompt}".encode("utf-8")
        ).hexdigest()
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached and now < cached[0]:
            return dict(cached[1])

        payload = {
            "systemInstruction": {"parts": [{"text": system_instruction}]},
            "contents": [{"role": "user", "parts": [{"text": safe_prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "maxOutputTokens": 700,
                "responseMimeType": "application/json",
            },
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self._api_key,
        }

        url = self._endpoint_url()
        for attempt in range(self._max_retries + 1):
            try:
                resp = await self._client.post(url, json=payload, headers=headers)
                if resp.status_code in (429, 503) and attempt < self._max_retries:
                    await asyncio.sleep(0.5)
                    continue
                if resp.status_code != 200:
                    logger.warning(
                        "Gemini %s returned HTTP %d (non-blocking)",
                        task_name,
                        resp.status_code,
                    )
                    return None
                data = resp.json()
                candidates = data.get("candidates") or []
                if not candidates:
                    return None
                parts = (candidates[0].get("content") or {}).get("parts") or []
                if not parts:
                    return None
                raw_text = str(parts[0].get("text") or "").strip()
                parsed = json.loads(raw_text)
                if not isinstance(parsed, dict):
                    return None
                if len(self._cache) >= self._max_cache_entries:
                    self._cache.clear()
                self._cache[cache_key] = (now + self._cache_ttl, parsed)
                return dict(parsed)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Gemini %s failed (non-blocking): %s",
                    task_name,
                    self._redactor.redact(str(exc)),
                )
                return None
        return None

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
        raw = await self._call_json("classify_announcement", sys_prompt, user_prompt)
        if not raw:
            return None
        try:
            validated = _ClassifySchema.model_validate(raw)
        except ValidationError:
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
            "extract_draft_fields",
            sys_prompt,
            f"Event type: {event_type}\n\n{source_text[:3500]}",
        )
        if not raw:
            return None
        try:
            validated = _FieldDraftSchema.model_validate(raw)
        except ValidationError:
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
            "draft_bn_translation",
            sys_prompt,
            f"title: {title_en}\nshort_title: {short_en}\nhow_to_join:\n{how_en[:2000]}",
        )
        if not raw:
            return None
        try:
            validated = _BengaliDraftSchema.model_validate(raw)
        except ValidationError:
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
            "explain_error_bn",
            sys_prompt,
            json.dumps(safe_payload, ensure_ascii=False),
        )
        if not raw:
            return None
        try:
            validated = _ErrorExplainSchema.model_validate(raw)
        except ValidationError:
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
