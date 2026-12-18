"""Official Binance Announcement checker & deterministic event parsers (§4, §5.1A)."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from typing import Any

from bot.checkers.http_client import OfficialBinanceClient
from bot.services.events import (
    EventCandidate,
    EventService,
    is_event_already_ended,
    is_official_binance_url,
    is_past_retention_window,
    parse_money_amount_and_token,
)

logger = logging.getLogger(__name__)

# Official Binance CMS endpoints
CMS_LIST_URL = (
    "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"
)
CMS_DETAIL_URL = (
    "https://www.binance.com/bapi/composite/v1/public/cms/article/detail/query"
)
ANNOUNCEMENT_BASE_URL = "https://www.binance.com/en/support/announcement/detail/"

# Catalog IDs on Binance Announcements (live-verified):
# 93 = Latest Activities, 49 = Latest Binance News (carries RWA Earn / Wallet DeFi),
# 48 = New Cryptocurrency Listing
CATALOG_IDS = (93, 49, 48)
CATALOG_PAGES: tuple[tuple[int, int], ...] = (
    (93, 5),  # up to 100 latest activities (pageSize=20 max on Binance CMS)
    (49, 4),  # up to 80 latest news (includes RWA Earn / Binance Wallet DeFi launches)
    (48, 2),  # up to 40 latest listings
)

# Date patterns commonly found in official Binance announcements
ISO_UTC_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})(?::\d{2})?\s*(?:\(?UTC\)?)?"
)
PERIOD_RANGE_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)\s*(?:\(?UTC\)?)?\s*"
    r"(?:to|-|–|—|until)\s*"
    r"(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)\s*(?:\(?UTC\)?)?",
    re.IGNORECASE,
)
DATE_ONLY_RANGE_RE = re.compile(
    r"\b(\d{4}[-/]\d{2}[-/]\d{2})\s*(?:to|-|–|—|until)\s*(\d{4}[-/]\d{2}[-/]\d{2})\b",
    re.IGNORECASE,
)
_MONTH_MAP: dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_MONTH_PAT = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)
_NAMED_RANGE_MDY_RE = re.compile(
    rf"\b({_MONTH_PAT})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s*(\d{{4}}))?\s*"
    rf"(?:to|-|–|—|until)\s*"
    rf"({_MONTH_PAT})\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s*(\d{{4}})\b",
    re.IGNORECASE,
)
_NAMED_RANGE_DMY_RE = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_PAT})(?:\s+(\d{{4}}))?\s*"
    rf"(?:to|-|–|—|until)\s*"
    rf"(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_PAT})\s+(\d{{4}})\b",
    re.IGNORECASE,
)
_DEFI_EQUAL_SHARE_RE = re.compile(
    r"(?:"
    r"\bequally\s+(?:share[ds]?|split|divided|distributed)\b"
    r"|\bequal\s+(?:share|split)\b"
    r"|\b(?:shared?|split)\s+equally\b"
    r"|\bevenly\s+(?:split|shared|distributed|divided)\b"
    r"|\bevery(?:one|[\s-]+eligible[^\n.]{0,40})\s+(?:gets?|receives?)\s+(?:an?\s+)?equal\s+share\b"
    r"|সবার\s+জন্য\s+সমান\s+ভাগ"
    r")",
    re.IGNORECASE,
)
_DEFI_PROPORTIONAL_RE = re.compile(
    r"\b(?:proportional(?:ly)?|pro[\s-]?rata|based\s+on\s+(?:your\s+)?(?:deposit|subscription|stake|tvl|amount))\b",
    re.IGNORECASE,
)
_DEFI_APR_BOOST_RE = re.compile(
    r"\b(?:apr\s+boost|apy\s+boost|bonus\s+apr|bonus\s+apy|extra\s+apr|extra\s+apy|boosted\s+(?:apr|apy|yield))\b",
    re.IGNORECASE,
)
_CAMPAIGN_ID_URL_RE = re.compile(
    r"https://(?:www\.|web3\.)binance\.com/[^\s\"'<>]*(?:campaignId|activityId)=([A-Za-z0-9_-]{3,40})[^\s\"'<>]*",
    re.IGNORECASE,
)
PAIR_RE = re.compile(r"\b([A-Z0-9]{2,12}/(?:USDT|USDC|BTC|BNB|FDUSD|ETH|TRY|EUR))\b")
POOL_RE = re.compile(
    r"(?:(?:prize|reward)\s+pool(?:\s+of)?|total\s+rewards?(?:\s+of)?|share(?:\s+up\s+to)?|total(?:\s+of)?|rewards?\s+of)\s*(?:[:\-]\s*)?"
    r"(?:up\s+to\s+)?(?:a\s+total\s+(?:prize|reward)\s+pool\s+of\s+)?\$?([0-9][0-9,]*(?:\.[0-9]+)?)\s+([A-Za-z][A-Za-z0-9]{1,12})\b",
    re.IGNORECASE,
)
_INVALID_POOL_TOKENS = frozenset(
    {
        "K",
        "M",
        "B",
        "WORTH",
        "IN",
        "OF",
        "TO",
        "UP",
        "THE",
        "TOKEN",
        "TOKENS",
        "REWARD",
        "REWARDS",
        "VOUCHER",
        "VOUCHERS",
        "EQUIVALENT",
        "PRIZE",
        "POOL",
        "AND",
        "OR",
        "PER",
        "EACH",
        "FOR",
        "SHARE",
        "TOTAL",
        "DAILY",
        "WEEKLY",
        "MONTHLY",
        "ANNUAL",
        "BOOSTED",
        "PROPORTIONAL",
    }
)
SEASON_RE = re.compile(r"Season\s+(\d+)", re.IGNORECASE)
MIN_VOL_RE = re.compile(
    r"(?:minimum(?:\s+trading)?\s+volume(?:\s+of\b|:)?|at\s+least)\s*"
    r"(\$?[0-9][0-9,]*(?:\.[0-9]+)?\s*(?:USD|USDT|USDC|BUSD)(?:\s+equivalent)?)",
    re.IGNORECASE,
)


def _strip_html(raw: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", raw, flags=re.IGNORECASE)
    text = re.sub(r"</(?:p|div|li|tr|h[1-6])>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<t[dh][^>]*>", " | ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _clean_cms_text(raw: str) -> str:
    text = html.unescape(raw)
    text = text.replace("\u00a0", " ").replace("\u200b", "").replace("\ufeff", "")
    text = text.replace("%suffixOrigin%", "binance.com").replace("%locale%", "en")
    return text


def _walk_cms_ast(node: Any) -> str:
    """Walk Binance CMS rich-text AST JSON ({"node":"root","child":[...]}) into clean text."""
    if isinstance(node, str):
        return _clean_cms_text(node)
    if isinstance(node, list):
        return "".join(_walk_cms_ast(item) for item in node)
    if not isinstance(node, dict):
        return ""
    ntype = str(node.get("node") or "").lower()
    tag = str(node.get("tag") or "").lower()
    if ntype == "text":
        return _clean_cms_text(str(node.get("text") or ""))
    children = node.get("child") or node.get("children") or []
    inner = "".join(_walk_cms_ast(c) for c in children)
    if tag in ("td", "th"):
        return inner.strip().replace("\n", " ") + " | "
    if tag == "tr":
        return inner.strip() + "\n"
    if tag == "br":
        return "\n"
    if tag in ("p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "thead", "tbody", "blockquote", "section"):
        return "\n" + inner.strip() + "\n"
    if ntype in ("p", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
        return "\n" + inner.strip() + "\n"
    return inner


def _extract_body_text(detail_payload: dict[str, Any]) -> str:
    """Extract plain text from Binance CMS article detail JSON (AST JSON string, dict, or HTML)."""
    raw_body = detail_payload.get("body")
    if isinstance(raw_body, str) and raw_body.strip():
        stripped = raw_body.strip()
        if stripped.startswith("{") and '"node"' in stripped[:120]:
            try:
                ast_obj = json.loads(stripped)
                text = _walk_cms_ast(ast_obj)
                text = re.sub(r"[ \t]+", " ", text)
                text = re.sub(r" *\n *", "\n", text)
                text = re.sub(r"\n{3,}", "\n\n", text)
                return text.strip()
            except ValueError:
                pass
        return _strip_html(_clean_cms_text(stripped))
    if isinstance(raw_body, dict):
        text = _walk_cms_ast(raw_body)
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r" *\n *", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()
    if "bodyJson" in detail_payload:
        bj = detail_payload["bodyJson"]
        if isinstance(bj, str) and bj.strip().startswith("{"):
            try:
                bj = json.loads(bj)
            except ValueError:
                pass
        text = _walk_cms_ast(bj)
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r" *\n *", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()
    return ""


def parse_utc_datetime(text: str) -> datetime | None:
    cleaned = text.strip().replace("(UTC)", "").replace("UTC", "").replace("/", "-").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _extract_defi_date_ranges(body: str) -> list[tuple[datetime, datetime]]:
    """Extract all valid UTC date ranges from DeFi announcements (ISO timestamps, date-only, named months)."""
    ranges: list[tuple[datetime, datetime]] = []
    for s_str, e_str in PERIOD_RANGE_RE.findall(body):
        s_dt = parse_utc_datetime(s_str)
        e_dt = parse_utc_datetime(e_str)
        if s_dt and e_dt and s_dt < e_dt:
            ranges.append((s_dt, e_dt))

    for s_date, e_date in DATE_ONLY_RANGE_RE.findall(body):
        s_dt = parse_utc_datetime(f"{s_date} 00:00:00")
        e_dt = parse_utc_datetime(f"{e_date} 23:59:59")
        if s_dt and e_dt and s_dt < e_dt:
            ranges.append((s_dt, e_dt))

    for m in _NAMED_RANGE_MDY_RE.finditer(body):
        m1, d1, y1, m2, d2, y2 = m.groups()
        try:
            yr2 = int(y2)
            yr1 = int(y1) if y1 else yr2
            s_dt = datetime(yr1, _MONTH_MAP[m1.lower()], int(d1), 0, 0, 0, tzinfo=timezone.utc)
            e_dt = datetime(yr2, _MONTH_MAP[m2.lower()], int(d2), 23, 59, 59, tzinfo=timezone.utc)
            if s_dt < e_dt:
                ranges.append((s_dt, e_dt))
        except (ValueError, KeyError):
            continue

    for m in _NAMED_RANGE_DMY_RE.finditer(body):
        d1, m1, y1, d2, m2, y2 = m.groups()
        try:
            yr2 = int(y2)
            yr1 = int(y1) if y1 else yr2
            s_dt = datetime(yr1, _MONTH_MAP[m1.lower()], int(d1), 0, 0, 0, tzinfo=timezone.utc)
            e_dt = datetime(yr2, _MONTH_MAP[m2.lower()], int(d2), 23, 59, 59, tzinfo=timezone.utc)
            if s_dt < e_dt:
                ranges.append((s_dt, e_dt))
        except (ValueError, KeyError):
            continue

    return ranges


def detect_defi_reward_mechanic(text: str) -> tuple[bool, str]:
    """Detect DeFi reward distribution mechanic strictly from announcement terms (never assume equal-share).

    Precedence:
      1. equal_share (explicit equal split wording only)
      2. apr_boost (explicit boosted APR / APY — even if daily pool is distributed proportionally)
      3. proportional (explicit pro-rata / proportional wording)
      4. unknown
    """
    if not text:
        return False, "unknown"
    if _DEFI_EQUAL_SHARE_RE.search(text):
        return True, "equal_share"
    if _DEFI_APR_BOOST_RE.search(text):
        return False, "apr_boost"
    if _DEFI_PROPORTIONAL_RE.search(text):
        return False, "proportional"
    return False, "unknown"


_GARBAGE_REDEMPTION_LOCK_RE = re.compile(
    r"(?:"
    r"redemption\s+rules\s*,?\s*and\s+risk\s+disclosures"
    r"|fees\s*,\s*(?:risks\s*,\s*and\s+redemption\s+rules|redemption\s+rules)"
    r"|according\s+to\s+each\s+pool'?s\s+terms"
    r"|subject\s+to\s+(?:the\s+)?terms\s+of\s+each\s+pool"
    r"|subject\s+to\s+each\s+pool'?s\s+terms"
    r"|underlying\s+assets\s*,\s*(?:expected\s+apy|yield\s+sources)"
    r"|may\s+still\s+have\s+redemption\s+processing\s+periods"
    r")",
    re.IGNORECASE,
)
_CONCRETE_DURATION_OR_RULE_RE = re.compile(
    r"(?:"
    r"\b\d+(?:\s*[-–—]\s*\d+)?[\s-]*(?:hours?|hrs?|days?|weeks?|months?)\b"
    r"|\bT\+\d+\b"
    r"|\b(?:instant|anytime|at\s+any\s+time|no\s+lock(?:-?up)?|flexible(?:\s+redemption)?)\b"
    r")",
    re.IGNORECASE,
)


def _is_garbage_redemption_or_lock(raw: str | None) -> bool:
    """Return True if a candidate lock/redemption string is generic intro/disclaimer prose."""
    if not raw:
        return True
    cleaned = re.sub(r"\s+", " ", str(raw)).strip(" .,;:")
    if len(cleaned) < 4:
        return True
    if _GARBAGE_REDEMPTION_LOCK_RE.search(cleaned):
        return True
    if not _CONCRETE_DURATION_OR_RULE_RE.search(cleaned):
        return True
    return False


def _extract_real_lock_period(text: str) -> str | None:
    """Extract a concrete lock/hold period (must specify duration or concrete hold rule, never disclaimer prose)."""
    if not text:
        return None
    patterns = (
        r"(?:lock(?:-?up)?\s+period|hold\s+period)\s*[:\-]?\s*([^\n.;]{3,100})",
        r"(\b\d+(?:\s*[-–—]\s*\d+)?[- ]?(?:hour|day|week|month)s?\s+(?:lock(?:-?up)?|hold(?:\s+period)?))",
        r"(hold\s+(?:the\s+)?receipt\s+tokens?\s+(?:for\s+)?(?:at\s+least\s+)?[^\n.;]{3,80})",
        r"(?:max(?:imum)?\s+duration)\s*[:\-]?\s*(\d+\s*(?:hours?|days?|weeks?|months?))",
    )
    for pat in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            cand = (m.group(1) if m.lastindex else m.group(0)).strip(" .,;:")
            if not _is_garbage_redemption_or_lock(cand):
                return cand
    return None


def _extract_real_redemption_rules(text: str) -> str | None:
    """Extract concrete redemption processing/waiting rules (never intro fragments like 'redemption rules, and risk disclosures.')."""
    if not text:
        return None
    patterns = (
        r"(?:redemption(?:\s+rules|\s+period|\s+time|\s+waiting\s+period)?|redeem(?:ed|ing)?)\s*[:\-]?\s*([^\n.]{4,140})",
        r"(settlement\s*[:\-]?\s*T\+\d+(?:\s*/\s*T\+\d+)*[^\n.]{0,60})",
    )
    for pat in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            full_s = m.group(0).strip(" .,;:")
            inner_s = (m.group(1) if m.lastindex else full_s).strip(" .,;:")
            if _GARBAGE_REDEMPTION_LOCK_RE.search(full_s):
                continue
            cand = inner_s if _CONCRETE_DURATION_OR_RULE_RE.search(inner_s) else full_s
            if not _is_garbage_redemption_or_lock(cand):
                return cand
    return None


_SESSION_HDR_RE = re.compile(
    r"^\s*(?:[-•*]\s*)?(?:(Session|Promotion|Vault|Pool|Phase|Strategy)\s*([A-Z]\b|\d+\b)?\s*[:\-–—]\s*(.+?))$",
    re.IGNORECASE,
)
_SESSION_INLINE_MIN_RE = re.compile(
    r"(?:>=|≥|min(?:imum)?(?:\s+deposit|\s+subscription)?(?:\s+of)?\s*[:\-]?|at\s+least|subscribe|deposit\s*[:\-]?)\s*"
    r"(?:>=|≥|at\s+least\s+)?\$?([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:USDC|USDT|BNB|ETH|BTC|FDUSD|USD1|XAUT))\b",
    re.IGNORECASE,
)
_SESSION_REWARD_RE = re.compile(
    r"(?:"
    r"(\$[0-9][0-9,]*(?:\.[0-9]+)?\s*(?:in\s+)?(?:USDC|USDT|BNB|ETH|BTC|USD|FDUSD|[A-Z]{2,8}))\b"
    r"|(?:reward(?:s|\s+pool)?|pool|share(?:\s+of)?|prize)\s*(?:of|:)?\s*(\$?[0-9][0-9,]*(?:\.[0-9]+)?\s*(?:in\s+)?(?:USDC|USDT|BNB|ETH|BTC|USD|FDUSD|[A-Z]{2,8}))\b"
    r"|(\$?[0-9][0-9,]*(?:\.[0-9]+)?\s*(?:in\s+)?(?:USDC|USDT|BNB|ETH|BTC|USD|FDUSD|[A-Z]{2,8}))\s+(?:total\s+)?(?:reward(?:\s+pool)?|pool|prize|bonus)\b"
    r"|(?:/|\|)\s*(\$?[0-9][0-9,]*(?:\.[0-9]+)?\s*(?:in\s+)?(?:USDC|USDT|BNB|ETH|BTC|USD|FDUSD|[A-Z]{2,8}))\b"
    r")",
    re.IGNORECASE,
)
_SESSION_CAP_PREFIX_RE = re.compile(
    r"(?:cap|limit|max(?:imum)?\s*(?:deposit|subscription|cap)?)\s*(?:of|:)?\s*$",
    re.IGNORECASE,
)


def _clean_reward_pool_str(raw: str) -> str:
    cleaned = re.sub(r"\s+in\s+", " ", raw.strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _parse_single_defi_session_block(name: str, block_text: str) -> dict[str, Any]:
    """Parse verified per-session/per-vault fields strictly from one DeFi session text block."""
    min_m = _SESSION_INLINE_MIN_RE.search(block_text)
    min_deposit = re.sub(r"\s+", " ", min_m.group(1).strip()) if min_m else None
    _, dep_tok = parse_money_amount_and_token(min_deposit) if min_deposit else (None, None)

    reward_pool: str | None = None
    for rm in _SESSION_REWARD_RE.finditer(block_text):
        cand_r = rm.group(1) or rm.group(2) or rm.group(3) or rm.group(4)
        if not cand_r:
            continue
        prefix_ctx = block_text[max(0, rm.start() - 28) : rm.start()]
        if _SESSION_CAP_PREFIX_RE.search(prefix_ctx):
            continue
        cleaned_r = _clean_reward_pool_str(cand_r)
        # Skip if it's literally the minimum deposit amount (e.g. "100 USDC")
        if min_deposit and cleaned_r.lstrip("$").lower() == min_deposit.lower():
            continue
        amt_r, tok_r = parse_money_amount_and_token(cleaned_r)
        if amt_r is not None and amt_r > 0 and tok_r and tok_r not in _INVALID_POOL_TOKENS:
            reward_pool = cleaned_r
            break

    apy_m = re.search(r"(~?\d+(?:\.\d+)?%\s*(?:APY|APR))", block_text, re.IGNORECASE)
    lock_period = _extract_real_lock_period(block_text)
    redemption_rules = _extract_real_redemption_rules(block_text)
    receipt_m = re.search(r"\b(nFXCF|nOPAL|PPLUS|XGLD|bAI|ctDefi[A-Z]+|sUSDe|st[A-Z]{2,6})\b", block_text)
    s_ranges = _extract_defi_date_ranges(block_text)
    is_eq, mech = detect_defi_reward_mechanic(block_text)

    protos = [
        p
        for p in ("Ember", "Bitwise", "Plume", "BlackOpal", "FALX", "NestVault", "Concrete", "Pharos", "Unitas", "RWAlpha", "Venus", "Lista", "Pendle", "Morpho")
        if re.search(rf"\b{p}\b", f"{name} {block_text}", re.IGNORECASE)
    ]

    session: dict[str, Any] = {
        "name": name.strip(),
        "protocol": " + ".join(protos[:3]) if protos else None,
        "deposit_token": dep_tok,
        "min_deposit": min_deposit,
        "reward_pool": reward_pool,
        "apy": apy_m.group(1).strip() if apy_m else None,
        "lock_period": lock_period,
        "redemption_rules": redemption_rules,
        "receipt_token_symbol": receipt_m.group(1) if receipt_m else None,
        "is_equal_share": is_eq,
        "reward_mechanic": mech,
        "start_at": min(r[0] for r in s_ranges).strftime("%Y-%m-%dT%H:%M:%SZ") if s_ranges else None,
        "end_at": max(r[1] for r in s_ranges).strftime("%Y-%m-%dT%H:%M:%SZ") if s_ranges else None,
    }
    return session


def _parse_defi_sessions(title: str, body: str) -> list[dict[str, Any]]:
    """Parse per-session / per-vault sections from multi-vault DeFi announcements (e.g. RWA Earn)."""
    _ = title
    lines = body.splitlines()
    blocks: list[tuple[str, list[str]]] = []

    # 1. Explicit Session / Vault / Pool section headings
    cur_name: str | None = None
    cur_lines: list[str] = []
    for raw_ln in lines:
        ln = raw_ln.strip()
        if not ln:
            continue
        if re.match(r"^(?:terms\s*&?\s*conditions|risk\s+warning|disclaimer|how\s+to\s+(?:participate|subscribe)|notes?)\s*:?$", ln, re.IGNORECASE):
            if cur_name is not None:
                blocks.append((cur_name, cur_lines))
                cur_name = None
                cur_lines = []
            continue
        hm = _SESSION_HDR_RE.match(ln)
        if hm:
            kind_lbl = hm.group(1).capitalize()
            num_lbl = hm.group(2)
            rest = hm.group(3).strip()
            # Never treat "Promotion Period: ..." / "Promotion Rules: ..." as a DeFi session block
            if kind_lbl == "Promotion" and not num_lbl:
                if cur_name is not None:
                    cur_lines.append(ln)
                continue
            # Split inline details after first comma/semicolon/pipe/colon if present on same line
            hdr_part = rest
            tail_part = ""
            m_split = re.match(r"^([^|:;]+?)\s*(?:[|:;]|(?=\b(?:min|>=|≥|deposit|subscribe)\b))(.*)$", rest, re.IGNORECASE)
            if m_split and m_split.group(2).strip():
                hdr_part = m_split.group(1).strip(" -–—")
                tail_part = m_split.group(2).strip(" |:;-–—")
            if cur_name is not None:
                blocks.append((cur_name, cur_lines))
            full_name = f"{kind_lbl} {num_lbl}: {hdr_part}" if num_lbl else f"{kind_lbl}: {hdr_part}"
            cur_name = full_name
            cur_lines = [tail_part] if tail_part else []
        elif cur_name is not None:
            cur_lines.append(ln)
    if cur_name is not None:
        blocks.append((cur_name, cur_lines))

    sessions: list[dict[str, Any]] = []
    if blocks:
        for b_name, b_lines in blocks:
            sess = _parse_single_defi_session_block(b_name, "\n".join([b_name, *b_lines]))
            if sess["min_deposit"] or sess["reward_pool"] or sess["apy"] or sess["receipt_token_symbol"]:
                sessions.append(sess)
        if sessions:
            return sessions

    # 2. Pipe-delimited multi-vault table rows (e.g. "Ember + Bitwise | >=100 USDC | 300,000 USDC")
    for idx_r, raw_ln in enumerate(lines, start=1):
        ln = raw_ln.strip()
        if "|" not in ln:
            continue
        cells = [c.strip() for c in ln.split("|") if c.strip()]
        if len(cells) < 2:
            continue
        if re.match(r"^(?:session|vault|protocol|product|name)$", cells[0], re.IGNORECASE):
            continue
        row_text = " | ".join(cells)
        if _SESSION_INLINE_MIN_RE.search(row_text) and _SESSION_REWARD_RE.search(row_text):
            sess = _parse_single_defi_session_block(f"Session {len(sessions) + 1}: {cells[0]}", row_text)
            sessions.append(sess)

    return sessions


_NON_DEFI_TITLE_EXCLUSIONS = (
    "wallet maintenance",
    "performs wallet maintenance",
    "discontinue support",
    "system upgrade",
    "reward distribution system upgrade",
    "gacha",
    "tokenized stocks",
    "xstocks",
    "hodler airdrops",
    "delist",
    "quiz to earn",
    "agentic wallet experience",
    "on-chain trade & win",
    "legends assemble",
    "predict lol",
)

_DEFI_STRONG_SIGNALS = (
    "rwa earn",
    "rwa season",
    "nestvault",
    "nfxcf",
    "nopal",
    "yield+",
    "binance wallet defi",
    "defi vault",
    "defi event",
    "structured credit",
)

_DEFI_WALLET_CUES = ("binance wallet", "web3 wallet", "web3", "defi")
_DEFI_ACTION_CUES = (
    "vault",
    "rwa",
    "receipt token",
    "deposit",
    "subscribe",
    "subscription",
    "apy",
    "apr",
    "yield",
    "usdc",
    "usdt",
    "plume",
    "ember",
    "concrete",
    "pharos",
    "stake",
)


_PRE_TGE_SIGNAL_RE = re.compile(
    r"\bpre[- ]?(?:tge|token\s+generation\s+event)\b", re.IGNORECASE
)
_SAME_DAY_TIME_RANGE_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})\s+(\d{1,2}:\d{2})(?::(\d{2}))?\s*(?:\(?UTC\)?)?\s*"
    r"(?:to|-|–|—|until)\s*"
    r"(\d{1,2}:\d{2})(?::(\d{2}))?\s*(?:\(?UTC\)?)?",
    re.IGNORECASE,
)
_PRE_TGE_PROJECT_TICKER_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9]+(?:\s+[A-Z][A-Za-z0-9]+){0,2})\s*\(([A-Z][A-Z0-9]{1,12})\)",
)
_PRE_TGE_SKIP_PROJECTS = frozenset(
    {
        "binance", "binance wallet", "web3", "exclusive", "pre-tge", "pre tge",
        "booster", "campaign", "token generation event", "utc", "bnb", "usd",
    }
)
_PRE_TGE_RAISE_RE = re.compile(
    r"(?:total\s+raise(?:\s+amount)?|target\s+raise|fundraising\s+goal|raise(?:\s+up\s+to)?)\s*[:\-]?\s*"
    r"\$?([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:USD|USDT|USDC)?\s*(?:worth\s+of\s+|in\s+)?(BNB|USDT|USDC)?",
    re.IGNORECASE,
)
_PRE_TGE_TOTAL_TOKENS_RE = re.compile(
    r"(?:total\s+token(?:\s+amount|\s+allocation|\s+supply\s+for\s+pre[- ]?tge)?|"
    r"pre[- ]?tge\s+allocation|subscription\s+allocation)\s*[:\-]?\s*"
    r"([0-9][0-9,]*(?:\.[0-9]+)?)\s+([A-Z][A-Z0-9]{1,12})\b",
    re.IGNORECASE,
)
_PRE_TGE_CAP_RE = re.compile(
    r"(?:cap\s+per\s+(?:binance\s+wallet\s+)?user|per[- ]user\s+cap|"
    r"max(?:imum)?\s+(?:commit(?:ment)?|subscription|deposit)\s+(?:per\s+user|cap)?|"
    r"up\s+to)\s*[:\-]?\s*([0-9]+(?:\.[0-9]+)?)\s*(BNB)\b",
    re.IGNORECASE,
)
_PRE_TGE_PRO_RATA_RE = re.compile(
    r"\b(?:pro[- ]?rata|proportional(?:ly)?\s+to\s+(?:the\s+)?(?:total\s+)?BNB\s+(?:committed|deposited|subscribed)|"
    r"allocated\s+proportionally)\b",
    re.IGNORECASE,
)
_PRE_TGE_REFUND_RE = re.compile(
    r"\b(?:unused|unallocated|excess|remaining)\s+BNB\b[^\n.]{0,80}\b(?:refund(?:ed)?|return(?:ed)?)\b"
    r"|\b(?:refund(?:ed)?|return(?:ed)?)\b[^\n.]{0,60}\b(?:unused|unallocated|excess)\s+BNB\b",
    re.IGNORECASE,
)
_PRE_TGE_LOCK_RE = re.compile(
    r"(?:tokens?\s+(?:will\s+be\s+|are\s+)?(?:locked|non[- ]?tradable|not\s+(?:immediately\s+)?tradable)|"
    r"cannot\s+be\s+traded\s+immediately|lock[- ]?up\s+period|vesting)[^\n.]{0,160}",
    re.IGNORECASE,
)
_PRE_TGE_CLAIM_RE = re.compile(
    r"(?:claim(?:ing)?\s+(?:info|time|period|starts?|opens?|tokens?)|"
    r"tokens?\s+(?:will\s+be\s+)?(?:credited|distributed|claimable))[^\n.]{0,160}",
    re.IGNORECASE,
)
_PRE_TGE_ALLOC_COMMITTED_RE = re.compile(
    r"(?:total\s+(?:BNB\s+)?(?:committed|subscribed|deposited)|final\s+(?:BNB\s+)?committed)\s*[:\-]?\s*"
    r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*BNB\b",
    re.IGNORECASE,
)
_PRE_TGE_ALLOC_OVERSUB_RE = re.compile(
    r"(?:oversubscribed(?:\s+by)?|oversubscription(?:\s+rate)?)\s*[:\-]?\s*"
    r"([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:x|%))",
    re.IGNORECASE,
)
_PRE_TGE_ALLOC_PARTICIPANTS_RE = re.compile(
    r"(?:total\s+(?:pre[- ]?tge\s+)?participants|participating\s+users)\s*[:\-]?\s*([0-9][0-9,]*)",
    re.IGNORECASE,
)


def _has_pre_tge_signal(title: str, body: str) -> bool:
    t_low = title.lower()
    b_low = body.lower()
    combined = f"{t_low} {b_low}"
    if not _PRE_TGE_SIGNAL_RE.search(combined):
        return False
    if "alpha points" in t_low and not any(
        k in combined for k in ("binance wallet", "web3", "bnb", "commit", "subscription cap", "total raise")
    ):
        return False
    return any(
        k in combined
        for k in ("binance wallet", "web3", "bnb", "subscribe", "commit", "total raise", "pre-tge", "pre-token generation")
    )


def has_dual_booster_and_pre_tge(title: str, body: str) -> bool:
    """Return True when ONE Binance announcement bundles BOTH Booster Campaign AND Pre-TGE."""
    combined = f"{title}\n{body}".lower()
    has_booster = "booster" in combined and any(
        k in combined for k in ("binance wallet", "web3", "quest", "task", "campaign", "program", "airdrop")
    )
    return has_booster and _has_pre_tge_signal(title, body)


def _split_booster_and_pre_tge_sections(body: str) -> tuple[str, str]:
    """Split a combined Booster + Pre-TGE announcement into (booster_text, pre_tge_text) cleanly."""
    lines = body.splitlines()
    booster_lines: list[str] = []
    pre_tge_lines: list[str] = []
    shared_lines: list[str] = []
    current = "shared"

    for ln in lines:
        s = ln.strip()
        low = s.lower()
        is_heading = (
            bool(s)
            and len(s) <= 110
            and (
                s.endswith(":")
                or bool(re.match(r"^(?:#+\s*|\d+[.)]\s*|part\s+\d+|section\s+\d+|how\s+to\s+participate|key\s+details)", low))
                or (
                    ("pre-tge" in low or "pre-token generation" in low or "booster" in low)
                    and len(s.split()) <= 14
                )
            )
        )
        if is_heading:
            has_p = bool(_PRE_TGE_SIGNAL_RE.search(low)) or "subscription details" in low or "commit period" in low
            has_b = "booster" in low
            if has_p and not has_b:
                current = "pre_tge"
            elif has_b and not has_p:
                current = "booster"
            elif any(k in low for k in ("terms & conditions", "terms and conditions", "disclaimer", "note:")):
                current = "shared"
        if current == "pre_tge":
            pre_tge_lines.append(ln)
        elif current == "booster":
            booster_lines.append(ln)
        else:
            shared_lines.append(ln)

    b_text = "\n".join(booster_lines).strip()
    p_text = "\n".join(pre_tge_lines).strip()
    return (b_text or body), (p_text or body)


def _extract_pre_tge_window(text: str) -> tuple[datetime | None, datetime | None]:
    """Extract (commit_start_utc, commit_end_utc) from Pre-TGE section text."""
    m_full = PERIOD_RANGE_RE.search(text)
    if m_full:
        s_dt = parse_utc_datetime(m_full.group(1))
        e_dt = parse_utc_datetime(m_full.group(2))
        if s_dt and e_dt and s_dt < e_dt:
            return s_dt, e_dt
    m_same = _SAME_DAY_TIME_RANGE_RE.search(text)
    if m_same:
        d_part = m_same.group(1)
        s_hm = m_same.group(2)
        s_sec = m_same.group(3)
        e_hm = m_same.group(4)
        e_sec = m_same.group(5)
        s_dt = parse_utc_datetime(f"{d_part} {s_hm}" + (f":{s_sec}" if s_sec else ""))
        e_dt = parse_utc_datetime(f"{d_part} {e_hm}" + (f":{e_sec}" if e_sec else ""))
        if s_dt and e_dt and s_dt < e_dt:
            return s_dt, e_dt
    ranges = _extract_defi_date_ranges(text)
    if ranges:
        return ranges[0]
    return None, None


def _extract_pre_tge_project_and_token(title: str, body: str) -> tuple[str, str | None]:
    """Extract clean (project_name, token_symbol) e.g. ('Pieverse', 'PIEVERSE')."""
    for src_txt in (title, body[:1200]):
        for m in _PRE_TGE_PROJECT_TICKER_RE.finditer(src_txt):
            proj = m.group(1).strip()
            tok = m.group(2).strip().upper()
            if tok in ("UTC", "BNB", "USD", "USDT", "USDC", "TGE", "APR", "APY"):
                continue
            proj_clean = re.sub(
                r"^(?:Introducing|Binance\s+Wallet(?:\s+Launches)?|Exclusive|Launch(?:ing|es)?|With|Join|Participate\s+in)\s+",
                "",
                proj,
                flags=re.IGNORECASE,
            ).strip()
            if proj_clean and proj_clean.lower() not in _PRE_TGE_SKIP_PROJECTS:
                return proj_clean, tok

    p_m = re.search(r"(?:Project|Token)\s+Name\s*[:\-]\s*([A-Za-z0-9][A-Za-z0-9 \-]{1,36})", body, re.IGNORECASE)
    t_m = re.search(r"(?:Token\s+)?(?:Symbol|Ticker)\s*[:\-]\s*\$?([A-Z][A-Z0-9]{1,12})\b", body, re.IGNORECASE)
    proj_val = p_m.group(1).strip() if p_m else ""
    tok_val = t_m.group(1).strip().upper() if t_m else None
    if proj_val:
        return proj_val, tok_val
    t_clean = re.sub(
        r"^(?:Introducing|Binance\s+Wallet(?:\s+Exclusive|\s+Launches)?|Exclusive)\s+",
        "",
        title,
        flags=re.IGNORECASE,
    )
    t_clean = re.split(
        r"\b(?:Pre[- ]?TGE|Pre[- ]?Token|Booster|Campaign|in\s+Binance)\b",
        t_clean,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0].strip(" :—–-()")
    return (t_clean or title[:32].strip()), tok_val


def parse_pre_tge_fields(
    title: str,
    section_body: str,
    full_body: str,
) -> dict[str, Any]:
    """Parse all verified Web3 Pre-TGE fields from official announcement text (never invents missing fields)."""
    project, token = _extract_pre_tge_project_and_token(title, f"{section_body}\n{full_body}")
    commit_start, commit_end = _extract_pre_tge_window(section_body)
    if (commit_start is None or commit_end is None) and section_body == full_body:
        commit_start, commit_end = _extract_pre_tge_window(full_body)

    total_raise_usd: str | None = None
    raise_asset: str | None = None
    total_raise_text: str | None = None
    m_raise = _PRE_TGE_RAISE_RE.search(section_body) or _PRE_TGE_RAISE_RE.search(full_body)
    if m_raise:
        amt_str = m_raise.group(1).strip()
        asset = (m_raise.group(2) or "BNB").strip().upper()
        total_raise_usd = f"${amt_str}"
        raise_asset = asset
        total_raise_text = f"${amt_str} in {asset}"

    total_tokens_text: str | None = None
    total_tokens_amount: Decimal | None = None
    m_tok = _PRE_TGE_TOTAL_TOKENS_RE.search(section_body) or _PRE_TGE_TOTAL_TOKENS_RE.search(full_body)
    if m_tok:
        tok_num_s = m_tok.group(1).strip()
        tok_sym = m_tok.group(2).strip().upper()
        if tok_sym not in _INVALID_POOL_TOKENS:
            if not token:
                token = tok_sym
            total_tokens_text = f"{tok_num_s} {tok_sym}"
            try:
                total_tokens_amount = Decimal(tok_num_s.replace(",", ""))
            except InvalidOperation:
                total_tokens_amount = None
    elif token:
        m_tok2 = re.search(
            rf"([0-9][0-9,]*(?:\.[0-9]+)?)\s+{re.escape(token)}\b",
            section_body,
            re.IGNORECASE,
        )
        if m_tok2:
            total_tokens_text = f"{m_tok2.group(1)} {token}"
            try:
                total_tokens_amount = Decimal(m_tok2.group(1).replace(",", ""))
            except InvalidOperation:
                total_tokens_amount = None

    per_user_cap: str | None = None
    m_cap = _PRE_TGE_CAP_RE.search(section_body) or _PRE_TGE_CAP_RE.search(full_body)
    if m_cap:
        per_user_cap = f"{m_cap.group(1).strip()} {m_cap.group(2).strip().upper()}"

    is_pro_rata = bool(_PRE_TGE_PRO_RATA_RE.search(section_body) or _PRE_TGE_PRO_RATA_RE.search(full_body))
    unused_bnb_refund = bool(_PRE_TGE_REFUND_RE.search(section_body) or _PRE_TGE_REFUND_RE.search(full_body))

    thresh_m = re.search(
        r"(?:at\s+least|>=?|minimum\s+of|require[sd]?\s+|threshold\s*[:\-]?\s*)?(\d{1,4})\+?\s*(?:Binance\s+)?Alpha\s+Points",
        section_body,
        re.IGNORECASE,
    ) or re.search(
        r"(?:at\s+least|>=?|minimum\s+of|require[sd]?\s+|threshold\s*[:\-]?\s*)?(\d{1,4})\+?\s*(?:Binance\s+)?Alpha\s+Points",
        full_body,
        re.IGNORECASE,
    )
    alpha_pts_num = int(thresh_m.group(1)) if thresh_m else None
    alpha_threshold = f"{alpha_pts_num}+" if alpha_pts_num is not None else None

    lock_m = _PRE_TGE_LOCK_RE.search(section_body) or _PRE_TGE_LOCK_RE.search(full_body)
    lock_text = lock_m.group(0).strip() if lock_m else None
    tokens_locked = bool(lock_m) or bool(
        re.search(r"\b(?:locked|non[- ]?tradable|not\s+tradable)\b", section_body, re.IGNORECASE)
    )

    claim_m = _PRE_TGE_CLAIM_RE.search(section_body) or _PRE_TGE_CLAIM_RE.search(full_body)
    claim_info = claim_m.group(0).strip() if claim_m else None
    tge_m = re.search(r"(?:TGE(?:\s+date)?|listing\s+time)\s*[:\-]\s*([^\n.]{4,80})", section_body, re.IGNORECASE)
    tge_date = tge_m.group(1).strip() if tge_m else None

    alloc_committed_m = _PRE_TGE_ALLOC_COMMITTED_RE.search(section_body) or _PRE_TGE_ALLOC_COMMITTED_RE.search(full_body)
    alloc_oversub_m = _PRE_TGE_ALLOC_OVERSUB_RE.search(section_body) or _PRE_TGE_ALLOC_OVERSUB_RE.search(full_body)
    alloc_part_m = _PRE_TGE_ALLOC_PARTICIPANTS_RE.search(section_body) or _PRE_TGE_ALLOC_PARTICIPANTS_RE.search(full_body)
    allocation_result: dict[str, Any] | None = None
    if alloc_committed_m or alloc_oversub_m:
        committed_bnb = f"{alloc_committed_m.group(1).strip()} BNB" if alloc_committed_m else None
        oversub = alloc_oversub_m.group(1).strip() if alloc_oversub_m else None
        participants_s = alloc_part_m.group(1).strip() if alloc_part_m else None
        res_sig = f"{committed_bnb or ''}|{oversub or ''}|{participants_s or ''}"
        allocation_result = {
            "total_committed_bnb": committed_bnb,
            "oversubscription": oversub,
            "total_participants": participants_s,
            "result_hash": hashlib.sha256(res_sig.encode("utf-8")).hexdigest()[:16],
        }

    return {
        "project": project,
        "token": token,
        "commit_start_at": commit_start,
        "commit_end_at": commit_end,
        "total_raise_usd": total_raise_usd,
        "raise_asset": raise_asset,
        "total_raise_text": total_raise_text,
        "total_tokens_text": total_tokens_text,
        "total_tokens_amount": total_tokens_amount,
        "per_user_cap": per_user_cap,
        "allocation_rule": "pro_rata" if is_pro_rata else None,
        "unused_bnb_refund": unused_bnb_refund,
        "alpha_points_threshold": alpha_pts_num,
        "alpha_threshold": alpha_threshold,
        "tokens_locked": tokens_locked,
        "vesting": lock_text,
        "claim_info": claim_info,
        "tge_date": tge_date,
        "allocation_result": allocation_result,
    }


def classify_announcement(title: str, body: str) -> str | None:
    """Classify an official Binance announcement strictly into our 5 types (§3, §4)."""
    t_low = title.lower()
    b_low = body.lower()
    combined = f"{t_low} {b_low}"

    # 1. Spot Trading Tournament (Internal)
    if (
        "spot trading tournament" in t_low
        or ("spot" in t_low and "tournament" in t_low)
        or ("team" in t_low and "trading tournament" in t_low and "spot" in b_low)
    ):
        return "spot_tournament"

    # 2. Alpha Trading Competition (Alpha)
    if (
        "alpha trading competition" in t_low
        or ("binance alpha" in t_low and "trading competition" in t_low)
        or ("alpha" in t_low and "trading competition" in t_low)
    ):
        return "alpha_trading"

    # 3. Booster Campaign (Web3 — when dual Booster+Pre-TGE, parse_announcement_to_candidates splits BOTH!)
    if "booster" in t_low and any(
        k in combined for k in ("binance wallet", "web3", "pre-tge", "alpha points", "campaign", "airdrop")
    ):
        return "booster"

    # 3B. Web3 Pre-TGE (Web3 — Pre-TGE / Pre-Token Generation Event ONLY, strictly separate from Booster)
    if _PRE_TGE_SIGNAL_RE.search(t_low) and "booster" not in t_low and _has_pre_tge_signal(title, body):
        return "pre_tge"
    if not body and _PRE_TGE_SIGNAL_RE.search(t_low) and "alpha points" not in t_low:
        return "pre_tge"

    # 4. Alpha Points Events (Alpha): Airdrop / TGE / Pre-TGE / Alpha Box / Claim
    if (
        "alpha points" in t_low
        or "alpha box" in t_low
        or (
            "binance alpha" in t_low
            and any(k in t_low for k in ("airdrop", "tge", "pre-tge", "claim"))
        )
        or (
            "binance alpha" in combined
            and "alpha points" in b_low
            and "trading competition" not in t_low
        )
    ):
        return "alpha_points"

    # Body-level pure Pre-TGE (when title omitted 'Pre-TGE' but body has Pre-TGE + commit/BNB cap)
    if body and _has_pre_tge_signal(title, body) and "booster" not in combined:
        return "pre_tge"

    # Exclusions to prevent CEX Simple Earn / maintenance / listing / gacha false positives
    if any(excl in t_low for excl in _NON_DEFI_TITLE_EXCLUSIONS):
        return None
    if "binance will add" in t_low and "on earn" in t_low:
        return None
    if ("simple earn" in combined or "flexible products" in t_low or "locked products" in t_low) and not any(
        k in combined for k in ("binance wallet", "web3", "rwa earn", "defi", "vault", "receipt token")
    ):
        return None

    # 5. DeFi Event (Web3): layered detection (strong signals OR Wallet/Web3/DeFi + deposit/vault cues)
    if any(sig in combined for sig in _DEFI_STRONG_SIGNALS):
        return "defi"

    has_wallet_or_defi = any(w in combined for w in _DEFI_WALLET_CUES)
    if has_wallet_or_defi:
        if not body:
            # Title-only pre-filter: require explicit DeFi/deposit/yield/protocol cue in title
            if any(c in t_low for c in _DEFI_ACTION_CUES) or ("earn" in t_low and "binance wallet" in t_low):
                return "defi"
        else:
            # Full-body classification: require at least 2 distinct DeFi deposit/vault cues
            cue_hits = sum(1 for c in _DEFI_ACTION_CUES if c in combined)
            if cue_hits >= 2:
                return "defi"

    return None


def _extract_prize_pool(title: str, body: str) -> tuple[str, Decimal | None, str | None]:
    """Extract stated prize pool amount + real token symbol (never abbreviated fiat like '$200K Worth')."""
    for source_text in (title, body):
        for m in POOL_RE.finditer(source_text):
            amt_str = m.group(1)
            tok_str = m.group(2).upper()
            if tok_str in _INVALID_POOL_TOKENS:
                continue
            prize_pool_text = f"{amt_str} {tok_str}"
            amt, tok = parse_money_amount_and_token(prize_pool_text)
            if amt is not None and amt > 0 and tok:
                return prize_pool_text, amt, tok
    return "", None, None


def _fmt_plain_decimal(value: Decimal) -> str:
    """Format Decimal as plain fixed-point string with zero scientific notation (never '4E+4')."""
    if value == value.to_integral_value():
        return f"{int(value):,}"
    s = format(value.normalize(), "f")
    if "." in s:
        whole, frac = s.split(".", 1)
        frac = frac.rstrip("0")
        return f"{int(whole):,}.{frac}" if frac else f"{int(whole):,}"
    return f"{int(s):,}"


def _parse_spot_rank_table(body: str, prize_token: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse main rank table rows and sprint rounds from Spot Tournament text (§4A).

    Supports both plain-text layouts and real live Binance CMS multi-column tables
    (e.g. '1st Place | 4 BNB |', '201st - 1,000th Places | An equal split of 160 BNB |',
    and multi-column Sprint Reward tables where each column is a Round).
    """
    rank_rows: list[dict[str, Any]] = []
    sprint_rounds: list[dict[str, Any]] = []
    tok = re.escape(prize_token)

    line_patterns = [
        re.compile(
            rf"^\s*(?:rank\s*)?([0-9][0-9,]*(?:st|nd|rd|th)?(?:\s*[-–—to]+\s*[0-9][0-9,]*(?:st|nd|rd|th)?)?)"
            rf"(?:\s+places?)?\s*[:|\-–—]\s*"
            rf"(?:(?:an?\s+)?(equal\s+split(?:\s+of)?|share\*?(?:\s+of)?)\s+)?([0-9][0-9,]*(?:\.[0-9]+)?)\s*{tok}\b(.*)$",
            re.IGNORECASE,
        ),
        re.compile(
            rf"^\s*(all\s+remaining\s+eligible(?:\s+participants)?|remaining\s+eligible)\s*[:|\-–—]\s*"
            rf"(?:(?:an?\s+)?(proportional\s+share\*?(?:\s+of)?|equal\s+split(?:\s+of)?)\s+)?([0-9][0-9,]*(?:\.[0-9]+)?)\s*{tok}\b(.*)$",
            re.IGNORECASE,
        ),
    ]

    sprint_inline_re = re.compile(
        rf"(Sprint\s+Round\s+\d+|Round\s+\d+)\s*(?:\(([^)]+)\)|:\s*([^:]+?))?\s*[:|\-–—]\s*"
        rf".*?([0-9][0-9,]*(?:\.[0-9]+)?)\s*{tok}\b(.*)$",
        re.IGNORECASE,
    )
    sprint_col_hdr_re = re.compile(
        r"(Round\s+\d+)(?:\s+Statistical\s+Period)?\s*[:\-]?\s*([^|]+)",
        re.IGNORECASE,
    )
    token_amt_re = re.compile(rf"([0-9][0-9,]*(?:\.[0-9]+)?)\s*{tok}\b", re.IGNORECASE)

    in_sprint_section = False
    sprint_col_headers: list[tuple[str, str]] = []
    sprint_col_totals: list[Decimal] = []
    sprint_col_details: list[list[str]] = []

    for raw_line in body.splitlines():
        line = raw_line.strip(" •-*")
        if not line:
            continue
        if re.match(r"^(?:promotion\s+rules|terms\s*&?\s*conditions|reward\s+distribution)\s*:?", line, re.IGNORECASE):
            break
        if re.match(
            r"^(?:[\d.]+\s*)?(?:main\s+reward|general\s+leaderboard|overall\s+reward|leaderboard\s+reward\s+structure|main\s+competition\s+reward)",
            line,
            re.IGNORECASE,
        ):
            in_sprint_section = False
            continue
        if re.match(
            r"^(?:[\d.]+\s*)?(?:sprint\s+reward\s+structure|sprint\s+rewards?\s*:|sprint\s+round\s+rewards?)",
            line,
            re.IGNORECASE,
        ) or (
            in_sprint_section is False
            and re.search(r"\bsprint\s+reward\s+structure\b|\bsprint\s+rewards?\s*:", line, re.IGNORECASE)
        ):
            in_sprint_section = True

        if in_sprint_section:
            # Multi-column CMS Sprint table header:
            # "Rankings ... | Round 1 Statistical Period: ... | Round 2 Statistical Period: ... |"
            if "|" in line and re.search(r"Round\s+\d+", line, re.IGNORECASE) and not token_amt_re.search(line):
                cells = [c.strip() for c in line.split("|") if c.strip()]
                found_hdrs: list[tuple[str, str]] = []
                for cell in cells:
                    hm = sprint_col_hdr_re.search(cell)
                    if hm:
                        found_hdrs.append((hm.group(1).strip(), hm.group(2).strip()))
                if found_hdrs:
                    sprint_col_headers = found_hdrs
                    sprint_col_totals = [Decimal("0") for _ in found_hdrs]
                    sprint_col_details = [[] for _ in found_hdrs]
                    continue

            # Multi-column CMS Sprint table data row: "1st Place | 2 BNB | 2 BNB |"
            if sprint_col_headers and "|" in line:
                cells = [c.strip() for c in line.split("|") if c.strip()]
                if len(cells) >= 1 + len(sprint_col_headers):
                    rank_lbl = cells[0]
                    parsed_row_amts: list[Decimal] = []
                    for col_idx in range(len(sprint_col_headers)):
                        am = token_amt_re.search(cells[col_idx + 1])
                        if am:
                            try:
                                parsed_row_amts.append(Decimal(am.group(1).replace(",", "")))
                            except InvalidOperation:
                                break
                    if len(parsed_row_amts) == len(sprint_col_headers):
                        for col_idx, val in enumerate(parsed_row_amts):
                            sprint_col_totals[col_idx] += val
                            sprint_col_details[col_idx].append(f"{rank_lbl}: {_fmt_plain_decimal(val)} {prize_token}")
                        continue

            sm = sprint_inline_re.search(line)
            if sm:
                round_name = sm.group(1).strip()
                period = (sm.group(2) or sm.group(3) or "").strip()
                amt = sm.group(4).replace(",", "")
                extra_note = (sm.group(5) or "").strip(" ,.;")
                sprint_rounds.append(
                    {
                        "round": round_name,
                        "period": period,
                        "reward": f"{amt} {prize_token}" + (f" ({extra_note})" if extra_note else ""),
                        "amount": amt,
                        "token": prize_token,
                    }
                )
                continue
            continue

        for pat in line_patterns:
            m = pat.match(line)
            if m:
                rng = m.group(1).strip()
                mode = (m.group(2) or "").strip().rstrip("*")
                amt = m.group(3).replace(",", "")
                tail = (m.group(4) or "").strip(" ,.;|")
                note_parts = [p for p in (mode, tail) if p]
                rank_rows.append(
                    {
                        "rank_range": rng,
                        "reward": f"{amt} {prize_token}",
                        "amount": amt,
                        "token": prize_token,
                        "note": "; ".join(note_parts),
                    }
                )
                break

    if sprint_col_headers and any(t_val > 0 for t_val in sprint_col_totals):
        for (r_name, r_period), total_val, details in zip(
            sprint_col_headers, sprint_col_totals, sprint_col_details
        ):
            raw_amt = format(total_val.normalize(), "f")
            if "." in raw_amt:
                raw_amt = raw_amt.rstrip("0").rstrip(".")
            pretty_amt = _fmt_plain_decimal(total_val)
            sprint_rounds.append(
                {
                    "round": f"Sprint {r_name}",
                    "period": r_period,
                    "reward": f"{pretty_amt} {prize_token} (Top {len(details)}: {', '.join(details[:3])}{'...' if len(details) > 3 else ''})",
                    "amount": raw_amt,
                    "token": prize_token,
                }
            )

    return rank_rows, sprint_rounds


