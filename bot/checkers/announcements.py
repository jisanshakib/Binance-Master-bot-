"""Official Binance Announcement checker & deterministic event parsers (§4, §5.1A)."""

from __future__ import annotations

import html
import json
import logging
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.checkers.http_client import OfficialBinanceClient
from bot.services.events import (
    EventCandidate,
    EventService,
    is_official_binance_url,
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
    (93, 3),  # 45 latest activities
    (49, 3),  # 45 latest news (includes RWA Earn / Binance Wallet DeFi launches)
    (48, 1),  # 15 latest listings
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
    r"\b(\d{4}-\d{2}-\d{2})\s*(?:to|–|—|until)\s*(\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
PAIR_RE = re.compile(r"\b([A-Z0-9]{2,12}/(?:USDT|USDC|BTC|BNB|FDUSD|ETH|TRY|EUR))\b")
POOL_RE = re.compile(
    r"(?:prize\s+pool(?:\s+of)?|share(?:\s+up\s+to)?|total(?:\s+of)?|rewards?\s+of)\s+"
    r"(?:up\s+to\s+)?(?:a\s+total\s+prize\s+pool\s+of\s+)?\$?([0-9][0-9,]*(?:\.[0-9]+)?)\s+([A-Za-z][A-Za-z0-9]{1,12})\b",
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
    cleaned = text.strip().replace("(UTC)", "").replace("UTC", "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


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

    # 3. Booster Campaign (Web3) — checked BEFORE DeFi so Booster always stays its own type
    if "booster" in t_low and any(
        k in combined for k in ("binance wallet", "web3", "pre-tge", "alpha points")
    ):
        return "booster"

    # 4. Alpha Points Events (Alpha)
    if (
        "alpha points" in t_low
        or "alpha box" in t_low
        or ("binance alpha" in t_low and any(k in t_low for k in ("airdrop", "tge", "claim")))
        or ("binance alpha" in b_low and "alpha points" in b_low and "trading competition" not in t_low)
    ):
        return "alpha_points"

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
        if re.search(r"sprint\s+reward\s+structure|sprint\s+rewards?\s*:|sprint\s+round", line, re.IGNORECASE):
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


def _parse_early_bird_table(body: str) -> list[dict[str, str]]:
    """Parse Early Bird Boost multipliers directly from THIS announcement (§4B).

    Supports both inline ('Day 1-2: 2.0x') and 3-column live CMS tables
    ('Day 1 | 1st STRN ... | 2.0x |').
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
                dm = re.match(r"^(Day\s+\d+(?:\s*[-–—]\s*(?:Day\s+)?\d+)?)$", cells[0], re.IGNORECASE)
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
    # 2. Inline pattern: "Day 1: 2.0x", "Day 1-2: 2.0x", "Day 3–4 | 1.8x"
    for m in re.finditer(
        r"(Day\s+\d+(?:\s*[-–—]\s*(?:Day\s+)?\d+)?)\s*[:|\-–—]\s*([0-9]+(?:\.[0-9]+)?x)",
        body,
        re.IGNORECASE,
    ):
        day_label = re.sub(r"\s+", " ", m.group(1).strip())
        mult = m.group(2).lower()
        if day_label.lower() not in seen_days:
            seen_days.add(day_label.lower())
            rows.append({"day": day_label, "multiplier": mult})
    return rows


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
    r"https://(?:www\.)?binance\.com/[a-zA-Z0-9_-]+/activity/trading-competition/[A-Za-z0-9._-]+(?:\?[^\s\"'<>)]*)?",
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
    return None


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
    else:
        parsed_ranges = []
        for s_str, e_str in PERIOD_RANGE_RE.findall(body):
            s_dt = parse_utc_datetime(s_str)
            e_dt = parse_utc_datetime(e_str)
            if s_dt and e_dt and s_dt < e_dt:
                parsed_ranges.append((s_dt, e_dt))
        if not parsed_ranges and event_type == "defi":
            for s_date, e_date in DATE_ONLY_RANGE_RE.findall(body):
                s_dt = parse_utc_datetime(f"{s_date} 00:00:00")
                e_dt = parse_utc_datetime(f"{e_date} 23:59:59")
                if s_dt and e_dt and s_dt < e_dt:
                    parsed_ranges.append((s_dt, e_dt))

    start_at: datetime | None = None
    end_at: datetime | None = None
    if parsed_ranges:
        start_at = parsed_ranges[0][0]
        # For multi-round Alpha Trading, overall end is the last round's end
        end_at = (
            max(r[1] for r in parsed_ranges)
            if event_type == "alpha_trading"
            else parsed_ranges[0][1]
        )
    elif event_type != "defi":
        return None

    # Extract prize pool (never parses '$200K Worth' as '200 K')
    prize_pool_text, prize_amount, prize_token = _extract_prize_pool(title, body)

    resolved_landing = landing_url
    if not resolved_landing and event_type == "spot_tournament":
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
            tok_m = re.search(r"\b([A-Z0-9]{2,10})\s+Trading\s+Competition", title)
            tok = tok_m.group(1) if tok_m else None
        if tok:
            short_title = f"Alpha Comp: {tok}"

        winners_m = re.search(r"top\s+([0-9,]+)\s+(?:users|buyers|traders|winners)", body, re.IGNORECASE)
        winners_count = winners_m.group(1) if winners_m else None

        per_winner_m = re.search(
            rf"([0-9][0-9,]*(?:\.[0-9]+)?)\s*{re.escape(tok or '[A-Z]+')}\s*(?:each|per\s+(?:winner|user))",
            body,
            re.IGNORECASE,
        )
        per_winner = (
            f"{per_winner_m.group(1)} {tok}"
            if per_winner_m and tok
            else None
        )
        if not per_winner and prize_amount and winners_count and tok:
            wc = int(winners_count.replace(",", ""))
            if wc > 0:
                each = prize_amount / Decimal(wc)
                per_winner = f"{_fmt_plain_decimal(each)} {tok}"

        early_bird = _parse_early_bird_table(body)
        rising_m = (
            re.search(r"Eligible\s+Rising\s+Traders[^\n]{0,260}", body, re.IGNORECASE)
            or re.search(r"rising\s+trader[^\n]{0,220}(?:\d+(?:\.\d+)?x|cap)[^\n]{0,120}", body, re.IGNORECASE)
            or re.search(r"rising\s+trader[^\n]{0,220}", body, re.IGNORECASE)
        )
        claim_m = (
            re.search(r"Token\s+rewards\s+will\s+be\s+made\s+available[^\n]{0,260}", body, re.IGNORECASE)
            or re.search(r"claim[^\n]{0,180}(?:days|deadline)[^\n]{0,100}", body, re.IGNORECASE)
        )
        limit_4x = bool(re.search(r"limit\s+orders?[^\n]{0,80}4x", body, re.IGNORECASE))

        rounds_schedule = [
            {
                "name": f"Round {i}",
                "period": f"{s.strftime('%Y-%m-%d %H:%M UTC')} to {e.strftime('%Y-%m-%d %H:%M UTC')}",
            }
            for i, (s, e) in enumerate(parsed_ranges, start=1)
        ]
        what_counts = (
            "PURCHASES ONLY after clicking [Join] on the event page. Selling, Alpha-to-Alpha pairs, "
            "and bridging do NOT count."
            + (" Limit orders receive 4x weighting per this announcement." if limit_4x else "")
        )
        extra_en = {
            "token": tok,
            "rounds": f"{len(rounds_schedule)} round(s)",
            "round_info": f"{len(rounds_schedule)} round(s)",
            "rounds_schedule": rounds_schedule,
            "where_to_trade": "Binance Wallet (Keyless) or Binance Alpha ONLY (third-party dApps excluded)",
            "what_counts": what_counts,
            "early_bird_multipliers": early_bird,
            "rising_trader_boost": rising_m.group(0).strip() if rising_m else None,
            "pool_per_round": prize_pool_text or None,
            "per_winner": per_winner,
            "winners_count": f"Top {winners_count}" if winners_count else None,
            "claim_info": claim_m.group(0).strip() if claim_m else None,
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
        thresh_m = re.search(r"(?:at\s+least|threshold(?:\s+of)?)\s+(\d{2,4})\s*(?:Binance\s+)?Alpha\s+Points", body, re.IGNORECASE)
        cost_m = re.search(r"(?:consume|cost|spend|deduct)\s+(\d{1,3})\s*(?:Binance\s+)?Alpha\s+Points", body, re.IGNORECASE)
        drop_m = re.search(r"(?:drop|decrease)[^\n]{0,140}(?:minute|hour)[^\n]{0,80}", body, re.IGNORECASE)
        kind = "Alpha Box" if "alpha box" in title.lower() else ("TGE" if "tge" in title.lower() else "Airdrop")
        extra_en = {
            "token": prize_token,
            "event_kind": kind,
            "threshold": int(thresh_m.group(1)) if thresh_m else None,
            "cost_points": int(cost_m.group(1)) if cost_m else 15,
            "allocation": prize_pool_text or None,
            "confirm_window": "24 hours",
            "threshold_drop_rule": drop_m.group(0).strip() if drop_m else None,
        }
        detail_en = {
            "title": title,
            "short_title": short_title,
            "how_to_join": (
                "1. Open Binance Alpha Events page.\n"
                "2. Check if your Alpha Points meet the active threshold.\n"
                "3. Confirm your claim within 24 hours (points are deducted only on confirmation)."
            ),
            "reward_text": prize_pool_text,
            "rank_table_json": [],
            "extra_json": extra_en,
        }

    elif event_type == "defi":
        dep_m = re.search(
            r"(?:deposit|subscribe|minimum(?:\s+deposit|\s+subscription)?(?:\s+of)?)\s+(?:at\s+least\s+)?\$?([0-9][0-9,]*(?:\.[0-9]+)?\s*(?:USDC|USDT|BNB|ETH|BTC))\b",
            body,
            re.IGNORECASE,
        )
        apy_m = re.search(r"(~?\d+(?:\.\d+)?%\s*(?:APY|APR))", body, re.IGNORECASE)
        lock_m = re.search(
            r"(?:lock(?:-?up)?\s+period|hold\s+period|\d+[- ](?:day|month)\s+lock|hold\s+the\s+receipt[^\n.]{0,100})[^\n.]{0,120}",
            body,
            re.IGNORECASE,
        )
        red_m = re.search(
            r"(?:redemption|redeem)[^\n]{0,220}", body, re.IGNORECASE
        )
        receipt_m = re.search(r"\b(nFXCF|nOPAL|ctDefi[A-Z]+|sUSDe|st[A-Z]{2,6})\b", body)
        proto_matches = [
            p
            for p in ("Plume", "NestVault", "Ember", "Bitwise", "Concrete", "Pharos", "Unitas")
            if re.search(rf"\b{p}\b", f"{title} {body}", re.IGNORECASE)
        ]
        protocol_name = ", ".join(proto_matches) if proto_matches else "Binance Wallet DeFi"

        # If body states "$1,000,000 worth of rewards" or "$50,000 in BNB", capture accurately without inventing
        if not prize_pool_text:
            usd_rew_m = re.search(
                r"(?:total\s+of\s+|pool\s+of\s+|share\s+(?:up\s+to\s+)?)?\$([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:in\s+([A-Z]{2,10})\b|worth\s+of\s+rewards)",
                body,
                re.IGNORECASE,
            )
            if usd_rew_m:
                raw_n = usd_rew_m.group(1)
                tok_n = (usd_rew_m.group(2) or "USD").upper()
                prize_pool_text = f"{raw_n} {tok_n}"
                prize_amount, prize_token = parse_money_amount_and_token(prize_pool_text)

        min_dep_text = dep_m.group(1).strip() if dep_m else None
        _, dep_tok = parse_money_amount_and_token(min_dep_text) if min_dep_text else (None, None)
        if not dep_tok:
            tok_hint_m = re.search(r"\b(USDC|USDT|BNB|ETH)\b", body)
            dep_tok = tok_hint_m.group(1).upper() if tok_hint_m else None

        extra_en = {
            "vault_name": title,
            "protocol": protocol_name,
            "deposit_token": dep_tok,
            "min_deposit": min_dep_text,
            "apy": apy_m.group(1) if apy_m else None,
            "lock_period": lock_m.group(0).strip() if lock_m else None,
            "redemption_rules": red_m.group(0).strip() if red_m else None,
            "receipt_token_symbol": receipt_m.group(1) if receipt_m else None,
            "dates_missing": start_at is None or end_at is None,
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

    else:  # booster
        thresh_m = re.search(r"(\d{1,4})\s*(?:Binance\s+)?Alpha\s+Points", body, re.IGNORECASE)
        quests: list[dict[str, str]] = []
        for qm in re.finditer(r"(?:Quest|Task)\s*\d*[:.\-]\s*([^\n]+)", body, re.IGNORECASE):
            quests.append({"action": qm.group(1).strip(), "verification": "Verified in Binance Wallet"})
        vest_m = re.search(r"(?:vesting|lock-?up)[^\n.]{0,160}", body, re.IGNORECASE)
        extra_en = {
            "project": title,
            "token": prize_token,
            "stages": "Multi-week Booster Campaign",
            "alpha_threshold": f"{thresh_m.group(1)} Alpha Points (checked)" if thresh_m else None,
            "quests": quests,
            "vesting": vest_m.group(0).strip() if vest_m else None,
            "unlock_date": None,
            "tge_date": None,
        }
        detail_en = {
            "title": title,
            "short_title": short_title,
            "how_to_join": (
                "1. Open Binance Wallet > Discover > Booster.\n"
                "2. Complete each weekly quest and verify inside the Wallet.\n"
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

    async def try_gemini_ambiguous_draft(
        self,
        article_code: str,
        title: str,
        body: str,
        *,
        landing_url: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """When deterministic rules return None & Gemini is enabled, save a needs_review draft ONLY.

        NEVER auto-publishes; failures are swallowed so deterministic checking is never blocked.
        """
        if self.gemini is None or not getattr(self.gemini, "enabled", False):
            return None, "disabled"
        if any(excl in title.lower() for excl in _NON_DEFI_TITLE_EXCLUSIONS):
            return None, "excluded"
        try:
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
            existing = await self.db.get_event_by_source(cand.source, cand.source_event_id)
            if existing is not None:
                return existing, "exists"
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
        page_size: int = 15,
        *,
        bypass_cache: bool = False,
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        articles: list[dict[str, Any]] = []
        seen_codes: set[str] = set()
        succeeded_any = False
        last_err: Exception | None = None
        for catalog_id, max_pages in CATALOG_PAGES:
            for page_no in range(1, max_pages + 1):
                try:
                    payload = await self.http.get_json(
                        CMS_LIST_URL,
                        params={
                            "type": 1,
                            "catalogId": catalog_id,
                            "pageNo": page_no,
                            "pageSize": page_size,
                        },
                        bypass_cache=bypass_cache,
                        raise_on_error=raise_on_error,
                    )
                except Exception as exc:  # noqa: BLE001
                    last_err = exc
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
        if raise_on_error and not succeeded_any and last_err is not None:
            raise last_err
        return articles

    async def fetch_article_detail(
        self,
        article_code: str,
        *,
        bypass_cache: bool = False,
        raise_on_error: bool = False,
    ) -> dict[str, Any] | None:
        payload = await self.http.get_json(
            CMS_DETAIL_URL,
            params={"articleCode": article_code},
            bypass_cache=bypass_cache,
            raise_on_error=raise_on_error,
        )
        if payload and isinstance(payload.get("data"), dict):
            return payload["data"]
        return None

    async def discover_candidates(
        self, *, bypass_cache: bool = False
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
            if classify_announcement(title, "") is None:
                continue
            detail = await self.fetch_article_detail(
                code, bypass_cache=bypass_cache, raise_on_error=False
            )
            if not detail:
                continue
            body = _extract_body_text(detail)
            landing_url = _extract_landing_url(detail, body)
            cand = parse_announcement_to_candidate(code, title, body, landing_url=landing_url)
            if cand is not None:
                candidates.append(cand)
        return candidates

    async def run_once(self) -> int:
        processed = 0
        try:
            articles = await self.fetch_recent_articles(raise_on_error=True)
            for art in articles:
                code = str(art.get("code") or art.get("id") or "").strip()
                title = str(art.get("title") or "").strip()
                if not code or not title:
                    continue
                # Quick pre-filter on title before fetching full body
                pre_cls = classify_announcement(title, "")
                if pre_cls is None:
                    # Optional guarded Gemini fallback ONLY for ambiguous announcements when enabled
                    if self.gemini is not None and getattr(self.gemini, "enabled", False):
                        try:
                            detail = await self.fetch_article_detail(code)
                            if detail:
                                body = _extract_body_text(detail)
                                landing_url = _extract_landing_url(detail, body)
                                await self.try_gemini_ambiguous_draft(
                                    code, title, body, landing_url=landing_url
                                )
                        except Exception as g_exc:  # noqa: BLE001
                            logger.warning(
                                "Non-blocking Gemini check failed for code=%s: %s", code, g_exc
                            )
                    continue
                try:
                    detail = await self.fetch_article_detail(code)
                    if not detail:
                        continue
                    body = _extract_body_text(detail)
                    landing_url = _extract_landing_url(detail, body)
                    candidate = parse_announcement_to_candidate(
                        code, title, body, landing_url=landing_url
                    )
                    if candidate is None:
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
                    await self.events.ingest_candidate(candidate)
                    processed += 1
                except Exception as exc:  # noqa: BLE001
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
            await self.db.record_checker_run("announcements", True)
        except Exception as exc:  # noqa: BLE001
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