_EARLY_BIRD_DAY_CELL_RE = re.compile(
    r"^("
    r"Days?\s+\d+(?:\s*[-–—]\s*(?:Days?\s+)?\d+|\s*\+|\s+(?:onwards|and\s+after))?"
    r"|After\s+Days?\s+\d+"
    r"|Thereafter"
    r"|Remaining\s+days?"
    r"|Rest\s+of\s+(?:the\s+)?(?:round|campaign|event|period)"
    r")$",
    re.IGNORECASE,
)
_EARLY_BIRD_INLINE_RE = re.compile(
    r"("
    r"Days?\s+\d+(?:\s*[-–—]\s*(?:Days?\s+)?\d+|\s*\+|\s+(?:onwards|and\s+after))?"
    r"|After\s+Days?\s+\d+"
    r"|Thereafter"
    r"|Remaining\s+days?"
    r"|Rest\s+of\s+(?:the\s+)?(?:round|campaign|event|period)"
    r")\s*[:|\-–—]\s*([0-9]+(?:\.[0-9]+)?x)\b",
    re.IGNORECASE,
)
_EARLY_BIRD_SECTION_HINT_RE = re.compile(
    r"(?:early[\s-]*bird(?:\s+boost)?(?:\s+multiplier)?|volume\s+(?:count\s+)?multiplier|trading\s+volume\s+multiplier|multiplier\s+schedule)",
    re.IGNORECASE,
)


def _extract_early_bird_raw_section(body: str) -> str | None:
    """Extract raw Early Bird / volume multiplier section text when announcement mentions a schedule."""
    lines = [ln.strip() for ln in body.splitlines()]
    for idx, ln in enumerate(lines):
        if not ln:
            continue
        if _EARLY_BIRD_SECTION_HINT_RE.search(ln):
            # Collect heading line plus up to 5 subsequent non-empty relevant lines (max 320 chars)
            snippet: list[str] = [ln]
            for nxt in lines[idx + 1 : idx + 7]:
                if not nxt:
                    if len(snippet) >= 2:
                        break
                    continue
                if re.match(r"^(?:notes?|terms\s*&?\s*conditions|how\s+to|reward\s+distribution|disclaimer)\b", nxt, re.IGNORECASE):
                    break
                snippet.append(nxt)
                if sum(len(s) for s in snippet) >= 280:
                    break
            raw = "\n".join(snippet).strip()
            if len(raw) > 320:
                raw = raw[:317].rstrip() + "..."
            return raw
    return None


def _parse_early_bird_table(body: str) -> list[dict[str, str]]:
    """Parse ALL Early Bird Boost multiplier steps directly from THIS announcement (§4B).

    Supports:
      - Pipe-delimited CMS tables ('Day 1 | ... | 2.0x |', 'Thereafter | ... | 1.0x |')
      - Inline spans ('Day 1-2: 2.0x', 'Day 3-4: 1.75x', 'Day 7: 1.25x', 'Thereafter: 1.0x', 'Day 8+: 1.0x')
    Never invents or interpolates missing steps.
    """
    rows: list[dict[str, str]] = []
    seen_days: set[str] = set()
    # 1. Line-by-line 3-column or pipe-delimited table rows
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "|" in line:
            cells = [c.strip() for c in line.split("|") if c.strip()]
            if len(cells) >= 2:
                dm = _EARLY_BIRD_DAY_CELL_RE.match(cells[0])
                if dm:
                    mult_m = re.search(r"([0-9]+(?:\.[0-9]+)?x)\b", cells[-1], re.IGNORECASE)
                    if mult_m:
                        day_label = re.sub(r"\s+", " ", dm.group(1).strip())
                        mult = mult_m.group(1).lower()
                        if day_label.lower() not in seen_days:
                            seen_days.add(day_label.lower())
                            rows.append({"day": day_label, "multiplier": mult})
                        continue
    if rows:
        return rows
    # 2. Inline pattern: "Day 1: 2.0x", "Day 1-2: 2.0x", "Day 3-4: 1.75x", "Thereafter: 1.0x", "Day 8+: 1.0x"
    for m in _EARLY_BIRD_INLINE_RE.finditer(body):
        day_label = re.sub(r"\s+", " ", m.group(1).strip())
        mult = m.group(2).lower()
        if day_label.lower() not in seen_days:
            seen_days.add(day_label.lower())
            rows.append({"day": day_label, "multiplier": mult})
    return rows


_MONTH_DATE_RE = re.compile(
    r"\b(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*(?:\s+\d{4})?"
    r"|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2}(?:,?\s+\d{4})?)\b",
    re.IGNORECASE,
)


def _normalize_multiplier_str(raw: str) -> str:
    """Normalize '2.0x' -> '2x', '1.20x' -> '1.2x', '1.0x' -> '1x'."""
    s = raw.strip().lower()
    if s.endswith("x"):
        num_part = s[:-1]
        try:
            dec = Decimal(num_part)
            if dec == dec.to_integral_value():
                return f"{int(dec)}x"
            cleaned = format(dec.normalize(), "f").rstrip("0").rstrip(".")
            return f"{cleaned}x"
        except InvalidOperation:
            pass
    return s


def _extract_alpha_claim_deadline(
    body: str, claim_text: str | None
) -> tuple[str | None, int | None, str | None]:
    """Extract structured claim deadline from Alpha announcement text (never invent).

    Returns (claim_deadline_at_iso, claim_window_days, claim_deadline_short_text).
    """
    search_pool = claim_text or ""
    if not search_pool:
        # Look for lines mentioning claim/reward availability/deadline
        claim_lines = [
            ln.strip()
            for ln in body.splitlines()
            if re.search(r"claim|available|distribut", ln, re.IGNORECASE)
        ]
        search_pool = "\n".join(claim_lines)
    if not search_pool:
        return None, None, None

    # 1. Explicit claim-by ISO datetime: "claim ... by/before 2027-01-05 13:00 (UTC)"
    #    Prefer explicit "claim ... before/by <date>" over "available before <date>"
    m_claim_iso = re.search(
        r"claim(?:able|ed)?[^\n.]{0,80}?(?:by|before|until)\s+(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2})(?::\d{2})?)?",
        search_pool,
        re.IGNORECASE,
    )
    if m_claim_iso:
        d_str = m_claim_iso.group(1)
        t_str = m_claim_iso.group(2) or "23:59"
        dt = parse_utc_datetime(f"{d_str} {t_str}")
        if dt is not None:
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), None, None

    # 2. Explicit claim-by date like "claim by 5 Jan 2027" / "claim before Jan 5, 2027"
    m_claim_md = re.search(
        r"claim(?:able|ed)?[^\n.]{0,80}?(?:by|before|until)\s+([^\n.;]{3,32})",
        search_pool,
        re.IGNORECASE,
    )
    if m_claim_md:
        dm = _MONTH_DATE_RE.search(m_claim_md.group(1))
        if dm:
            raw_d = dm.group(1).strip()
            for fmt in ("%d %b %Y", "%d %B %Y", "%b %d %Y", "%B %d %Y", "%b %d, %Y", "%B %d, %Y"):
                try:
                    dt = datetime.strptime(raw_d, fmt).replace(hour=12, tzinfo=timezone.utc)
                    return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), None, None
                except ValueError:
                    continue
            return None, None, raw_d

    # 3. Relative claim window: "within 14 days"
    m_days = re.search(r"within\s+(\d{1,3})\s+days?", search_pool, re.IGNORECASE)
    if m_days:
        return None, int(m_days.group(1)), None

    # 4. General ISO date in claim sentence (e.g. "before 2027-01-05 13:00 UTC")
    m_any_iso = re.search(
        r"(?:before|by|until)\s+(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2})(?::\d{2})?)?",
        search_pool,
        re.IGNORECASE,
    )
    if m_any_iso:
        d_str = m_any_iso.group(1)
        t_str = m_any_iso.group(2) or "23:59"
        dt = parse_utc_datetime(f"{d_str} {t_str}")
        if dt is not None:
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), None, None

    return None, None, None


def _parse_alpha_standard_rules(title: str, body: str) -> dict[str, Any]:
    """Verify standard Alpha Trading rules directly from announcement text (never assume silently)."""
    combined = f"{title}\n{body}"
    rule_join_first = bool(
        re.search(
            r"(?:\[?\s*join(?:\s+now)?\s*\]?|click\s+(?:the\s+)?[\"'\[]?(?:join|participate|register)"
            r"|tap\s+[\"'\[]?join|register\s+(?:first|before|on\s+the\s+(?:event|activity|campaign)\s+page)"
            r"|confirm\s+(?:your\s+)?participation)",
            body,
            re.IGNORECASE,
        )
    )
    rule_purchases_only = bool(
        re.search(
            r"(?:purchases?\s+only|only\s+(?:cumulative\s+)?(?:purchases?|buy(?:ing)?)\s+(?:volume\s+)?(?:will\s+)?(?:be\s+)?count"
            r"|cumulative\s+purchase\s+volume|by\s+purchase\s+volume"
            r"|selling\s+(?:is\s+|volume\s+is\s+)?(?:excluded|not\s+counted)"
            r"|sells?\s+(?:are\s+)?(?:not\s+counted|excluded))",
            body,
            re.IGNORECASE,
        )
    )
    rule_alpha_wallet_only = bool(
        re.search(
            r"(?:binance\s+wallet(?:\s*\(keyless\))?|binance\s+alpha)",
            body,
            re.IGNORECASE,
        )
    )
    unparsed: list[str] = []
    if not rule_join_first:
        unparsed.append("join_first")
    if not rule_alpha_wallet_only:
        unparsed.append("alpha_wallet_only")
    if not rule_purchases_only:
        unparsed.append("purchases_only")
    _ = combined
    return {
        "rule_join_first": rule_join_first,
        "rule_alpha_wallet_only": rule_alpha_wallet_only,
        "rule_purchases_only": rule_purchases_only,
        "unparsed_rules": unparsed,
    }


def _extract_alpha_round_ranges(body: str) -> list[tuple[datetime, datetime]]:
    """Extract primary round Promotion Periods (ignoring 1-day Early Bird table rows)."""
    round_ranges: list[tuple[datetime, datetime]] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or re.match(r"^Day\s+\d+\b", line, re.IGNORECASE):
            continue
        if re.search(r"promotion\s+period|round\s*\d|1st|2nd|3rd", line, re.IGNORECASE):
            for s_str, e_str in PERIOD_RANGE_RE.findall(line):
                s_dt = parse_utc_datetime(s_str)
                e_dt = parse_utc_datetime(e_str)
                if s_dt and e_dt and s_dt < e_dt and (s_dt, e_dt) not in round_ranges:
                    round_ranges.append((s_dt, e_dt))
    if round_ranges:
        return round_ranges
    # Fallback: all parsed ranges longer than 36 hours (filters out daily multiplier rows)
    fallback: list[tuple[datetime, datetime]] = []
    for s_str, e_str in PERIOD_RANGE_RE.findall(body):
        s_dt = parse_utc_datetime(s_str)
        e_dt = parse_utc_datetime(e_str)
        if s_dt and e_dt and (e_dt - s_dt).total_seconds() > 36 * 3600:
            if (s_dt, e_dt) not in fallback:
                fallback.append((s_dt, e_dt))
    return fallback


_LANDING_URL_RE = re.compile(
    r"https://(?:www\.|web3\.)?binance\.com/[a-zA-Z0-9_-]+/"
    r"(?:activity/trading-competition/[A-Za-z0-9._-]+|events/[A-Za-z0-9._-]+|earn/[A-Za-z0-9._-]+)"
    r"(?:\?[^\s\"'<>)]*)?",
    re.IGNORECASE,
)


def _walk_cms_links(node: Any, out: list[str]) -> None:
    if isinstance(node, list):
        for item in node:
            _walk_cms_links(item, out)
        return
    if not isinstance(node, dict):
        return
    for attr_key in ("attr", "attrs"):
        attrs = node.get(attr_key)
        if isinstance(attrs, dict):
            href = attrs.get("href")
            if isinstance(href, str) and href.strip():
                cleaned = _clean_cms_text(href.strip())
                if cleaned.startswith("/"):
                    cleaned = f"https://www.binance.com{cleaned}"
                out.append(cleaned)
    for child_key in ("child", "children"):
        children = node.get(child_key)
        if children:
            _walk_cms_links(children, out)


def _extract_landing_url(detail_payload: dict[str, Any], body_text: str = "") -> str | None:
    """Derive official campaign landing URL (e.g. /activity/trading-competition/<slug>) from CMS data."""
    links: list[str] = []
    raw_body = detail_payload.get("body")
    if isinstance(raw_body, str) and raw_body.strip():
        stripped = raw_body.strip()
        if stripped.startswith("{") and '"node"' in stripped[:120]:
            try:
                _walk_cms_links(json.loads(stripped), links)
            except ValueError:
                pass
        else:
            links.extend(_LANDING_URL_RE.findall(_clean_cms_text(stripped)))
    elif isinstance(raw_body, dict):
        _walk_cms_links(raw_body, links)

    if "bodyJson" in detail_payload:
        bj = detail_payload["bodyJson"]
        if isinstance(bj, str) and bj.strip().startswith("{"):
            try:
                bj = json.loads(bj)
            except ValueError:
                bj = None
        if bj is not None:
            _walk_cms_links(bj, links)

    if body_text:
        links.extend(_LANDING_URL_RE.findall(_clean_cms_text(body_text)))

    for cand in links:
        norm = cand.strip().rstrip(".,;)")
        if "/activity/trading-competition/" in norm.lower() and is_official_binance_url(norm):
            return norm
    for cand in links:
        norm = cand.strip().rstrip(".,;)")
        low = norm.lower()
        if ("/events/" in low or "/earn/" in low) and is_official_binance_url(norm):
            if not any(skip in low for skip in ("/support/", "/about", "/terms", "/faq")):
                return norm
    return None


_ALPHA_POINTS_EXCLUDED_TOKENS = _INVALID_POOL_TOKENS | frozenset(
    {
        "UTC",
        "TGE",
        "PRE",
        "APP",
        "FAQ",
        "KYC",
        "DEX",
        "CEX",
        "ALPHA",
        "POINTS",
        "PHASE",
        "CLAIM",
        "AIRDROP",
        "BINANCE",
        "HOURS",
        "HOUR",
        "MINUTES",
        "MINUTE",
        "USERS",
        "USER",
        "FIRST",
        "SECOND",
        "LAST",
        "SLOTS",
        "SLOT",
        "USD",
    }
)


def compute_alpha_estimated_slots(
    total_pool_amount: Decimal | str | None,
    per_user_amount: Decimal | str | None,
) -> int | None:
    """Pure Decimal floor(total_pool / per_user) estimate. Returns None if either is missing/invalid."""
    if total_pool_amount is None or per_user_amount is None:
        return None
    try:
        pool_d = (
            total_pool_amount
            if isinstance(total_pool_amount, Decimal)
            else Decimal(str(total_pool_amount).replace(",", "").strip())
        )
        per_d = (
            per_user_amount
            if isinstance(per_user_amount, Decimal)
            else Decimal(str(per_user_amount).replace(",", "").strip())
        )
    except (InvalidOperation, ValueError):
        return None
    if pool_d <= 0 or per_d <= 0 or pool_d < per_d:
        return None
    slots = int((pool_d / per_d).to_integral_value(rounding=ROUND_FLOOR))
    return slots if slots > 0 else None


def _extract_alpha_points_token(
    title: str, body: str, fallback_token: str | None = None
) -> str | None:
    """Extract Alpha Points airdrop/TGE token symbol deterministically without guessing."""
    if fallback_token and fallback_token.upper() not in _ALPHA_POINTS_EXCLUDED_TOKENS:
        return fallback_token.upper()
    # 1. Parenthetical ticker in title e.g. "ProjectX (XYZ)"
    for m in re.finditer(r"\(([A-Z0-9]{2,12})\)", title):
        cand = m.group(1).upper()
        if cand not in _ALPHA_POINTS_EXCLUDED_TOKENS:
            return cand
    # 2. Explicit "XYZ Alpha Points" / "Alpha Points Airdrop — XYZ" / "List XYZ" / "Claim 500 XYZ"
    for pat in (
        r"\b([A-Z0-9]{2,12})\s+(?:Alpha\s+Points|Airdrop|TGE|Token\s+Generation)\b",
        r"(?:Airdrop|TGE|Alpha\s+Box)\s*[—–\-:]\s*([A-Z0-9]{2,12})\b",
        r"(?:claim|receive|airdrop\s+of)\s+(?:an?\s+(?:airdrop\s+of\s+)?)?[0-9][0-9,]*(?:\.[0-9]+)?\s+([A-Z0-9]{2,12})\b",
    ):
        for src in (title, body):
            mm = re.search(pat, src)
            if mm:
                cand = mm.group(1).upper()
                if cand not in _ALPHA_POINTS_EXCLUDED_TOKENS and any(c.isalpha() for c in cand):
                    return cand
    return None


def _parse_alpha_points_details(
    title: str,
    body: str,
    parsed_ranges: list[tuple[datetime, datetime]],
    prize_pool_text: str,
    prize_amount: Decimal | None,
    prize_token: str | None,
) -> tuple[datetime | None, datetime | None, str, Decimal | None, str | None, dict[str, Any]]:
    """Deterministic parser for Binance Alpha Points Airdrop / TGE / Alpha Box announcements.

    Never invents threshold, cost_points, slots, per-user amount, or price.
    """
    # 1. Determine token symbol
    tok = _extract_alpha_points_token(title, body, fallback_token=prize_token)

    # 2. Extract explicit Total Pool vs Per-User Allocation separately (never conflate!)
    total_pool_dec: Decimal | None = None
    total_pool_text: str | None = None
    total_pool_patterns = (
        r"(?:total(?:\s+(?:airdrop|reward|prize|token))?\s+(?:pool|allocation|supply|rewards?)"
        r"|(?:airdrop|prize|reward)\s+pool)\s*(?:of\s*|is\s*|:\s*)?"
        r"([0-9][0-9,]*(?:\.[0-9]+)?)\s+([A-Za-z][A-Za-z0-9]{1,12})\b",
        r"total\s+of\s+([0-9][0-9,]*(?:\.[0-9]+)?)\s+([A-Za-z][A-Za-z0-9]{1,12})\s+(?:tokens?\s+)?(?:in\s+the\s+pool|will\s+be\s+distributed|for\s+(?:this|the)\s+(?:airdrop|tge|event))",
    )
    for src in (title, body):
        for pat in total_pool_patterns:
            m = re.search(pat, src, re.IGNORECASE)
            if m:
                cand_tok = m.group(2).upper()
                if cand_tok not in _ALPHA_POINTS_EXCLUDED_TOKENS:
                    try:
                        d_val = Decimal(m.group(1).replace(",", ""))
                        if d_val > 0:
                            total_pool_dec = d_val
                            tok = tok or cand_tok
                            total_pool_text = f"{_fmt_plain_decimal(d_val)} {cand_tok}"
                            break
                    except InvalidOperation:
                        pass
        if total_pool_dec is not None:
            break

    per_user_dec: Decimal | None = None
    per_user_text: str | None = None
    tok_pat = re.escape(tok) if tok else r"[A-Za-z][A-Za-z0-9]{1,12}"
    per_user_patterns = (
        rf"(?:claim|receive|get|entitled\s+to|eligible\s+(?:users?\s+)?(?:can\s+)?claim)\s+"
        rf"(?:an?\s+(?:airdrop\s+of\s+)?)?([0-9][0-9,]*(?:\.[0-9]+)?)\s+({tok_pat})\b",
        rf"([0-9][0-9,]*(?:\.[0-9]+)?)\s+({tok_pat})\s*(?:tokens?\s*)?(?:each|per\s+(?:eligible\s+)?(?:user|participant|claim|winner))",
        rf"(?:per[- ]?(?:user|claim)\s+(?:allocation|amount|reward)|allocation\s+per\s+(?:user|claim))\s*[:\-]?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s+({tok_pat})\b",
    )
    for pat in per_user_patterns:
        for m in re.finditer(pat, body, re.IGNORECASE):
            cand_tok = m.group(2).upper()
            if cand_tok in _ALPHA_POINTS_EXCLUDED_TOKENS:
                continue
            try:
                d_val = Decimal(m.group(1).replace(",", ""))
            except InvalidOperation:
                continue
            if d_val <= 0:
                continue
            # Do not accidentally grab total pool as per-user amount
            if total_pool_dec is not None and d_val == total_pool_dec:
                continue
            per_user_dec = d_val
            tok = tok or cand_tok
            per_user_text = f"{_fmt_plain_decimal(d_val)} {cand_tok}"
            break
        if per_user_dec is not None:
            break

    # Fall back to generic prize_pool_text ONLY if explicit total pool wasn't matched
    if total_pool_dec is None and prize_amount is not None and prize_token:
        if per_user_dec is None or prize_amount > per_user_dec:
            # Verify it actually came from a pool/share context (already guaranteed by POOL_RE)
            total_pool_dec = prize_amount
            total_pool_text = prize_pool_text
            tok = tok or prize_token

    estimated_slots = compute_alpha_estimated_slots(total_pool_dec, per_user_dec)

    # 3. Extract overall start_at / end_at and Phase 1 / Phase 2 schedule
    start_at: datetime | None = min(r[0] for r in parsed_ranges) if parsed_ranges else None
    end_at: datetime | None = max(r[1] for r in parsed_ranges) if parsed_ranges else None

    if start_at is None:
        m_open = re.search(
            r"(?:claim|airdrop|tge|trading|event)\s+(?:will\s+)?(?:opens?|starts?|begins?|launches?)"
            r"[^\n]{0,40}?(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)",
            body,
            re.IGNORECASE,
        ) or ISO_UTC_RE.search(body)
        if m_open:
            raw_ts = m_open.group(1) if len(m_open.groups()) == 1 else f"{m_open.group(1)} {m_open.group(2)}"
            start_at = parse_utc_datetime(raw_ts)

    confirm_m = re.search(
        r"(?:confirm|claim)[^\n.]{0,60}?within\s+(\d{1,3})\s*(hours?|days?)",
        body,
        re.IGNORECASE,
    )
    confirm_window: str | None = None
    confirm_hours: int | None = None
    if confirm_m:
        c_num = int(confirm_m.group(1))
        c_unit = confirm_m.group(2).lower()
        confirm_window = f"{c_num} {'hours' if c_unit.startswith('hour') else 'days'}"
        confirm_hours = c_num if c_unit.startswith("hour") else c_num * 24

    if start_at is not None and end_at is None:
        win_m = re.search(
            r"(?:claim\s+window|available\s+for|lasts?\s+for)\s*[:\-]?\s*(\d{1,3})\s*(hours?|days?)",
            body,
            re.IGNORECASE,
        )
        if win_m:
            w_num = int(win_m.group(1))
            w_hrs = w_num if win_m.group(2).lower().startswith("hour") else w_num * 24
            end_at = start_at + timedelta(hours=w_hrs)
        elif confirm_hours is not None:
            end_at = start_at + timedelta(hours=confirm_hours)

    # Parse Phase 1 & Phase 2 lines/clauses
    phase1_start_at: datetime | None = None
    phase1_end_at: datetime | None = None
    phase1_threshold: int | None = None
    phase2_start_at: datetime | None = None
    phase2_end_at: datetime | None = None
    phase2_threshold: int | None = None

    p1_clause_m = re.search(
        r"(?:Phase\s*1|First\s+Phase)[^\n]*(?:\n(?!(?:Phase\s*2|Second\s+Phase|\n))[^\n]*)?",
        body,
        re.IGNORECASE,
    )
    p2_clause_m = re.search(
        r"(?:Phase\s*2|Second\s+Phase)[^\n]*(?:\n(?!\n)[^\n]*)?",
        body,
        re.IGNORECASE,
    )

    thresh_re = re.compile(
        r"(?:(?:at\s+least|minimum(?:\s+of)?|threshold(?:\s+of|\s+drops?\s+to|\s+lowers?\s+to)?|≥|>=)\s*(\d{2,4})\+?"
        r"|(\d{2,4})\+)\s*(?:Binance\s+)?Alpha\s+Points",
        re.IGNORECASE,
    )

    if p1_clause_m:
        p1_txt = p1_clause_m.group(0)
        p1_rng = PERIOD_RANGE_RE.search(p1_txt)
        if p1_rng:
            phase1_start_at = parse_utc_datetime(p1_rng.group(1))
            phase1_end_at = parse_utc_datetime(p1_rng.group(2))
        else:
            p1_hrs = re.search(r"(?:first|for)\s+(\d{1,2})\s*hours?", p1_txt, re.IGNORECASE)
            if p1_hrs and start_at is not None:
                phase1_start_at = start_at
                phase1_end_at = start_at + timedelta(hours=int(p1_hrs.group(1)))
        p1_th = thresh_re.search(p1_txt)
        if p1_th:
            phase1_threshold = int(p1_th.group(1) or p1_th.group(2))

    if p2_clause_m:
        p2_txt = p2_clause_m.group(0)
        p2_rng = PERIOD_RANGE_RE.search(p2_txt)
        if p2_rng:
            phase2_start_at = parse_utc_datetime(p2_rng.group(1))
            phase2_end_at = parse_utc_datetime(p2_rng.group(2))
        else:
            p2_hrs = re.search(r"(?:last|remaining|for|next)\s+(\d{1,2})\s*hours?", p2_txt, re.IGNORECASE)
            if phase1_end_at is not None:
                phase2_start_at = phase1_end_at
                if p2_hrs:
                    phase2_end_at = phase1_end_at + timedelta(hours=int(p2_hrs.group(1)))
                elif end_at is not None and end_at > phase1_end_at:
                    phase2_end_at = end_at
        p2_th = thresh_re.search(p2_txt)
        if p2_th:
            phase2_threshold = int(p2_th.group(1) or p2_th.group(2))

    # Reconcile overall start_at / end_at with parsed phase boundaries
    if phase1_start_at is not None and (start_at is None or phase1_start_at < start_at):
        start_at = phase1_start_at
    if phase2_end_at is not None and (end_at is None or phase2_end_at > end_at):
        end_at = phase2_end_at
    elif phase1_end_at is not None and end_at is None:
        end_at = phase1_end_at

    # 4. Overall threshold, cost points (NEVER invent 15!), and drop rule
    thresh_m = thresh_re.search(body)
    threshold: int | None = (
        phase1_threshold
        if phase1_threshold is not None
        else (int(thresh_m.group(1) or thresh_m.group(2)) if thresh_m else None)
    )
    cost_m = re.search(
        r"(?:consume|consumes|consuming|cost|costs|spend|spends|spending|deduct|deducts|deducted)\s+"
        r"(\d{1,3})\s*(?:Binance\s+)?Alpha\s+Points",
        body,
        re.IGNORECASE,
    )
    cost_points: int | None = int(cost_m.group(1)) if cost_m else None

    drop_m = re.search(
        r"(?:threshold[^\n.]{0,100}?(?:drop|decrease|lower|reduce)[^\n.]{0,120}"
        r"|(?:drop|decrease)[^\n.]{0,120}(?:minute|hour)[^\n.]{0,80})",
        body,
        re.IGNORECASE,
    )
    drop_rule = drop_m.group(0).strip() if drop_m else None

    t_low = title.lower()
    kind = "Alpha Box" if "alpha box" in t_low else ("TGE" if "tge" in t_low else "Airdrop")

    claim_window_hours: int | None = None
    if start_at is not None and end_at is not None and end_at > start_at:
        claim_window_hours = int(round((end_at - start_at).total_seconds() / 3600))

    # Output prize_pool_text / amount / token for EventCandidate (never conflates per-user into total_pool_amount)
    out_pool_text = total_pool_text or per_user_text or prize_pool_text or ""
    out_pool_amount = total_pool_dec if total_pool_dec is not None else (per_user_dec if per_user_dec is not None else prize_amount)
    out_token = tok

    def _iso(dt: datetime | None) -> str | None:
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None

    def _dec_str(d: Decimal | None) -> str | None:
        if d is None:
            return None
        s = format(d.normalize(), "f")
        return s.rstrip("0").rstrip(".") if "." in s else s

    extra_en: dict[str, Any] = {
        "token": out_token,
        "event_kind": kind,
        "threshold": threshold,
        "cost_points": cost_points,
        "total_pool_amount": _dec_str(total_pool_dec),
        "total_pool_text": total_pool_text,
        "per_user_amount": _dec_str(per_user_dec),
        "per_user_text": per_user_text,
        "allocation": per_user_text or total_pool_text or None,
        "estimated_slots": estimated_slots,
        "phase1_start_at": _iso(phase1_start_at),
        "phase1_end_at": _iso(phase1_end_at),
        "phase1_threshold": phase1_threshold,
        "phase2_start_at": _iso(phase2_start_at),
        "phase2_end_at": _iso(phase2_end_at),
        "phase2_threshold": phase2_threshold,
        "has_two_phases": bool(phase2_start_at is not None or p2_clause_m is not None),
        "confirm_window": confirm_window,
        "claim_window_hours": claim_window_hours,
        "threshold_drop_rule": drop_rule,
    }
    return start_at, end_at, out_pool_text, out_pool_amount, out_token, extra_en


def parse_announcement_to_candidate(
    article_code: str,
    title: str,
    body: str,
    official_url: str | None = None,
    *,
    landing_url: str | None = None,
) -> EventCandidate | None:
    """Parse an official Binance announcement into an EventCandidate (or None if unrelated)."""
    event_type = classify_announcement(title, body)
    if event_type is None:
        return None

    url = official_url or f"{ANNOUNCEMENT_BASE_URL}{article_code}"

    # Extract promotion period(s)
    if event_type == "alpha_trading":
        parsed_ranges = _extract_alpha_round_ranges(body)
    elif event_type == "defi":
        parsed_ranges = _extract_defi_date_ranges(body)
    else:
        parsed_ranges = []
        for s_str, e_str in PERIOD_RANGE_RE.findall(body):
            s_dt = parse_utc_datetime(s_str)
            e_dt = parse_utc_datetime(e_str)
            if s_dt and e_dt and s_dt < e_dt:
                parsed_ranges.append((s_dt, e_dt))

    start_at: datetime | None = None
    end_at: datetime | None = None
    if parsed_ranges:
        start_at = (
            min(r[0] for r in parsed_ranges)
            if event_type in ("alpha_points", "defi")
            else parsed_ranges[0][0]
        )
        # For multi-round Alpha Trading, multi-phase Alpha Points, and multi-session DeFi, overall end is the last end
        end_at = (
            max(r[1] for r in parsed_ranges)
            if event_type in ("alpha_trading", "alpha_points", "defi")
            else parsed_ranges[0][1]
        )
    elif event_type not in ("defi", "alpha_points", "booster", "pre_tge"):
        return None

    # Extract prize pool (never parses '$200K Worth' as '200 K')
    prize_pool_text, prize_amount, prize_token = _extract_prize_pool(title, body)

    resolved_landing = landing_url
    if not resolved_landing and event_type in ("spot_tournament", "defi"):
        m_land = _LANDING_URL_RE.search(_clean_cms_text(body))
        if m_land and is_official_binance_url(m_land.group(0)):
            resolved_landing = m_land.group(0)

    short_title = title[:28].strip()

    if event_type == "spot_tournament":
        season_m = SEASON_RE.search(title) or SEASON_RE.search(body)
        season = f"Season {season_m.group(1)}" if season_m else None
        if season:
            short_title = f"Spot Tournament S{season_m.group(1)}"
        pairs = sorted(set(PAIR_RE.findall(body)))
        min_vol_m = MIN_VOL_RE.search(body)
        min_volume = min_vol_m.group(1).strip() if min_vol_m else None
        is_team = "team" in title.lower() or "top 10 teams" in body.lower()

        rank_table: list[dict[str, Any]] = []
        sprint_rounds: list[dict[str, Any]] = []
        if prize_token and not is_team:
            rank_table, sprint_rounds = _parse_spot_rank_table(body, prize_token)

        dist_m = re.search(
            r"(?:distributed|distribution)[^\n.]{0,160}(?:\.|\n)", body, re.IGNORECASE
        )
        elig_sec_m = re.search(
            r"Eligibility\s*:\s*\n?([^\n]{10,200})", body, re.IGNORECASE
        )
        elig_m = elig_sec_m or re.search(
            r"(?:who can join|all verified[^\n.]{0,160}|verified[^\n.]{0,160})(?:\.|\n)",
            body,
            re.IGNORECASE,
        )
        elig_text = (
            elig_sec_m.group(1).strip()
            if elig_sec_m
            else (elig_m.group(0).strip() if elig_m else None)
        )
        prop_m = re.search(
            r"(?:proportional[^\n]{0,200}|your allocation\s*=[^\n]{0,200})",
            body,
            re.IGNORECASE,
        )

        extra_en: dict[str, Any] = {
            "variant": "team" if is_team else "individual",
            "season": season,
            "pairs": pairs,
            "min_volume": min_volume,
            "eligibility": elig_text,
            "sprint_rounds": sprint_rounds,
            "proportional_formula": prop_m.group(0).strip() if prop_m else None,
            "distribution": dist_m.group(0).strip() if dist_m else None,
        }
        if resolved_landing:
            extra_en["landing_url"] = resolved_landing
        if is_team:
            extra_en["team_split"] = (
                "Top 10 teams share pool: Leader 15%, Top 20 members 30%, rest 55% proportionally."
            )
            extra_en["volume_multipliers"] = "Spot/bStocks x10, Futures/TradFi x1"

        how_to_join_en = (
            "1. Open the official Spot Trading Tournament landing page and click [Join Now].\n"
            "2. Trade the eligible pairs on Binance Spot (volume before registration does not count; zero-fee pairs excluded).\n"
            "3. Meet the minimum trading volume to qualify for rank or proportional token vouchers."
        )
        detail_en = {
            "title": title,
            "short_title": short_title,
            "how_to_join": how_to_join_en,
            "reward_text": prize_pool_text,
            "rank_table_json": rank_table,
            "extra_json": extra_en,
        }

    elif event_type == "alpha_trading":
        tok = prize_token
        if not tok:
            tok_m = (
                re.search(r"\b([A-Z0-9]{2,10})\s+Trading\s+Competition", title)
                or re.search(r"\(([A-Z0-9]{2,10})\)", title)
            )
            tok = tok_m.group(1) if tok_m else None
        if tok:
            short_title = f"Alpha Comp: {tok}"

        winners_m = re.search(
            r"top\s+([0-9,]+)\s+(?:users|buyers|traders|winners|participants)",
            body,
            re.IGNORECASE,
        )
        winners_count = winners_m.group(1) if winners_m else None
        top_n: int | None = None
        if winners_count:
            try:
                parsed_wc = int(winners_count.replace(",", ""))
                if parsed_wc > 0:
                    top_n = parsed_wc
            except ValueError:
                top_n = None

        tok_pat = re.escape(tok) if tok else r"[A-Z0-9]{2,12}"
        per_winner_m = re.search(
            rf"([0-9][0-9,]*(?:\.[0-9]+)?)\s*{tok_pat}\s*(?:each|per\s+(?:winner|user))",
            body,
            re.IGNORECASE,
        )
        stated_per_winner_dec: Decimal | None = None
        if per_winner_m:
            try:
                stated_per_winner_dec = Decimal(per_winner_m.group(1).replace(",", ""))
            except InvalidOperation:
                stated_per_winner_dec = None

        per_winner: str | None = None
        per_winner_amount_str: str | None = None
        per_winner_mismatch = False
        if prize_amount and top_n and tok:
            computed_each = prize_amount / Decimal(top_n)
            if stated_per_winner_dec is not None:
                if abs(stated_per_winner_dec - computed_each) <= Decimal("0.01"):
                    per_winner_amount_str = format(computed_each.normalize(), "f")
                    if "." in per_winner_amount_str:
                        per_winner_amount_str = per_winner_amount_str.rstrip("0").rstrip(".")
                    per_winner = f"{_fmt_plain_decimal(computed_each)} {tok}"
                else:
                    per_winner_mismatch = True
            else:
                per_winner_amount_str = format(computed_each.normalize(), "f")
                if "." in per_winner_amount_str:
                    per_winner_amount_str = per_winner_amount_str.rstrip("0").rstrip(".")
                per_winner = f"{_fmt_plain_decimal(computed_each)} {tok}"
        elif stated_per_winner_dec is not None and tok:
            per_winner_amount_str = format(stated_per_winner_dec.normalize(), "f")
            if "." in per_winner_amount_str:
                per_winner_amount_str = per_winner_amount_str.rstrip("0").rstrip(".")
            per_winner = f"{_fmt_plain_decimal(stated_per_winner_dec)} {tok}"

        early_bird = _parse_early_bird_table(body)
        early_bird_raw = _extract_early_bird_raw_section(body)
        early_bird_unparsable = bool(early_bird_raw and not early_bird)
        rising_m = (
            re.search(r"Eligible\s+Rising\s+Traders[^\n]{0,260}", body, re.IGNORECASE)
            or re.search(r"rising\s+trader[^\n]{0,220}(?:\d+(?:\.\d+)?x|cap)[^\n]{0,120}", body, re.IGNORECASE)
            or re.search(r"rising\s+trader[^\n]{0,220}", body, re.IGNORECASE)
        )
        rising_text = rising_m.group(0).strip() if rising_m else None
        rising_mult: str | None = None
        rising_cap: str | None = None
        if rising_text:
            rm_mult = re.search(r"([0-9]+(?:\.[0-9]+)?x)\b", rising_text, re.IGNORECASE)
            if rm_mult:
                rising_mult = _normalize_multiplier_str(rm_mult.group(1))
            rm_cap = re.search(
                r"(?:up\s+to|cap(?:ped)?(?:\s+(?:of|at))?)\s+(\$?[0-9][0-9,]*(?:\.[0-9]+)?(?:\s*(?:USDT|USDC|USD|BUSD|[A-Z]{2,10}))?)",
                rising_text,
                re.IGNORECASE,
            )
            if rm_cap:
                cap_cand = rm_cap.group(1).strip()
                if any(ch.isdigit() for ch in cap_cand):
                    rising_cap = cap_cand

        claim_m = (
            re.search(r"Token\s+rewards\s+will\s+be\s+made\s+available[^\n]{0,260}", body, re.IGNORECASE)
            or re.search(r"claim[^\n]{0,180}(?:by|before|until|days|deadline)[^\n]{0,100}", body, re.IGNORECASE)
        )
        claim_info = claim_m.group(0).strip() if claim_m else None
        claim_deadline_at, claim_window_days, claim_deadline_text = _extract_alpha_claim_deadline(
            body, claim_info
        )

        rules_info = _parse_alpha_standard_rules(title, body)
        limit_4x = bool(re.search(r"limit\s+orders?[^\n]{0,80}4x", body, re.IGNORECASE))

        rounds_schedule = [
            {
                "round_number": i,
                "name": f"Round {i}",
                "start_at": s.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end_at": e.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "period": f"{s.strftime('%Y-%m-%d %H:%M UTC')} to {e.strftime('%Y-%m-%d %H:%M UTC')}",
            }
            for i, (s, e) in enumerate(parsed_ranges, start=1)
        ]
        what_counts_parts: list[str] = []
        if rules_info["rule_purchases_only"]:
            what_counts_parts.append("PURCHASES ONLY (selling excluded).")
        if rules_info["rule_join_first"]:
            what_counts_parts.append("Tap [Join] first on the event page.")
        if limit_4x:
            what_counts_parts.append("Limit orders receive 4x weighting per this announcement.")

        extra_en = {
            "token": tok,
            "rounds": f"{len(rounds_schedule)} round(s)",
            "round_info": f"{len(rounds_schedule)} round(s)",
            "rounds_schedule": rounds_schedule,
            "where_to_trade": (
                "Binance Wallet (Keyless) or Binance Alpha ONLY"
                if rules_info["rule_alpha_wallet_only"]
                else None
            ),
            "what_counts": " ".join(what_counts_parts) if what_counts_parts else None,
            "early_bird_multipliers": early_bird,
            "early_bird_raw_text": early_bird_raw if early_bird_unparsable else None,
            "early_bird_unparsable": early_bird_unparsable,
            "rising_trader_boost": rising_text,
            "rising_trader_multiplier": rising_mult,
            "rising_trader_cap": rising_cap,
            "pool_per_round": prize_pool_text or None,
            "per_winner": per_winner,
            "per_winner_amount": per_winner_amount_str,
            "per_winner_mismatch": per_winner_mismatch,
            "top_n": top_n,
            "winners_count": f"Top {top_n:,}" if top_n else None,
            "claim_info": claim_info,
            "claim_deadline_at": claim_deadline_at,
            "claim_window_days": claim_window_days,
            "claim_deadline_text": claim_deadline_text,
            "rule_join_first": rules_info["rule_join_first"],
            "rule_alpha_wallet_only": rules_info["rule_alpha_wallet_only"],
            "rule_purchases_only": rules_info["rule_purchases_only"],
            "unparsed_rules": rules_info["unparsed_rules"],
        }
        detail_en = {
            "title": title,
            "short_title": short_title,
            "how_to_join": (
                "1. Open Binance Alpha / Binance Wallet (Keyless) and tap [Join] on the event page.\n"
                "2. Purchase the eligible token during the round (only buys after joining count).\n"
                "3. Claim rewards manually within the claim window if you finish inside the winning ranks."
            ),
            "reward_text": prize_pool_text,
            "rank_table_json": [],
            "extra_json": extra_en,
        }

    elif event_type == "alpha_points":
        (
            start_at,
            end_at,
            prize_pool_text,
            prize_amount,
            prize_token,
            extra_en,
        ) = _parse_alpha_points_details(
            title,
            body,
            parsed_ranges,
            prize_pool_text,
            prize_amount,
            prize_token,
        )
        if prize_token:
            short_title = f"Alpha {extra_en.get('event_kind') or 'Claim'}: {prize_token}"
        detail_en = {
            "title": title,
            "short_title": short_title,
            "how_to_join": (
                "1. Open Binance Alpha Events page in the Binance App.\n"
                "2. Check if your Alpha Points meet the active phase threshold.\n"
                "3. Confirm your claim while slots remain (cost points are spent only on confirmation)."
            ),
            "reward_text": extra_en.get("per_user_text") or prize_pool_text,
            "rank_table_json": [],
            "extra_json": extra_en,
        }

    elif event_type == "defi":
        sessions = _parse_defi_sessions(title, body)
        dep_m = re.search(
            r"(?:deposit\s*[:\-]?|subscribe|minimum(?:\s+deposit|\s+subscription)?(?:\s+of)?\s*[:\-]?|min(?:\s+deposit|\s+subscription)?\s*[:\-]|>=|≥)\s*(?:at\s+least\s+)?\$?([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:USDC|USDT|BNB|ETH|BTC|XAUT))\b",
            body,
            re.IGNORECASE,
        )
        apy_m = re.search(r"(~?\d+(?:\.\d+)?%\s*(?:APY|APR))", body, re.IGNORECASE)
        lock_period = _extract_real_lock_period(body)
        redemption_rules = _extract_real_redemption_rules(body)
        receipt_m = re.search(r"\b(nFXCF|nOPAL|PPLUS|XGLD|bAI|ctDefi[A-Z]+|sUSDe|st[A-Z]{2,6})\b", body)
        proto_matches = [
            p
            for p in ("Plume", "BlackOpal", "FALX", "NestVault", "Ember", "Bitwise", "Concrete", "Pharos", "Unitas", "RWAlpha")
            if re.search(rf"\b{p}\b", f"{title} {body}", re.IGNORECASE)
        ]
        protocol_name = ", ".join(proto_matches) if proto_matches else "Binance Wallet DeFi"

        # For multi-session DeFi campaigns (e.g. RWA Earn "$1,000,000 total worth of rewards" across sessions),
        # prefer explicit campaign-level total USD reward pool over a single sub-session's pool.
        usd_rew_m = re.search(
            r"(?:total\s+of\s+|pool\s+of\s+|share\s+(?:up\s+to\s+)?|rewards?\s+(?:pool\s+)?of\s+)?\$"
            r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:in\s+([A-Z0-9]{2,10})\b|(?:(?:total\s+)?worth\s+of\s+rewards|total(?:\s+rewards?)?(?:\s+pool)?|in\s+rewards))",
            f"{title}\n{body}",
            re.IGNORECASE,
        )
        if usd_rew_m and (not prize_pool_text or len(sessions) >= 2):
            raw_n = usd_rew_m.group(1)
            raw_tok = usd_rew_m.group(2)
            tok_n = raw_tok.upper() if raw_tok else "USD"
            if tok_n not in _INVALID_POOL_TOKENS or tok_n == "USD":
                cand_text = f"{raw_n} {tok_n}"
                cand_amt, cand_tok = parse_money_amount_and_token(cand_text)
                if cand_amt is not None and (
                    not prize_pool_text
                    or prize_amount is None
                    or cand_amt > prize_amount
                ):
                    prize_pool_text = cand_text
                    prize_amount, prize_token = cand_amt, cand_tok

        if len(sessions) >= 2:
            # Multi-session DeFi: each session carries its own deposit_token & min_deposit.
            sess_tokens = {
                str(s.get("deposit_token") or "").strip().upper()
                for s in sessions
                if s.get("deposit_token")
            }
            dep_tok = next(iter(sess_tokens)) if len(sess_tokens) == 1 else None
            min_dep_text = None
        else:
            min_dep_text = dep_m.group(1).strip() if dep_m else None
            _, dep_tok = parse_money_amount_and_token(min_dep_text) if min_dep_text else (None, None)
            if not min_dep_text and sessions:
                first_min = next((s["min_deposit"] for s in sessions if s.get("min_deposit")), None)
                if first_min:
                    min_dep_text = first_min
                    _, dep_tok = parse_money_amount_and_token(min_dep_text)
            if not dep_tok:
                tok_hint_m = re.search(r"\b(USDC|USDT|BNB|ETH|XAUT)\b", body)
                dep_tok = tok_hint_m.group(1).upper() if tok_hint_m else None

        if sessions:
            eq_sessions_n = sum(
                1
                for s in sessions
                if s.get("is_equal_share")
                or str(s.get("reward_mechanic") or "").lower() == "equal_share"
            )
            if eq_sessions_n == len(sessions):
                is_equal_share = True
                equal_share_scope = "all"
                reward_mechanic = "equal_share"
            elif eq_sessions_n > 0:
                # Per-session equal share ONLY (not whole event — e.g. RWA Earn FALX session only)
                is_equal_share = False
                equal_share_scope = "partial"
                reward_mechanic = "mixed"
            else:
                is_equal_share = False
                equal_share_scope = "none"
                reward_mechanic = next(
                    (
                        str(s["reward_mechanic"])
                        for s in sessions
                        if s.get("reward_mechanic") and s["reward_mechanic"] != "unknown"
                    ),
                    "unknown",
                )
        else:
            is_equal_share, reward_mechanic = detect_defi_reward_mechanic(f"{title}\n{body}")
            equal_share_scope = "all" if is_equal_share else "none"

        campaign_urls: list[str] = []
        campaign_id: str | None = None
        for cm in _CAMPAIGN_ID_URL_RE.finditer(_clean_cms_text(body)):
            c_url = cm.group(0).rstrip(".,);")
            if is_official_binance_url(c_url):
                campaign_urls.append(c_url)
                if campaign_id is None:
                    campaign_id = cm.group(1)
        if resolved_landing and is_official_binance_url(resolved_landing):
            if resolved_landing not in campaign_urls:
                campaign_urls.append(resolved_landing)

        extra_en = {
            "vault_name": title,
            "protocol": protocol_name,
            "deposit_token": dep_tok,
            "min_deposit": min_dep_text,
            "apy": apy_m.group(1) if apy_m else None,
            "lock_period": lock_period,
            "redemption_rules": redemption_rules,
            "receipt_token_symbol": receipt_m.group(1) if receipt_m else None,
            "dates_missing": start_at is None or end_at is None,
            "sessions": sessions,
            "is_equal_share": is_equal_share,
            "equal_share_scope": equal_share_scope,
            "reward_mechanic": reward_mechanic,
            "campaign_id": campaign_id,
            "campaign_urls": campaign_urls,
            "landing_url": resolved_landing,
        }
        detail_en = {
            "title": title,
            "short_title": short_title,
            "how_to_join": (
                "1. Open Binance Wallet > Discover > DeFi.\n"
                "2. Select the vault and subscribe at least the minimum deposit.\n"
                "3. Hold the receipt token for the required hold period."
            ),
            "reward_text": prize_pool_text,
            "rank_table_json": [],
            "extra_json": extra_en,
        }

    elif event_type == "pre_tge":
        pf = parse_pre_tge_fields(title, body, body)
        if pf["commit_start_at"] is not None and pf["commit_end_at"] is not None:
            start_at = pf["commit_start_at"]
            end_at = pf["commit_end_at"]
        if pf["total_tokens_text"]:
            prize_pool_text = pf["total_tokens_text"]
            prize_amount = pf["total_tokens_amount"]
            prize_token = pf["token"] or prize_token
        elif pf["total_raise_text"] and not prize_pool_text:
            prize_pool_text = pf["total_raise_text"]
        proj_disp = pf["project"] or title
        tok_disp = pf["token"] or prize_token
        pre_short = (
            f"{proj_disp} ({tok_disp})"
            if tok_disp and f"({tok_disp.lower()})" not in proj_disp.lower()
            else proj_disp
        )
        extra_en = {
            "project": proj_disp,
            "token": tok_disp,
            "commit_start_at": start_at.astimezone(timezone.utc).isoformat() if isinstance(start_at, datetime) else None,
            "commit_end_at": end_at.astimezone(timezone.utc).isoformat() if isinstance(end_at, datetime) else None,
            "total_raise_usd": pf["total_raise_usd"],
            "raise_asset": pf["raise_asset"],
            "total_raise_text": pf["total_raise_text"],
            "total_tokens_text": pf["total_tokens_text"],
            "per_user_cap": pf["per_user_cap"],
            "allocation_rule": pf["allocation_rule"],
            "unused_bnb_refund": pf["unused_bnb_refund"],
            "alpha_points_threshold": pf["alpha_points_threshold"],
            "alpha_threshold": pf["alpha_threshold"],
            "tokens_locked": pf["tokens_locked"],
            "vesting": pf["vesting"],
            "claim_info": pf["claim_info"],
            "unlock_date": None,
            "tge_date": pf["tge_date"],
            "allocation_result": pf["allocation_result"],
            "dates_missing": start_at is None or end_at is None,
        }
        detail_en = {
            "title": f"Pre-TGE — {pre_short}" if "pre-tge" not in pre_short.lower() else pre_short,
            "short_title": pre_short[:28],
            "how_to_join": (
                "1. Open Binance Wallet > Discover > Pre-TGE.\n"
                "2. Check Alpha Points eligibility and commit BNB up to the per-user cap before commit ends.\n"
                "3. Allocation is pro-rata; unused BNB is refunded and allocated tokens stay locked until TGE."
            ),
            "reward_text": pf["total_tokens_text"] or prize_pool_text,
            "rank_table_json": [],
            "extra_json": extra_en,
        }

    else:  # booster
        from bot.checkers.booster import extract_total_slots_from_text

        thresh_m = re.search(r"(\d{1,4})\s*(?:Binance\s+)?Alpha\s+Points", body, re.IGNORECASE)
        cost_m = re.search(
            r"(?:deduct|consume|cost)[^\n.]{0,40}?(\d{1,3})\s*(?:Binance\s+)?Alpha\s+Points",
            body,
            re.IGNORECASE,
        )
        quests: list[dict[str, Any]] = []
        for qm in re.finditer(r"(?:Quest|Task)\s*\d*[:.\-]\s*([^\n]+)", body, re.IGNORECASE):
            quests.append({"action": qm.group(1).strip(), "verification": "Verified in Binance Wallet"})
        vest_m = re.search(r"(?:vesting|lock-?up)[^\n.]{0,160}", body, re.IGNORECASE)
        slots_n = extract_total_slots_from_text(f"{title}\n{body}")
        extra_en = {
            "project": title,
            "token": prize_token,
            "stages": "Booster Campaign",
            "alpha_threshold": f"{thresh_m.group(1)} Alpha Points (checked)" if thresh_m else None,
            "alpha_points_threshold": int(thresh_m.group(1)) if thresh_m else None,
            "alpha_points_cost": int(cost_m.group(1)) if cost_m else None,
            "total_slots": slots_n,
            "quests": quests,
            "vesting": vest_m.group(0).strip() if vest_m else None,
            "unlock_date": None,
            "tge_date": None,
            "dates_missing": start_at is None or end_at is None,
        }
        detail_en = {
            "title": title,
            "short_title": short_title,
            "how_to_join": (
                "1. Open Binance Wallet > Discover > Booster.\n"
                "2. Complete each task and verify inside Binance Wallet.\n"
                "3. Once the project unlocks tokens after lock-up, claim manually (small BNB gas may be required)."
            ),
            "reward_text": prize_pool_text,
            "rank_table_json": [],
            "extra_json": extra_en,
        }

    return EventCandidate(
        source="binance_announcement",
        source_event_id=str(article_code),
        event_type=event_type,
        start_at=start_at,
        end_at=end_at,
        prize_pool_text=prize_pool_text,
        prize_pool_amount=prize_amount,
        prize_token=prize_token,
        official_url=url,
        detail_en=detail_en,
        detail_bn=None,
        leaderboard_url=resolved_landing if event_type == "spot_tournament" else None,
    )


def parse_announcement_to_candidates(
    article_code: str,
    title: str,
    body: str,
    official_url: str | None = None,
    landing_url: str | None = None,
) -> list[EventCandidate]:
    """Parse an official Binance announcement into 1 or 2 EventCandidates.

    When ONE announcement contains BOTH a Booster Campaign AND a Pre-TGE
    (e.g. Pieverse, Sentio, Astra Nova, Bitway), splits cleanly into TWO
    strictly separate candidates (one 'booster' + one 'pre_tge'), never mixed!
    """
    if has_dual_booster_and_pre_tge(title, body):
        url = official_url or f"{ANNOUNCEMENT_BASE_URL}{article_code}"
        booster_sec, pre_tge_sec = _split_booster_and_pre_tge_sections(body)
        out: list[EventCandidate] = []

        # 1. Booster candidate (keyed on article_code)
        b_cand = parse_announcement_to_candidate(
            article_code,
            title,
            booster_sec,
            official_url=url,
            landing_url=landing_url,
        )
        if b_cand is not None and b_cand.event_type == "booster":
            out.append(b_cand)

        # 2. Pre-TGE candidate (strictly separate, keyed on f"{article_code}:pre_tge")
        pf = parse_pre_tge_fields(title, pre_tge_sec, body)
        p_start = pf["commit_start_at"]
        p_end = pf["commit_end_at"]
        proj_disp = pf["project"] or title
        tok_disp = pf["token"]
        pre_short = (
            f"{proj_disp} ({tok_disp})"
            if tok_disp and f"({tok_disp.lower()})" not in proj_disp.lower()
            else proj_disp
        )
        prize_txt = pf["total_tokens_text"] or pf["total_raise_text"] or ""
        extra_pre = {
            "project": proj_disp,
            "token": tok_disp,
            "commit_start_at": p_start.astimezone(timezone.utc).isoformat() if isinstance(p_start, datetime) else None,
            "commit_end_at": p_end.astimezone(timezone.utc).isoformat() if isinstance(p_end, datetime) else None,
            "total_raise_usd": pf["total_raise_usd"],
            "raise_asset": pf["raise_asset"],
            "total_raise_text": pf["total_raise_text"],
            "total_tokens_text": pf["total_tokens_text"],
            "per_user_cap": pf["per_user_cap"],
            "allocation_rule": pf["allocation_rule"],
            "unused_bnb_refund": pf["unused_bnb_refund"],
            "alpha_points_threshold": pf["alpha_points_threshold"],
            "alpha_threshold": pf["alpha_threshold"],
            "tokens_locked": pf["tokens_locked"],
            "vesting": pf["vesting"],
            "claim_info": pf["claim_info"],
            "unlock_date": None,
            "tge_date": pf["tge_date"],
            "allocation_result": pf["allocation_result"],
            "dates_missing": p_start is None or p_end is None,
            "split_from_announcement": str(article_code),
        }
        p_cand = EventCandidate(
            source="binance_announcement",
            source_event_id=f"{article_code}:pre_tge",
            event_type="pre_tge",
            start_at=p_start,
            end_at=p_end,
            prize_pool_text=prize_txt,
            prize_pool_amount=pf["total_tokens_amount"],
            prize_token=tok_disp,
            official_url=url,
            detail_en={
                "title": f"Pre-TGE — {pre_short}" if "pre-tge" not in pre_short.lower() else pre_short,
                "short_title": pre_short[:28],
                "how_to_join": (
                    "1. Open Binance Wallet > Discover > Pre-TGE.\n"
                    "2. Check Alpha Points eligibility and commit BNB up to the per-user cap before commit ends.\n"
                    "3. Allocation is pro-rata; unused BNB is refunded and allocated tokens stay locked until TGE."
                ),
                "reward_text": pf["total_tokens_text"] or prize_txt,
                "rank_table_json": [],
                "extra_json": extra_pre,
            },
            detail_bn=None,
        )
        out.append(p_cand)
        return out

    single = parse_announcement_to_candidate(
        article_code, title, body, official_url=official_url, landing_url=landing_url
    )
    return [single] if single is not None else []


# Live-verified curated fallback ONLY for exact (article_code, landing_url) pairs whose
# official Binance landing page is AWS WAF-gated (HTTP 202) to non-browser clients.
# Precedence: live fetched data ALWAYS wins; manual/locked owner edits ALWAYS win;
# any conflict between live announcement fields and curated fallback routes to Pending Review.
VERIFIED_DEFI_CAMPAIGN_FALLBACKS: dict[tuple[str, str], dict[str, Any]] = {
    (
        "a083ee130bf34f3cb36d00364a8e3351",
        "https://www.binance.com/en/events/rwa-season-defi",
    ): {
        "start_at": datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc),
        "end_at": datetime(2027, 1, 29, 23, 59, 59, tzinfo=timezone.utc),
        "prize_pool_text": "1,000,000 USD",
        "prize_pool_amount": Decimal("1000000"),
        "prize_token": "USD",
        "protocol": "Bitwise, Ember, Plume, BlackOpal, FALX",
        "lock_period": "Hold receipt tokens for at least 1 hour in a backed-up Binance Keyless Wallet",
        "redemption_rules": None,
        "equal_share_scope": "partial",
        "is_equal_share": False,
        "reward_mechanic": "mixed",
        "sessions": [
            {
                "name": "Session 1: Ember + Bitwise",
                "protocol": "Ember + Bitwise",
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "reward_pool": "300,000 USDC",
                "apy": None,
                "lock_period": "60 days",
                "redemption_rules": None,
                "receipt_token_symbol": "PPLUS",
                "is_equal_share": False,
                "reward_mechanic": "apr_boost",
                "start_at": "2026-12-01T00:00:00Z",
                "end_at": "2027-01-29T23:59:59Z",
            },
            {
                "name": "Session 2: Plume BlackOpal",
                "protocol": "Plume + BlackOpal",
                "deposit_token": "USDT",
                "min_deposit": "100 USDT",
                "reward_pool": "$350,000 BNB",
                "apy": None,
                "lock_period": "60 days",
                "redemption_rules": None,
                "receipt_token_symbol": "nOPAL",
                "is_equal_share": False,
                "reward_mechanic": "apr_boost",
                "start_at": "2026-12-01T00:00:00Z",
                "end_at": "2027-01-29T23:59:59Z",
            },
            {
                "name": "Session 3: Plume FALX",
                "protocol": "Plume + FALX",
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "reward_pool": "$50,000 BNB",
                "apy": None,
                "lock_period": None,
                "redemption_rules": None,
                "receipt_token_symbol": "nFXCF",
                "is_equal_share": True,
                "reward_mechanic": "equal_share",
                "start_at": "2026-12-01T00:00:00Z",
                "end_at": "2027-01-29T23:59:59Z",
            },
        ],
    },
}


def apply_verified_defi_fallback(
    article_code: str,
    landing_url: str | None,
    cand: EventCandidate | None,
) -> EventCandidate | None:
    """Apply curated verified DeFi fallback ONLY when keyed by exact (article_code, landing_url)
    and live fetch failed. Live data ALWAYS wins; conflicts route strictly to Pending Review.
    """
    if cand is None or cand.event_type != "defi" or not landing_url:
        return cand
    norm_landing = landing_url.strip().rstrip("/").lower()
    fb = VERIFIED_DEFI_CAMPAIGN_FALLBACKS.get((str(article_code).strip(), norm_landing))
    if fb is None:
        return cand

    extra = dict(cand.detail_en.get("extra_json") or {})
    # Check for conflicts between live-parsed announcement fields and curated fallback
    conflicts: list[str] = []
    if (
        cand.prize_pool_amount is not None
        and fb["prize_pool_amount"] is not None
        and cand.prize_pool_amount != fb["prize_pool_amount"]
    ):
        conflicts.append(
            f"live pool {cand.prize_pool_amount} != fallback {fb['prize_pool_amount']}"
        )
    if cand.start_at is not None and cand.start_at.date() != fb["start_at"].date():
        conflicts.append(
            f"live start {cand.start_at.date()} != fallback {fb['start_at'].date()}"
        )
    if cand.end_at is not None and cand.end_at.date() != fb["end_at"].date():
        conflicts.append(
            f"live end {cand.end_at.date()} != fallback {fb['end_at'].date()}"
        )
    live_sessions = extra.get("sessions") if isinstance(extra.get("sessions"), list) else []
    if live_sessions and len(live_sessions) != len(fb["sessions"]):
        conflicts.append(
            f"live session count {len(live_sessions)} != fallback {len(fb['sessions'])}"
        )

    if conflicts:
        # Never silently override conflicting live data — route cleanly to Pending Review
        extra["fallback_conflict"] = True
        extra["fallback_conflict_reason"] = "; ".join(conflicts)
        new_detail_en = {**cand.detail_en, "extra_json": extra}
        return EventCandidate(
            source=cand.source,
            source_event_id=cand.source_event_id,
            event_type=cand.event_type,
            start_at=cand.start_at,
            end_at=cand.end_at,
            prize_pool_text=cand.prize_pool_text,
            prize_pool_amount=cand.prize_pool_amount,
            prize_token=cand.prize_token,
            official_url=cand.official_url,
            detail_en=new_detail_en,
            detail_bn=cand.detail_bn,
            is_manual=cand.is_manual,
            leaderboard_url=cand.leaderboard_url,
            defi_vault=cand.defi_vault,
        )

    import copy

    extra["protocol"] = fb["protocol"]
    extra["deposit_token"] = None
    extra["min_deposit"] = None
    extra["lock_period"] = fb["lock_period"]
    extra["redemption_rules"] = None
    extra["dates_missing"] = False
    extra["sessions"] = copy.deepcopy(fb["sessions"])
    extra["is_equal_share"] = fb["is_equal_share"]
    extra["equal_share_scope"] = fb["equal_share_scope"]
    extra["reward_mechanic"] = fb["reward_mechanic"]
    extra["landing_url"] = landing_url.strip().rstrip("/")
    extra["fallback_used"] = True
    extra["fallback_conflict"] = False
    extra.pop("fallback_conflict_reason", None)
    camp_urls = list(extra.get("campaign_urls") or [])
    if extra["landing_url"] not in camp_urls:
        camp_urls.append(extra["landing_url"])
    extra["campaign_urls"] = camp_urls

    new_detail_en = {
        **cand.detail_en,
        "reward_text": fb["prize_pool_text"],
        "extra_json": extra,
    }
    return EventCandidate(
        source=cand.source,
        source_event_id=cand.source_event_id,
        event_type=cand.event_type,
        start_at=fb["start_at"],
        end_at=fb["end_at"],
        prize_pool_text=fb["prize_pool_text"],
        prize_pool_amount=fb["prize_pool_amount"],
        prize_token=fb["prize_token"],
        official_url=cand.official_url,
        detail_en=new_detail_en,
        detail_bn=cand.detail_bn,
        is_manual=cand.is_manual,
        leaderboard_url=cand.leaderboard_url,
        defi_vault=cand.defi_vault,
    )


class AnnouncementChecker:
    """Polls official Binance CMS announcements every 60 seconds (§5.1A, §5.2)."""

    def __init__(
        self,
        http_client: OfficialBinanceClient,
        event_service: EventService,
        db: Any,
        error_log: Any | None = None,
        gemini: Any | None = None,
    ) -> None:
        self.http = http_client
        self.events = event_service
        self.db = db
        self.error_log = error_log
        self.gemini = gemini
        # Bounded LRU seen caches prevent re-fetching & re-calling Gemini on unchanged unrelated articles every 60s
        self._seen_non_event_codes: OrderedDict[str, None] = OrderedDict()
        self._gemini_seen_codes: OrderedDict[str, None] = OrderedDict()
        self._max_seen_codes = 2000
        # Bounded in-memory tombstone cache for ended candidates (keyed by (source, source_event_id), capped 512)
        self._ended_candidate_tombstones: OrderedDict[tuple[str, str], datetime] = OrderedDict()
        self._max_ended_tombstones = 512
        # Honest per-source status map (reported in FullScanService; failed != 0)
        self.last_source_status: dict[str, dict[str, Any]] = {}
        # Persisted resume cursor across budget yields and restarts (v2.2.1 Item C)
        self._cycle_cursor: dict[str, Any] | None = None
        self.last_run_summary: dict[str, Any] = {}

    async def _load_resume_cursor(self) -> dict[str, Any]:
        if isinstance(self._cycle_cursor, dict) and self._cycle_cursor:
            return dict(self._cycle_cursor)
        if self.db is not None and hasattr(self.db, "load_market_snapshot"):
            try:
                cs = await self.db.load_market_snapshot("announcements_cursor")
                pj = (cs or {}).get("payload_json") if isinstance(cs, dict) else None
                if isinstance(pj, dict) and pj:
                    self._cycle_cursor = pj
                    return dict(pj)
            except Exception:  # noqa: BLE001
                pass
        return {"cycle_id": 1, "index": 0, "article_code": None, "head_anchor_code": None, "total": 0}

    async def _save_resume_cursor(
        self,
        *,
        cycle_id: int,
        index: int,
        article_code: str | None,
        head_anchor_code: str | None,
        total: int,
        completed: bool,
        now_utc: datetime | None = None,
    ) -> None:
        ts = now_utc or datetime.now(timezone.utc)
        cursor_obj = {
            "cycle_id": int(cycle_id),
            "index": int(index),
            "article_code": article_code,
            "head_anchor_code": head_anchor_code,
            "total": int(total),
            "completed": bool(completed),
            "updated_at": ts.astimezone(timezone.utc).isoformat(),
        }
        self._cycle_cursor = cursor_obj
        if self.db is not None and hasattr(self.db, "save_market_snapshot"):
            try:
                await self.db.save_market_snapshot(
                    "announcements_cursor",
                    cursor_obj,
                    item_count=1,
                    fetched_at=ts,
                )
            except Exception:  # noqa: BLE001
                pass

    def _mark_seen(self, store: OrderedDict[str, None], code: str) -> None:
        store[code] = None
        store.move_to_end(code)
        while len(store) > self._max_seen_codes:
            store.popitem(last=False)

    @staticmethod
    def _title_needs_body_inspection(title: str) -> bool:
        """True if title has body-disambiguated campaign keywords (Alpha listing/airdrop, Team Spot, Booster, DeFi)."""
        t_low = title.lower()
        if any(excl in t_low for excl in _NON_DEFI_TITLE_EXCLUSIONS):
            return False
        return any(
            kw in t_low
            for kw in (
                "binance alpha",
                "trading tournament",
                "booster",
                "binance wallet",
                "web3",
                "defi",
                "rwa",
                "vault",
                "pre-tge",
            )
        )

    async def _is_tombstoned(self, code: str) -> bool:
        if self.db is None or not hasattr(self.db, "is_event_tombstoned"):
            return False
        try:
            url = f"{ANNOUNCEMENT_BASE_URL}{code}"
            return bool(
                await self.db.is_event_tombstoned(
                    "binance_announcement", str(code), official_url=url
                )
            )
        except Exception:  # noqa: BLE001
            return False

    def _prune_ended_tombstones_mem(self, *, now_utc: datetime | None = None) -> None:
        cutoff = (now_utc or datetime.now(timezone.utc)) - timedelta(days=30)
        stale_keys = [
            k for k, v in self._ended_candidate_tombstones.items()
            if isinstance(v, datetime) and (v.astimezone(timezone.utc) if v.tzinfo else v.replace(tzinfo=timezone.utc)) < cutoff
        ]
        for k in stale_keys:
            self._ended_candidate_tombstones.pop(k, None)
        while len(self._ended_candidate_tombstones) > self._max_ended_tombstones:
            self._ended_candidate_tombstones.popitem(last=False)

    async def _has_ended_seen_marker(self, code: str) -> bool:
        """Return True if this announcement code has a bounded ended-candidate tombstone / seen marker."""
        key = ("binance_announcement", str(code))
        if key in self._ended_candidate_tombstones:
            self._ended_candidate_tombstones.move_to_end(key)
            return True
        if self.db is None or not hasattr(self.db, "get_ended_first_seen"):
            return False
        try:
            url = f"{ANNOUNCEMENT_BASE_URL}{code}"
            row = await self.db.get_ended_first_seen(
                "binance_announcement", str(code), official_url=url
            )
            if row is not None:
                seen_end = row.get("seen_end_at") or datetime.now(timezone.utc)
                self._ended_candidate_tombstones[key] = seen_end
                self._prune_ended_tombstones_mem()
                return True
            return False
        except Exception:  # noqa: BLE001
            return False

    async def _record_ended_seen_marker(
        self, code: str, end_at: datetime, *, official_url: str | None = None, now_utc: datetime | None = None
    ) -> None:
        key = ("binance_announcement", str(code))
        self._ended_candidate_tombstones[key] = end_at
        self._ended_candidate_tombstones.move_to_end(key)
        self._prune_ended_tombstones_mem(now_utc=now_utc)
        if self.db is None or not hasattr(self.db, "record_ended_first_seen"):
            return
        try:
            await self.db.record_ended_first_seen(
                "binance_announcement",
                str(code),
                end_at,
                official_url=official_url or f"{ANNOUNCEMENT_BASE_URL}{code}",
                now_utc=now_utc,
            )
        except Exception:  # noqa: BLE001
            pass

    async def _clear_ended_seen_marker(self, code: str) -> None:
        self._ended_candidate_tombstones.pop(("binance_announcement", str(code)), None)
        if self.db is None or not hasattr(self.db, "clear_ended_first_seen"):
            return
        try:
            await self.db.clear_ended_first_seen("binance_announcement", str(code))
        except Exception:  # noqa: BLE001
            pass

    async def try_gemini_ambiguous_draft(
        self,
        article_code: str,
        title: str,
        body: str,
        *,
        landing_url: str | None = None,
        now_utc: datetime | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """When deterministic rules return None & Gemini is enabled, save a needs_review draft ONLY.

        NEVER auto-publishes; failures are swallowed so deterministic checking is never blocked.
        """
        if self.gemini is None or not getattr(self.gemini, "enabled", False):
            return None, "disabled"
        if any(excl in title.lower() for excl in _NON_DEFI_TITLE_EXCLUSIONS):
            return None, "excluded"
        try:
            if await self._is_tombstoned(str(article_code)):
                return None, "tombstoned"
            existing = await self.db.get_event_by_source("binance_announcement", str(article_code))
            if existing is not None:
                return existing, "exists"
            # Rule 1 & Rule 6: NEVER call Gemini on an announcement already seen ended or whose body dates already ended!
            if await self._has_ended_seen_marker(str(article_code)):
                return None, "skipped_ended_new"
            pre_ranges = _extract_defi_date_ranges(body)
            if pre_ranges:
                pre_end = max(r[1] for r in pre_ranges)
                if is_event_already_ended(pre_end, now_utc=now_utc):
                    await self._record_ended_seen_marker(str(article_code), pre_end, now_utc=now_utc)
                    return None, "skipped_ended_new"
            cls_draft = await self.gemini.classify_ambiguous_announcement(title, body)
            if cls_draft is None:
                return None, "none"
            field_draft = await self.gemini.extract_draft_fields(
                title, body, cls_draft.event_type
            )
            url = f"{ANNOUNCEMENT_BASE_URL}{article_code}"
            start_at = (
                parse_utc_datetime(field_draft.period_start_utc)
                if field_draft and field_draft.period_start_utc
                else None
            )
            end_at = (
                parse_utc_datetime(field_draft.period_end_utc)
                if field_draft and field_draft.period_end_utc
                else None
            )
            if is_past_retention_window(end_at, now_utc=now_utc):
                return None, "expired_retention"
            if is_event_already_ended(end_at, now_utc=now_utc):
                if end_at is not None:
                    await self._record_ended_seen_marker(str(article_code), end_at, now_utc=now_utc)
                return None, "skipped_ended_new"
            prize_text = (field_draft.prize_pool_text if field_draft else None) or ""
            prize_amt, prize_tok = parse_money_amount_and_token(prize_text)

            ai_meta = {
                "label_en": cls_draft.label_en,
                "label_bn": cls_draft.label_bn,
                "suggested_type": cls_draft.event_type,
                "confidence": cls_draft.confidence,
                "reason": cls_draft.reason,
                "discarded_unverified": (
                    list(field_draft.discarded_unverified) if field_draft else []
                ),
            }
            extra_en: dict[str, Any] = {
                "ai_suggestion": ai_meta,
                "ai_label_en": cls_draft.label_en,
                "ai_label_bn": cls_draft.label_bn,
            }
            if field_draft:
                if field_draft.pairs:
                    extra_en["pairs"] = list(field_draft.pairs)
                if field_draft.min_volume:
                    extra_en["min_volume"] = field_draft.min_volume
            if landing_url:
                extra_en["landing_url"] = landing_url

            # Always route AI suggestions to needs_review (NEVER auto-publish!)
            cand = EventCandidate(
                source="binance_announcement",
                source_event_id=str(article_code),
                event_type=cls_draft.event_type,
                start_at=start_at,
                end_at=end_at,
                prize_pool_text=prize_text,
                prize_pool_amount=prize_amt,
                prize_token=prize_tok,
                official_url=url,
                detail_en={
                    "title": (field_draft.title if field_draft and field_draft.title else title),
                    "short_title": title[:28].strip(),
                    "how_to_join": "",
                    "reward_text": prize_text,
                    "rank_table_json": [],
                    "extra_json": extra_en,
                },
                detail_bn=None,
                leaderboard_url=landing_url if cls_draft.event_type == "spot_tournament" else None,
            )
            # Force needs_review=True regardless of validation so admin MUST approve
            ev_row = await self.events.ingest_ai_review_draft(
                cand,
                review_reason=f"{cls_draft.label_en} / {cls_draft.label_bn}: {cls_draft.reason}",
            )
            return ev_row, "needs_review"
        except Exception as exc:  # noqa: BLE001
            logger.warning("Gemini ambiguous draft skipped (non-blocking): %s", exc)
            return None, "error"

    async def fetch_recent_articles(
        self,
        page_size: int = 20,
        *,
        bypass_cache: bool = False,
        raise_on_error: bool = False,
        budget_deadline: float | None = None,
        timeout: float | None = 5.0,
    ) -> list[dict[str, Any]]:
        articles: list[dict[str, Any]] = []
        seen_codes: set[str] = set()
        succeeded_any = False
        last_err: Exception | None = None
        use_budget_kwargs = bool(getattr(self.http, "_supports_cms_budget_kwargs", False))
        for catalog_id, max_pages in CATALOG_PAGES:
            if budget_deadline is not None and time.monotonic() >= budget_deadline:
                logger.info(
                    "CMS list scan reached budget before catalogId=%s; continuing with %d fetched articles",
                    catalog_id,
                    len(articles),
                )
                break
            for page_no in range(1, max_pages + 1):
                if budget_deadline is not None and time.monotonic() >= budget_deadline:
                    break
                if hasattr(self.http, "backoff_remaining"):
                    rem = float(self.http.backoff_remaining(CMS_LIST_URL) or 0.0)
                    if rem > 0.0:
                        logger.info(
                            "CMS host resting for %.1fs; skipping remaining catalog pages",
                            rem,
                        )
                        if succeeded_any or articles:
                            return articles
                        break
                try:
                    get_kwargs: dict[str, Any] = {
                        "params": {
                            "type": 1,
                            "catalogId": catalog_id,
                            "pageNo": page_no,
                            "pageSize": page_size,
                        },
                        "bypass_cache": bypass_cache,
                        "raise_on_error": raise_on_error,
                    }
                    if use_budget_kwargs and timeout is not None:
                        get_kwargs["timeout"] = float(timeout)
                        get_kwargs["allow_inline_retry"] = False
                    payload = await self.http.get_json(CMS_LIST_URL, **get_kwargs)
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
                    logger.warning(
                        "CMS catalog fetch failed (catalogId=%s pageNo=%s): %s",
                        catalog_id,
                        page_no,
                        exc,
                    )
                    if hasattr(self.http, "backoff_remaining") and float(
                        self.http.backoff_remaining(CMS_LIST_URL) or 0.0
                    ) > 0.0:
                        break
                    break
                if not payload or not isinstance(payload.get("data"), dict):
                    break
                succeeded_any = True
                page_count = 0
                for cat in payload["data"].get("catalogs") or []:
                    for art in cat.get("articles") or []:
                        page_count += 1
                        code = str(art.get("code") or art.get("id") or "").strip()
                        if code and code not in seen_codes:
                            seen_codes.add(code)
                            articles.append(art)
                if page_count < page_size:
                    break
        if succeeded_any:
            self.last_source_status["binance_cms"] = {
                "ok": True,
                "status": "ok",
                "count": len(articles),
                "error": None,
            }
        elif last_err is not None:
            self.last_source_status["binance_cms"] = {
                "ok": False,
                "status": "failed",
                "count": 0,
                "error": str(last_err)[:180],
            }
        if raise_on_error and not succeeded_any and last_err is not None:
            raise last_err
        return articles

    async def fetch_article_detail(
        self,
        article_code: str,
        *,
        bypass_cache: bool = False,
        raise_on_error: bool = False,
        timeout: float | None = 5.0,
    ) -> dict[str, Any] | None:
        get_kwargs: dict[str, Any] = {
            "params": {"articleCode": article_code},
            "bypass_cache": bypass_cache,
            "raise_on_error": raise_on_error,
        }
        if getattr(self.http, "_supports_cms_budget_kwargs", False) and timeout is not None:
            get_kwargs["timeout"] = float(timeout)
            get_kwargs["allow_inline_retry"] = False
        payload = await self.http.get_json(CMS_DETAIL_URL, **get_kwargs)
        if payload and isinstance(payload.get("data"), dict):
            return payload["data"]
        return None

    async def fetch_linked_campaign_text(
        self,
        landing_url: str,
        *,
        bypass_cache: bool = False,
    ) -> str | None:
        """Polite read-only fetch for an official Binance campaign page linked from an announcement.

        NEVER bypasses WAF/CAPTCHA. If the page returns HTTP 202 (AWS WAF challenge), 403, or 404,
        records an honest failure in `self.last_source_status` and returns None.
        """
        if not landing_url or not is_official_binance_url(landing_url):
            return None
        from urllib.parse import urlparse
        from bot.checkers.http_client import FetchError

        path_label = urlparse(landing_url).path or landing_url
        src_key = f"official_campaign_page:{path_label}"
        if not hasattr(self.http, "get_text_with_status"):
            return None
        try:
            res = await self.http.get_text_with_status(
                landing_url, bypass_cache=bypass_cache, raise_on_error=True
            )
            if not res:
                self.last_source_status[src_key] = {
                    "ok": False,
                    "status": "failed",
                    "http_status": None,
                    "error": f"Empty response from {path_label}",
                }
                return None
            status_code, raw_html = res
            if status_code != 200:
                reason = (
                    f"HTTP {status_code} WAF challenge on {path_label} (not bypassed)"
                    if status_code == 202
                    else f"HTTP {status_code} on {path_label}"
                )
                self.last_source_status[src_key] = {
                    "ok": False,
                    "status": "failed",
                    "http_status": status_code,
                    "error": reason,
                }
                return None
            low_html = raw_html[:2000].lower()
            if "awswaf" in low_html or "challenge.js" in low_html or "captcha" in low_html:
                self.last_source_status[src_key] = {
                    "ok": False,
                    "status": "failed",
                    "http_status": 202,
                    "error": f"WAF/bot challenge page on {path_label} (not bypassed)",
                }
                return None
            # Remove script/style blocks before stripping tags so clean SSR text remains
            cleaned_html = re.sub(
                r"<(?:script|style|noscript)[^>]*>.*?</(?:script|style|noscript)>",
                " ",
                raw_html,
                flags=re.IGNORECASE | re.DOTALL,
            )
            stripped = _strip_html(cleaned_html)
            if len(stripped) < 60:
                self.last_source_status[src_key] = {
                    "ok": False,
                    "status": "failed",
                    "http_status": 200,
                    "error": f"Empty/JS-only shell on {path_label} (no static SSR campaign text)",
                }
                return None
            self.last_source_status[src_key] = {
                "ok": True,
                "status": "ok",
                "http_status": 200,
                "error": None,
            }
            return stripped
        except FetchError as exc:
            sc = getattr(exc, "status_code", None)
            reason = (
                f"HTTP 202 AWS WAF challenge on {path_label} (not bypassed)"
                if sc == 202
                else f"HTTP {sc or 'error'} on {path_label}: {exc}"
            )
            self.last_source_status[src_key] = {
                "ok": False,
                "status": "failed",
                "http_status": sc,
                "error": reason[:180],
            }
            logger.info("Linked official campaign page unavailable (%s): %s", path_label, reason)
            return None
        except Exception as exc:  # noqa: BLE001
            self.last_source_status[src_key] = {
                "ok": False,
                "status": "failed",
                "http_status": None,
                "error": f"{type(exc).__name__} on {path_label}: {exc}"[:180],
            }
            return None

    async def _enrich_defi_candidate_from_landing(
        self,
        code: str,
        title: str,
        body: str,
        landing_url: str | None,
        cand: EventCandidate | None,
        *,
        bypass_cache: bool = False,
    ) -> EventCandidate | None:
        """If a DeFi announcement links to an official /events/ or /earn/ page and lacks dates/sessions,
        attempt one polite read-only fetch of that official page and re-parse combined text.

        Live data ALWAYS wins when the official page returns 200 OK with valid dates/sessions.
        ONLY when live fetch fails (e.g. HTTP 202 AWS WAF challenge) or returns incomplete text,
        applies a strictly keyed curated verified fallback (if exact (code, landing_url) matches).
        """
        if cand is None or cand.event_type != "defi" or not landing_url:
            return cand
        extra = cand.detail_en.get("extra_json") or {}
        if not extra.get("dates_missing") and extra.get("sessions"):
            return cand
        linked_text = await self.fetch_linked_campaign_text(
            landing_url, bypass_cache=bypass_cache
        )
        if linked_text:
            combined = f"{body}\n\n{linked_text}"
            enriched = parse_announcement_to_candidate(
                code,
                title,
                combined,
                official_url=cand.official_url,
                landing_url=landing_url,
            )
            if enriched is not None:
                en_ex = enriched.detail_en.get("extra_json") or {}
                if not en_ex.get("dates_missing") and en_ex.get("sessions"):
                    return enriched
                # Live page returned partial info (e.g. conflicting dates/pool) — check conflict before fallback
                return apply_verified_defi_fallback(code, landing_url, enriched)
        # Live fetch failed (e.g. HTTP 202 AWS WAF) -> apply strictly keyed verified fallback if available
        return apply_verified_defi_fallback(code, landing_url, cand)

    async def discover_candidates(
        self, *, bypass_cache: bool = False, now_utc: datetime | None = None
    ) -> list[EventCandidate]:
        """Fetch & parse official announcement candidates; raises on source failure."""
        articles = await self.fetch_recent_articles(
            bypass_cache=bypass_cache, raise_on_error=True
        )
        candidates: list[EventCandidate] = []
        for art in articles:
            code = str(art.get("code") or art.get("id") or "").strip()
            title = str(art.get("title") or "").strip()
            if not code or not title:
                continue
            if await self._is_tombstoned(code):
                self._mark_seen(self._seen_non_event_codes, code)
                self._mark_seen(self._gemini_seen_codes, code)
                continue
            if not bypass_cache and await self._has_ended_seen_marker(code):
                continue
            pre_cls = classify_announcement(title, "")
            if pre_cls is None and not self._title_needs_body_inspection(title):
                continue
            if pre_cls is None and not bypass_cache and code in self._seen_non_event_codes:
                continue
            detail = await self.fetch_article_detail(
                code, bypass_cache=bypass_cache, raise_on_error=False
            )
            if not detail:
                continue
            body = _extract_body_text(detail)
            if pre_cls is None and classify_announcement(title, body) is None:
                self._mark_seen(self._seen_non_event_codes, code)
                continue
            landing_url = _extract_landing_url(detail, body)
            parsed_cands = parse_announcement_to_candidates(code, title, body, landing_url=landing_url)
            for cand in parsed_cands:
                cand = await self._enrich_defi_candidate_from_landing(
                    code, title, body, landing_url, cand, bypass_cache=bypass_cache
                )
                if cand is None:
                    continue
                cand_src_id = cand.source_event_id
                if cand_src_id != code and await self._is_tombstoned(cand_src_id):
                    continue
                if not bypass_cache and cand_src_id != code and await self._has_ended_seen_marker(cand_src_id):
                    continue
                if is_past_retention_window(cand.end_at, now_utc=now_utc):
                    if len(parsed_cands) == 1:
                        self._mark_seen(self._seen_non_event_codes, code)
                    continue
                if is_event_already_ended(cand.end_at, now_utc=now_utc):
                    existing_ev = None
                    if self.db is not None and hasattr(self.db, "get_event_by_source"):
                        existing_ev = await self.db.get_event_by_source("binance_announcement", cand_src_id)
                    if existing_ev is None and self.db is not None and hasattr(self.db, "get_event_by_official_url"):
                        url_match = await self.db.get_event_by_official_url(cand.official_url)
                        if url_match is not None and url_match.get("event_type") == cand.event_type:
                            existing_ev = url_match
                    if existing_ev is None:
                        if cand.end_at is not None:
                            await self._record_ended_seen_marker(
                                cand_src_id, cand.end_at, official_url=cand.official_url, now_utc=now_utc
                            )
                        if len(parsed_cands) == 1:
                            self._mark_seen(self._seen_non_event_codes, code)
                        continue
                elif cand.end_at is not None:
                    await self._clear_ended_seen_marker(cand_src_id)
                candidates.append(cand)
        def _has_any_eq_defi(c: EventCandidate) -> bool:
            if c.event_type != "defi":
                return False
            ex = c.detail_en.get("extra_json") or {}
            if ex.get("is_equal_share") or ex.get("equal_share_scope") in ("all", "partial"):
                return True
            return any(
                isinstance(s, dict) and s.get("is_equal_share")
                for s in (ex.get("sessions") or [])
            )

        candidates.sort(key=lambda c: 0 if _has_any_eq_defi(c) else 1)
        return candidates

    async def run_once(
        self, *, now_utc: datetime | None = None, soft_budget_seconds: float = 18.0
    ) -> int:
        from bot.perf import GLOBAL_BG_GATE, PRIORITY_P2, record_job_items

        processed = 0
        scanned = 0
        skipped_known = 0
        skipped_ended = 0
        detail_fetched = 0
        failed_articles = 0
        outcome = "ok"
        t0 = time.monotonic()  # Work budget starts ONLY inside run_once (never inherits gate_wait_ms)
        budget_deadline = (t0 + soft_budget_seconds) if soft_budget_seconds > 0 else None
        list_deadline = (t0 + soft_budget_seconds * 0.45) if soft_budget_seconds > 0 else None
        gemini_checks_done = 0
        max_gemini_checks_per_cycle = 3
        try:
            articles = await self.fetch_recent_articles(
                raise_on_error=True,
                budget_deadline=list_deadline,
                timeout=5.0,
            )
            cursor = await self._load_resume_cursor()
            cycle_id = int(cursor.get("cycle_id") or 1)
            resume_code = cursor.get("article_code")
            raw_resume_idx = max(0, int(cursor.get("index") or 0))
            total_articles = len(articles)

            # Resolve resume index stably across list shifts via article_code first
            if resume_code:
                matched_idx = next(
                    (
                        i
                        for i, a in enumerate(articles)
                        if str(a.get("code") or a.get("id") or "").strip() == str(resume_code)
                    ),
                    None,
                )
                resume_idx = matched_idx if matched_idx is not None else min(raw_resume_idx, total_articles)
            else:
                resume_idx = min(raw_resume_idx, total_articles)

            # Batch-filter already tombstoned & ended-first-seen codes in 2 SQL queries (0 upstream on known skips)
            batch_tomb_codes: set[str] | None = None
            batch_ended_codes: set[str] | None = None
            all_art_codes = [
                str(art.get("code") or art.get("id") or "").strip()
                for art in articles
                if (art.get("code") or art.get("id"))
            ]
            if all_art_codes and self.db is not None and hasattr(self.db, "list_known_tombstone_and_ended_codes"):
                try:
                    batch_tomb_codes, batch_ended_codes = await self.db.list_known_tombstone_and_ended_codes(
                        "binance_announcement", all_art_codes
                    )
                except Exception:  # noqa: BLE001
                    batch_tomb_codes = None
                    batch_ended_codes = None

            # Head-freshness every cycle: scan ONLY truly new articles at head above prev head_anchor_code,
            # then resume backlog sequentially from resume_idx!
            head_anchor = cursor.get("head_anchor_code")
            head_new_limit = min(20, total_articles)
            scan_indices: list[int] = []
            if resume_idx > 0 and resume_idx < total_articles:
                if head_anchor:
                    for hi in range(head_new_limit):
                        h_code = str(articles[hi].get("code") or articles[hi].get("id") or "").strip()
                        if h_code == str(head_anchor):
                            break
                        if hi < resume_idx:
                            scan_indices.append(hi)
                for bi in range(resume_idx, total_articles):
                    scan_indices.append(bi)
            else:
                resume_idx = 0
                scan_indices = list(range(total_articles))

            top_head_code = (
                str(articles[0].get("code") or articles[0].get("id") or "").strip()
                if total_articles > 0
                else None
            )
            effective_head_anchor = top_head_code or head_anchor

            next_backlog_idx = resume_idx
            next_backlog_code: str | None = (
                str(articles[resume_idx].get("code") or articles[resume_idx].get("id") or "").strip()
                if resume_idx < total_articles
                else None
            )
            yielded_early = False

            parsed_batch: list[EventCandidate] = []
            for step_pos, idx in enumerate(scan_indices):
                art = articles[idx]
                if step_pos > 0 and step_pos % 5 == 0:
                    should_yield, _reason = await GLOBAL_BG_GATE.yield_unit_if_pressure(
                        "announcements", priority=PRIORITY_P2
                    )
                    if should_yield:
                        yielded_early = True
                        outcome = "yielded_pressure"
                        logger.info(
                            "Announcement cycle yielded cleanly on interactive pressure at idx=%d/%d (cycle=%d)",
                            idx,
                            total_articles,
                            cycle_id,
                        )
                        break
                if budget_deadline is not None and time.monotonic() >= budget_deadline:
                    yielded_early = True
                    outcome = "yielded_budget"
                    logger.info(
                        "Announcement cycle reached %.1fs soft budget at idx=%d/%d (cycle=%d); saving resume cursor",
                        soft_budget_seconds,
                        idx,
                        total_articles,
                        cycle_id,
                    )
                    break
                if hasattr(self.http, "backoff_remaining"):
                    rem = float(self.http.backoff_remaining(CMS_DETAIL_URL) or 0.0)
                    if rem > 0.0:
                        yielded_early = True
                        outcome = "yielded_backoff"
                        logger.info(
                            "CMS host resting for %.1fs; saving announcement resume cursor at idx=%d/%d",
                            rem,
                            idx,
                            total_articles,
                        )
                        break
                code = str(art.get("code") or art.get("id") or "").strip()
                title = str(art.get("title") or "").strip()
                if idx >= resume_idx:
                    next_backlog_idx = idx + 1
                    next_backlog_code = (
                        str(articles[next_backlog_idx].get("code") or articles[next_backlog_idx].get("id") or "").strip()
                        if next_backlog_idx < total_articles
                        else None
                    )
                scanned += 1
                if not code or not title:
                    continue
                if batch_tomb_codes is not None and batch_ended_codes is not None:
                    if code in batch_tomb_codes:
                        skipped_known += 1
                        self._mark_seen(self._seen_non_event_codes, code)
                        self._mark_seen(self._gemini_seen_codes, code)
                        continue
                    if code in batch_ended_codes:
                        skipped_known += 1
                        skipped_ended += 1
                        self._ended_candidate_tombstones[("binance_announcement", code)] = now_utc or datetime.now(timezone.utc)
                        self._prune_ended_tombstones_mem(now_utc=now_utc)
                        continue
                else:
                    if await self._is_tombstoned(code):
                        skipped_known += 1
                        self._mark_seen(self._seen_non_event_codes, code)
                        self._mark_seen(self._gemini_seen_codes, code)
                        continue
                    if await self._has_ended_seen_marker(code):
                        skipped_known += 1
                        skipped_ended += 1
                        continue
                # Quick pre-filter on title (also inspect body for body-disambiguated campaign titles)
                pre_cls = classify_announcement(title, "")
                needs_body = pre_cls is None and self._title_needs_body_inspection(title)
                if pre_cls is None and not needs_body:
                    if (
                        gemini_checks_done < max_gemini_checks_per_cycle
                        and self.gemini is not None
                        and getattr(self.gemini, "enabled", False)
                        and code not in self._gemini_seen_codes
                        and not any(excl in title.lower() for excl in _NON_DEFI_TITLE_EXCLUSIONS)
                    ):
                        gemini_checks_done += 1
                        try:
                            existing = await self.db.get_event_by_source("binance_announcement", code)
                            if existing is not None:
                                skipped_known += 1
                                self._mark_seen(self._gemini_seen_codes, code)
                                continue
                            detail = await asyncio.wait_for(self.fetch_article_detail(code, timeout=5.0), timeout=6.0)
                            detail_fetched += 1
                            if detail:
                                body = _extract_body_text(detail)
                                landing_url = _extract_landing_url(detail, body)
                                _, g_status = await self.try_gemini_ambiguous_draft(
                                    code, title, body, landing_url=landing_url, now_utc=now_utc
                                )
                                if g_status in (
                                    "none",
                                    "excluded",
                                    "exists",
                                    "needs_review",
                                    "tombstoned",
                                    "expired_retention",
                                    "skipped_ended_new",
                                ):
                                    self._mark_seen(self._gemini_seen_codes, code)
                        except Exception as g_exc:  # noqa: BLE001
                            logger.warning(
                                "Non-blocking Gemini check failed for code=%s: %s", code, g_exc
                            )
                    else:
                        skipped_known += 1
                    continue
                if pre_cls is None and code in self._seen_non_event_codes:
                    skipped_known += 1
                    continue
                try:
                    detail = await asyncio.wait_for(self.fetch_article_detail(code, timeout=5.0), timeout=6.0)
                    detail_fetched += 1
                    if not detail:
                        failed_articles += 1
                        continue
                    body = _extract_body_text(detail)
                    if pre_cls is None and classify_announcement(title, body) is None:
                        self._mark_seen(self._seen_non_event_codes, code)
                        if (
                            self.gemini is not None
                            and getattr(self.gemini, "enabled", False)
                            and code not in self._gemini_seen_codes
                        ):
                            try:
                                landing_url = _extract_landing_url(detail, body)
                                _, g_status = await self.try_gemini_ambiguous_draft(
                                    code, title, body, landing_url=landing_url, now_utc=now_utc
                                )
                                if g_status in (
                                    "none",
                                    "excluded",
                                    "exists",
                                    "needs_review",
                                    "tombstoned",
                                    "expired_retention",
                                    "skipped_ended_new",
                                ):
                                    self._mark_seen(self._gemini_seen_codes, code)
                            except Exception as g_exc:  # noqa: BLE001
                                logger.warning(
                                    "Non-blocking Gemini check failed for code=%s: %s", code, g_exc
                                )
                        continue
                    landing_url = _extract_landing_url(detail, body)
                    parsed_cands = parse_announcement_to_candidates(
                        code, title, body, landing_url=landing_url
                    )
                    if not parsed_cands:
                        failed_articles += 1
                        logger.warning(
                            "Classified announcement could not be parsed (missing dates/core fields): code=%s title=%s",
                            code,
                            title,
                        )
                        if self.error_log is not None:
                            await self.error_log.log(
                                severity="WARNING",
                                component="announcements",
                                error_type="AnnouncementParseSkipped",
                                message=f"Classified announcement code={code} could not extract valid UTC period dates",
                                event_name=title,
                                bot_action="skipped incomplete announcement (never published half-parsed)",
                            )
                        continue
                    for candidate in parsed_cands:
                        candidate = await self._enrich_defi_candidate_from_landing(
                            code, title, body, landing_url, candidate, bypass_cache=False
                        )
                        if candidate is None:
                            continue
                        cand_src_id = candidate.source_event_id
                        if cand_src_id != code and await self._is_tombstoned(cand_src_id):
                            continue
                        if cand_src_id != code and await self._has_ended_seen_marker(cand_src_id):
                            skipped_ended += 1
                            continue
                        if is_past_retention_window(candidate.end_at, now_utc=now_utc):
                            skipped_ended += 1
                            if len(parsed_cands) == 1:
                                self._mark_seen(self._seen_non_event_codes, code)
                            continue
                        if is_event_already_ended(candidate.end_at, now_utc=now_utc):
                            existing_ev = None
                            if self.db is not None and hasattr(self.db, "get_event_by_source"):
                                existing_ev = await self.db.get_event_by_source("binance_announcement", cand_src_id)
                            if existing_ev is None and self.db is not None and hasattr(self.db, "get_event_by_official_url"):
                                url_match = await self.db.get_event_by_official_url(candidate.official_url)
                                if url_match is not None and url_match.get("event_type") == candidate.event_type:
                                    existing_ev = url_match
                            if existing_ev is None:
                                if candidate.end_at is not None:
                                    await self._record_ended_seen_marker(
                                        cand_src_id, candidate.end_at, official_url=candidate.official_url, now_utc=now_utc
                                    )
                                skipped_ended += 1
                                if len(parsed_cands) == 1:
                                    self._mark_seen(self._seen_non_event_codes, code)
                                continue
                            if (
                                not existing_ev.get("needs_review")
                                and existing_ev.get("status") == "ended"
                            ):
                                skipped_ended += 1
                                continue
                        elif candidate.end_at is not None:
                            await self._clear_ended_seen_marker(cand_src_id)
                        parsed_batch.append(candidate)
                except Exception as exc:  # noqa: BLE001
                    failed_articles += 1
                    logger.warning(
                        "Failed processing announcement code=%s: %s", code, exc
                    )
                    if self.error_log is not None:
                        await self.error_log.log(
                            severity="ERROR",
                            component="announcements",
                            error_type=type(exc).__name__,
                            message=f"Announcement parse/ingest failed for code={code}: {exc}",
                            exc=exc,
                            event_name=title,
                            bot_action="skipped announcement, continued cycle",
                        )

            # Persist resume cursor BEFORE ingest so progress is durable even if process stops mid-batch
            if yielded_early and next_backlog_idx < total_articles:
                await self._save_resume_cursor(
                    cycle_id=cycle_id,
                    index=next_backlog_idx,
                    article_code=next_backlog_code,
                    head_anchor_code=effective_head_anchor,
                    total=total_articles,
                    completed=False,
                    now_utc=now_utc,
                )
            else:
                await self._save_resume_cursor(
                    cycle_id=cycle_id + 1,
                    index=0,
                    article_code=None,
                    head_anchor_code=effective_head_anchor,
                    total=total_articles,
                    completed=True,
                    now_utc=now_utc,
                )

            # Priority: Equal-share DeFi announcements (whole or per-session) are ingested & notified FIRST
            parsed_batch.sort(
                key=lambda c: 0
                if (
                    c.event_type == "defi"
                    and (
                        bool((c.detail_en.get("extra_json") or {}).get("is_equal_share"))
                        or (c.detail_en.get("extra_json") or {}).get("equal_share_scope") in ("all", "partial")
                        or any(
                            isinstance(s, dict) and s.get("is_equal_share")
                            for s in ((c.detail_en.get("extra_json") or {}).get("sessions") or [])
                        )
                    )
                )
                else 1
            )
            for candidate in parsed_batch:
                try:
                    await self.events.ingest_candidate(candidate, now_utc=now_utc)
                    processed += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Failed ingesting announcement code=%s: %s",
                        candidate.source_event_id,
                        exc,
                    )
            try:
                record_job_items(max(scanned, processed))
            except Exception:
                pass
            work_ms = max(0.0, (time.monotonic() - t0) * 1000.0)
            self.last_run_summary = {
                "cycle_id": cycle_id,
                "outcome": outcome,
                "total_articles": total_articles,
                "resumed_from_index": resume_idx,
                "scanned": scanned,
                "skipped_known": skipped_known,
                "skipped_ended": skipped_ended,
                "detail_fetched": detail_fetched,
                "ingested": processed,
                "failed": failed_articles,
                "next_cursor_index": next_backlog_idx if yielded_early else 0,
                "next_cursor_code": next_backlog_code if yielded_early else None,
                "work_ms": round(work_ms, 1),
            }
            logger.info(
                "announcements_cycle cycle=%d total=%d resumed_idx=%d scanned=%d skipped_known=%d skipped_ended=%d fetched=%d ingested=%d failed=%d next_idx=%s next_code=%s work_ms=%.1f outcome=%s",
                cycle_id,
                total_articles,
                resume_idx,
                scanned,
                skipped_known,
                skipped_ended,
                detail_fetched,
                processed,
                failed_articles,
                self.last_run_summary["next_cursor_index"],
                self.last_run_summary["next_cursor_code"] or "-",
                work_ms,
                outcome,
            )
            await self.db.record_checker_run("announcements", True)
        except Exception as exc:  # noqa: BLE001
            self.last_run_summary = {"outcome": f"err:{type(exc).__name__}", "scanned": scanned, "ingested": processed}
            logger.exception("Announcement checker run failed: %s", exc)
            await self.db.record_checker_run("announcements", False, str(exc))
            if self.error_log is not None:
                await self.error_log.log(
                    severity="ERROR",
                    component="announcements",
                    error_type=type(exc).__name__,
                    message=str(exc),
                    exc=exc,
                    bot_action="kept last good data, stopped that cycle",
                )
        return processed
